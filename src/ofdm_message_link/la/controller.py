"""Where link adaptation decisions meet the link layer.

:class:`LinkController` implements the three link-layer hooks of one node:

* ``BurstPolicy`` (TransmitWorker): the MCS of each data burst, the CONTROL
  subframe that leads every burst (a LINK_HEADER, or FEEDBACK when the
  reporter says one is due), and when an idle node must wake up to send a
  control-only burst;
* ``ControlHandler`` (MessageReceiver): decodes the peer's CONTROL subframe,
  drops the node's own bursts, and hands feedback to the algorithm;
* ``ReceiveObserver`` (ReceiveWorker): feeds preamble SNRs, DATA burst
  reports and receiver health to the reporter.

With a ``control_mode`` (the new air format, SPEC v6.1 section 5) every report goes in
a control burst of its own, sent at ``control_entry`` or, while the selector says
``long``, at ``long_control_entry``.  So that those bursts do not fill the air, news of
received data alone makes a report due only :data:`STATISTICS_GAP_S` after the last one,
however short the reporter's period; until then the reporter is not told of it.  A report
due for another reason (custom TLVs, the keepalive) goes at once and takes it along.
Without a ``control_mode``, a report rides on a data burst that is robust enough, and
control bursts are always at ``control_entry``.

All calls are serialised under one lock, so algorithms and reporters need not
be thread-safe.  An exception from the algorithm, the reporter, the LA log
or ``on_event`` never escapes into the transmit or receive thread: it is
counted (``la_errors``, ``reporter_errors``, ``log_errors``,
``event_errors``; the last one in ``last_error``) and a safe default is used
(the current MCS, no report).  With ``la_log_background`` the LA log is
written by a thread of its own (:class:`~ofdm_message_link.line_writer.BackgroundLineWriter`),
so a slow disk cannot stop the transmit or receive thread; :meth:`close` then
writes what is still queued.  The wire codec is ``ofdm_message_link.control``; it is
reached through :class:`ControlCodec` so tests can replace it.
"""

from __future__ import annotations

import enum
import json
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol, TextIO

from ofdm_link.phy.mcs_table import (
    McsTableEntry,
    McsTableError,
    mcs_entry,
    why_not_selectable,
)

from ..line_writer import CLOSE_TIMEOUT_S, BackgroundLineWriter
from ..retx import Status
from .api import (
    BurstReport,
    Decision,
    FeedbackReport,
    FeedbackReporter,
    FeedbackTracker,
    LinkAdaptation,
    RxHealth,
    SentBurst,
)
from .control_mode import ControlModeSelector
from .thresholds import rung_at_or_below

# -- WP-B types (link.py / tx_app.py, design section 3.5) -------------------
# Stand-ins with the same shape keep this module usable until the link-layer
# hooks are merged; once they exist the real classes are used.
try:
    from ..link import ControlContext, ControlVerdict
except ImportError:  # pragma: no cover - replaced by the link-layer merge

    @dataclass(frozen=True, slots=True)
    class ControlContext:  # type: ignore[no-redef]
        t_s: float
        mcs_index: int | None
        link_snr_db: float | None
        control_sequence: int
        device_time_s: float | None = None

    class ControlVerdict(enum.Enum):  # type: ignore[no-redef]
        ACCEPT = 0
        DROP_BURST = 1


try:
    from ..tx_app import ControlPlan
except ImportError:  # pragma: no cover - replaced by the link-layer merge

    @dataclass(frozen=True, slots=True)
    class ControlPlan:  # type: ignore[no-redef]
        payloads: tuple[bytes, ...] = ()
        standalone: bool = False


# LCP header flags (design section 3.2).
FLAG_CONTROL_ONLY = 0x01
FLAG_LBT_MODE = 0x02
FLAG_TX_QUEUE_NONEMPTY = 0x04

STALE_AFTER_S = 0.5
"""Feedback older than this counts as stale in the statistics, unless the
algorithm has its own ``stale_after_s`` (then that one, so both agree)."""
ROBUST_FEEDBACK_S = 0.1
"""A report goes in a control-only burst at the control MCS if no robust burst
carried feedback for this long."""
STATISTICS_GAP_S = 0.1
"""With a ``control_mode``: received data and failed PSDUs are kept from the reporter
until this long after the last report, unless one is due anyway."""
ROBUST_RATE_FACTOR = 1.75
"""A burst is robust up to this many times the bits per symbol of the robust MCS
(``la.robust_mcs``): MCS 8 and 9 with 8, MCS 24 and 27 with 24."""
IDLE_POLL_S = 0.02
"""Longest idle sleep of the transmit worker while a report may become due
(the reporter's ``period_s`` when it has one): a DATA burst received while
the worker sleeps makes a report due ``period_ms`` after the last one, and
nothing on the receive side can wake the worker earlier."""
PEER_LOSS_WINDOW_S = 10.0
FEEDBACK_EVENT_MIN_S = 0.1
REPORTS_ON_THE_WAY_MAX = 64
"""Reports remembered between a burst's on_sent and its on_air; one the transport
dropped (never on the air) is forgotten once this many newer ones are waiting."""
CLOCK_PAIR_INTERVAL_S = 1.0
"""At most one host/device clock pair per this much host time goes to the
reporter's optional ``on_clock_pair``."""


@dataclass(frozen=True, slots=True)
class DecodedControl:
    """One CONTROL subframe as the controller needs it."""

    src_node: int
    dst_node: int
    flags: int
    feedback: FeedbackReport | None = None
    status: Status | None = None


class Retransmitter(Protocol):
    """What ``retx_node.RetxNode`` learns from the controller.  Called without its lock."""

    def on_status(self, status: Status, now: float) -> None: ...

    def on_report(self) -> None: ...

    def set_long_range(self, *, own: bool | None = None, peer: bool | None = None) -> None: ...


class ControlCodec(Protocol):
    def encode_link_header(self, *, src_node: int, dst_node: int, flags: int) -> bytes: ...

    def encode_feedback(
        self, report: FeedbackReport, *, src_node: int, dst_node: int, flags: int
    ) -> bytes: ...

    def decode(self, payload: bytes) -> DecodedControl | None: ...


class _ControlModuleCodec:
    """Adapter onto ``ofdm_message_link.control`` (WP-B's LCP codec)."""

    def __init__(self) -> None:
        from .. import control

        self._c = control

    def _header(self, pdu_type: int, src_node: int, dst_node: int, flags: int):
        return self._c.LcpHeader(
            pdu_type=pdu_type, src_node=src_node, dst_node=dst_node, flags=flags
        )

    def encode_link_header(self, *, src_node: int, dst_node: int, flags: int) -> bytes:
        header = self._header(self._c.PDU_LINK_HEADER, src_node, dst_node, flags)
        return self._c.encode_lcp(header, b"")

    def encode_feedback(
        self, report: FeedbackReport, *, src_node: int, dst_node: int, flags: int
    ) -> bytes:
        header = self._header(self._c.PDU_FEEDBACK, src_node, dst_node, flags)
        return self._c.encode_lcp(header, self._c.encode_feedback(report))

    def unsupported_version(self, payload: bytes) -> bool:
        """True for an LCP (right magic) of a version this codec does not read."""

        version = self._c.lcp_version(payload)
        return version is not None and version != self._c.LCP_VERSION

    def decode(self, payload: bytes) -> DecodedControl | None:
        lcp = self._c.decode_lcp(payload)
        if lcp is None:
            return None
        header = lcp.header
        feedback = None
        if header.pdu_type == self._c.PDU_FEEDBACK:
            try:
                feedback = self._c.decode_feedback(lcp.body)
            except Exception:
                feedback = None
            if feedback is None:
                return None
        status = self._c.decode_status_lcp(lcp)
        return DecodedControl(header.src_node, header.dst_node, header.flags, feedback, status)


def _log_line(line: Mapping[str, Any]) -> str:
    """One LA-log line: the record's JSON and a newline."""

    return json.dumps(line, default=str) + "\n"


class LinkController:
    """BurstPolicy, ControlHandler and ReceiveObserver of one node."""

    def __init__(
        self,
        *,
        node_id: int,
        peer_id: int,
        la: LinkAdaptation,
        reporter: FeedbackReporter,
        ladder: Sequence[McsTableEntry],
        control_entry: McsTableEntry,
        mode: str = "auto",
        clock: Callable[[], float] = time.monotonic,
        la_log: TextIO | None = None,
        sample_rate: float | None = None,
        codec: ControlCodec | None = None,
        on_event: Callable[[str, Mapping[str, Any]], None] | None = None,
        own_seed_range: tuple[int, int] | None = None,
        next_sequence: Callable[[], int] | None = None,
        la_log_background: bool = False,
        robust_mcs: int = 8,
        v6_tx: bool = False,
        control_mode: ControlModeSelector | None = None,
        long_control_entry: McsTableEntry | None = None,
        retx: Retransmitter | None = None,
    ) -> None:
        if mode not in {"auto", "fixed"}:
            raise ValueError("mode must be 'auto' or 'fixed'")
        if not ladder:
            raise ValueError("the MCS ladder is empty")
        if (control_mode is None) != (long_control_entry is None):
            raise ValueError("control_mode and long_control_entry go together")
        self.node_id = int(node_id)
        self.peer_id = int(peer_id)
        # The scrambler seeds this node's transmitter uses
        # (link.node_seed_range); a MessageReceiver built with this
        # controller as its handler drops bursts with those seeds.
        self.own_seed_range = None if own_seed_range is None else tuple(own_seed_range)
        self._la = la
        self._reporter = reporter
        self._ladder = tuple(ladder)
        self._normal_control_entry = self._control_entry = control_entry
        self._long_control_entry = long_control_entry
        self._control_mode = control_mode
        self._control_state: tuple[str, str] | None = None  # last decision
        self._retx = retx
        self._robust_efficiency = (
            ROBUST_RATE_FACTOR * mcs_entry(robust_mcs).spectral_efficiency
        )
        self._v6_tx = bool(v6_tx)
        self._mode = mode
        self._clock = clock
        self._la_log = la_log
        self._sample_rate = sample_rate
        self._codec = codec if codec is not None else _ControlModuleCodec()
        self._on_event = on_event
        # Logging only: the transmitter's next DATA sequence for "la" records.
        self._next_sequence = next_sequence
        self._lock = threading.RLock()
        self._log_lock = threading.Lock()
        # la_log_background: _emit formats the line (~10 us, as before) and
        # only queues it; the writer thread writes and flushes the lines in
        # the order of the _emit calls across the TX and RX threads.
        self._log_writer = (
            BackgroundLineWriter(
                la_log, name="la-log-writer",
                on_error=lambda error: self._failed("log_errors", "la_log", error),
            )
            if la_log is not None and la_log_background
            else None
        )

        self._fixed_entry: McsTableEntry = control_entry
        self._entry: McsTableEntry | None = None
        self._decision: Decision | None = None
        self._tx_gain_db: float | None = None
        self._last_feedback_t: float | None = None
        self._last_robust_t: float | None = None
        # With a control mode: when the last report was made, the DATA burst reports the
        # reporter is not told of yet, the newest health and the FCS failures it knows.
        self._last_report_t: float | None = None
        self._held_bursts: list[BurstReport] = []
        self._health: RxHealth | None = None
        self._fcs_fail_told: int | None = None
        self._stale = False
        self._la_stale = False  # the algorithm's last decision said "stale"
        self._peer_counts: deque[tuple[float, int, int]] = deque()
        stale_after = getattr(la, "stale_after_s", STALE_AFTER_S)
        self._stale_after_s = (
            float(stale_after) if isinstance(stale_after, int | float) else STALE_AFTER_S
        )
        # The same acceptance rules as the built-in algorithms: a report the
        # LA ignores as old does not refresh the feedback age either.
        self._feedback = FeedbackTracker(rebaseline_after_s=self._stale_after_s)
        self._last_feedback_event_t: float | None = None
        # report_seq of the FEEDBACK the latest control plan carries (None: no
        # report); from on_sent on, the report travels with its burst (keyed by
        # the burst object's id, which the worker keeps alive until on_air)
        # until on_air; and the host time of the last clock pair handed on.
        self._report_in_plan: int | None = None
        self._reports_on_the_way: dict[int, int] = {}
        self._last_clock_pair_t: float | None = None
        self._counts = {
            "decisions": 0,
            "feedback_sent": 0,
            "feedback_received": 0,
            "feedback_ignored": 0,
            "peer_rebaselines": 0,
            "feedback_stale": 0,
            "control_bursts": 0,
            "own_bursts_heard": 0,
            "control_undecodable": 0,
            "control_other_dst": 0,
            "control_unsupported": 0,
            "invalid_decisions": 0,
            "la_errors": 0,
            "reporter_errors": 0,
            "log_errors": 0,
            "event_errors": 0,
        }
        self._last_error: str | None = None
        if self._mode == "fixed":
            self._tell_mode()

    # -- helpers ------------------------------------------------------------

    def _is_robust(self, entry: McsTableEntry) -> bool:
        return entry.spectral_efficiency <= self._robust_efficiency

    def _allowed_entry(self, index: int) -> McsTableEntry | None:
        try:
            entry = mcs_entry(index)
        except McsTableError:
            return None
        return entry if why_not_selectable(entry, v6_tx=self._v6_tx) is None else None

    def _failed(self, counter: str, what: str, error: BaseException) -> None:
        self._counts[counter] += 1
        self._last_error = f"{what}: {type(error).__name__}: {error}"

    def _guard(self, counter: str, what: str, fallback, method, *args, **kwargs):
        """Call a plug-in method; on an exception count it and return ``fallback``."""

        try:
            return method(*args, **kwargs)
        except Exception as error:
            self._failed(counter, what, error)
            return fallback

    def _emit(self, events: list[tuple[str, dict[str, Any]]], notify: bool = True) -> None:
        """Write events to the LA log; pass "la" and (if ``notify``) "feedback" on."""

        for kind, record in events:
            if self._la_log is not None:
                try:
                    # Formatted here: the line is the record as of this call.
                    line = _log_line({"event": kind, **record})
                    if self._log_writer is not None:
                        self._log_writer.put(line)  # never blocks on the disk
                    else:
                        with self._log_lock:  # TX and RX threads both log; keep lines whole
                            self._la_log.write(line)
                            self._la_log.flush()
                except Exception as error:  # a full disk must not stop the link
                    self._failed("log_errors", "la_log", error)
            if self._on_event is not None and (
                kind == "la" or (kind == "feedback" and notify)
            ):
                try:
                    self._on_event(kind, record)
                except Exception as error:
                    self._failed("event_errors", "on_event", error)

    def drain_log(self, timeout: float | None = CLOSE_TIMEOUT_S) -> bool:
        """Wait until every LA-log line emitted so far is written and flushed."""

        return True if self._log_writer is None else self._log_writer.drain(timeout)

    def close(self, timeout: float = CLOSE_TIMEOUT_S) -> bool:
        """Write the queued LA-log lines and stop the writer thread (the file stays open).

        True when the writer finished within ``timeout`` (always without
        ``la_log_background``).  Lines emitted afterwards are written on the
        caller's thread once the writer thread has finished; while it is
        still alive (a close that timed out) they are dropped and counted in
        ``log_errors``.
        """

        return True if self._log_writer is None else self._log_writer.close(timeout)

    def _check_stale(self, now: float) -> None:
        stale = (
            self._last_feedback_t is None
            or now - self._last_feedback_t > self._stale_after_s
            or (self._mode == "auto" and self._la_stale)  # e.g. a dead forward link
        )
        if stale and not self._stale and self._last_feedback_t is not None:
            self._counts["feedback_stale"] += 1
        self._stale = stale

    def _entry_for(self, decision: Decision, events: list) -> McsTableEntry:
        entry = self._allowed_entry(decision.mcs_index)
        if entry is None:
            entry = rung_at_or_below(self._ladder, decision.mcs_index)
            self._counts["invalid_decisions"] += 1
            events.append(
                ("invalid", {"t": self._clock(), "mcs_index": decision.mcs_index,
                             "used": entry.index})
            )
        return entry

    def _change_to(self, entry: McsTableEntry, now: float, decision: Decision,
                   events: list) -> None:
        if self._entry is not None and entry.index == self._entry.index:
            return
        previous = None if self._entry is None else self._entry.index
        self._entry = entry
        self._counts["decisions"] += 1
        record = {
            "t": now, "mode": self._mode, "mcs_index": entry.index, "previous": previous,
            "reason": decision.reason, "snr_eff_db": decision.snr_eff_db,
            "offset_db": decision.offset_db,
        }
        if self._next_sequence is not None:
            # The next DATA sequence to be encoded.  Decided on the transmit
            # thread just before the burst is encoded, so it is the first
            # DATA sequence of the new MCS (the next data burst's, if this
            # one goes out control-only).
            try:
                record["first_sequence"] = int(self._next_sequence())
            except Exception:
                record["first_sequence"] = None
        events.append(("la", record))

    # -- BurstPolicy ----------------------------------------------------------

    def entry_for_next_burst(self, now: float) -> McsTableEntry:
        events: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            if self._mode == "fixed":
                decision = Decision(self._fixed_entry.index, reason="fixed")
                entry = self._fixed_entry
            else:
                decision = self._guard("la_errors", "decide", None, self._la.decide, now)
                if isinstance(decision, Decision):
                    entry = self._entry_for(decision, events)
                else:  # the algorithm failed: keep the current MCS
                    if decision is not None:
                        self._failed("la_errors", "decide",
                                     TypeError(f"returned {type(decision).__name__}"))
                    entry = self._entry if self._entry is not None else self._control_entry
                    decision = Decision(entry.index, reason="error")
            self._decision = decision
            self._la_stale = self._mode == "auto" and decision.reason == "stale"
            self._check_stale(now)
            self._change_to(entry, now, decision, events)
        self._emit(events)
        return entry

    def peek_next_entry(self) -> McsTableEntry | None:
        """The format the next data burst will most likely get, without deciding.

        No side effects: no LA call, no event, no count, and no lock either
        (two attribute reads; a racing ``set_fixed`` only skews the transmit
        worker's aggregation wait for one burst).  The fixed entry in fixed
        mode (exactly what ``entry_for_next_burst`` returns there), else the
        last decided entry, None before the first decision.
        """

        if self._mode == "fixed":
            return self._fixed_entry
        return self._entry

    def _choose_control_entry(self, now: float, events: list) -> None:
        """Ask the selector; a change goes to the LA log (``control_mode``)."""

        data_long = self._entry is not None and self._entry.opening == "long"
        decision = self._control_mode.decide(now, data_long=data_long)
        self._control_entry = (
            self._long_control_entry if decision.mode == "long" else self._normal_control_entry
        )
        state = (decision.mode, decision.reason)
        if state != self._control_state:
            self._control_state = state
            events.append(("control_mode", {"t": now, **self._control_mode_state()}))

    def _control_mode_state(self) -> dict[str, Any]:
        return {**self._control_mode.snapshot(), "mcs_index": self._control_entry.index}

    def control_plan(self, now: float, *, idle: bool) -> ControlPlan:
        events: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            plan = self._plan_control(now, idle, events)
            long_range = self._control_entry.opening == "long"
        if self._retx is not None:
            self._retx.set_long_range(own=long_range)
        self._emit(events)
        return plan

    def _plan_control(self, now: float, idle: bool, events: list) -> ControlPlan:
        self._report_in_plan = None
        if self._control_mode is not None:
            self._choose_control_entry(now, events)
            self._tell_held(now)
        due = self._guard("reporter_errors", "due", False, self._reporter.due, now)
        if due and self._control_mode is not None:
            self._tell_held(now, whatever_the_time=True)  # it goes along
            self._last_report_t = now
        report = (
            self._guard("reporter_errors", "build", None, self._reporter.build, now)
            if due
            else None
        )
        if report is None:
            if idle:
                return ControlPlan()
            payload = self._codec.encode_link_header(
                src_node=self.node_id, dst_node=self.peer_id, flags=FLAG_TX_QUEUE_NONEMPTY
            )
            return ControlPlan(payloads=(payload,))
        data_entry = self._entry if self._entry is not None else self._control_entry
        robust_overdue = (
            self._last_robust_t is None or now - self._last_robust_t >= ROBUST_FEEDBACK_S
        )
        standalone = not idle and (
            self._control_mode is not None
            or (not self._is_robust(data_entry) and robust_overdue)
        )
        control_only = idle or standalone
        flags = FLAG_CONTROL_ONLY if control_only else FLAG_TX_QUEUE_NONEMPTY
        try:
            payload = self._codec.encode_feedback(
                report, src_node=self.node_id, dst_node=self.peer_id, flags=flags
            )
        except Exception as error:  # e.g. a custom reporter's TLVs do not fit
            self._failed("reporter_errors", "encode_feedback", error)
            return ControlPlan()
        self._report_in_plan = report.report_seq
        carrier = self._control_entry if control_only else data_entry
        if self._is_robust(carrier):
            self._last_robust_t = now
        self._counts["feedback_sent"] += 1
        events.append(
            ("report", {"t": now, "seq": report.report_seq, "snr_mean_db": report.snr_mean_db,
                        "preambles": report.preambles, "ok": report.data_ok_total,
                        "lost": report.data_lost_total, "control_only": control_only})
        )
        return ControlPlan(payloads=(payload,), standalone=standalone)

    def control_entry(self) -> McsTableEntry:
        return self._control_entry

    def idle_wait_s(self, now: float) -> float | None:
        with self._lock:
            self._tell_held(now)
            due_at = self._guard("reporter_errors", "next_due_s", None,
                                 self._reporter.next_due_s, now)
            period = getattr(self._reporter, "period_s", IDLE_POLL_S)
        if due_at is None:
            return None
        if not isinstance(period, int | float) or not period > 0:
            period = IDLE_POLL_S
        # Wake at least once per reporter period: data that arrives meanwhile
        # can make a report due sooner than next_due_s said.
        return min(max(0.0, float(due_at) - now), float(period))

    def on_sent(self, burst: Any, now: float) -> None:
        if getattr(burst, "is_retransmission", False):
            # The peer hears it, but it says nothing about the rate of the data.
            with self._lock:
                if self._control_mode is not None:
                    self._control_mode.on_sent(now)
                self._reports_on_the_way.pop(id(burst), None)
            return
        sequences = tuple(getattr(burst, "sequences", ()) or ())
        datagrams = tuple(getattr(burst, "datagrams", ()) or ())
        samples = getattr(burst, "sample_count", None)
        airtime = (
            float(samples) / self._sample_rate
            if samples is not None and self._sample_rate
            else 0.0
        )
        with self._lock:
            # The plan's report now belongs to this burst; on_air may come after
            # the next plans (the transport times the burst later).
            report_seq, self._report_in_plan = self._report_in_plan, None
            if report_seq is None:
                self._reports_on_the_way.pop(id(burst), None)
            else:
                self._reports_on_the_way[id(burst)] = report_seq
                while len(self._reports_on_the_way) > REPORTS_ON_THE_WAY_MAX:
                    del self._reports_on_the_way[next(iter(self._reports_on_the_way))]
            record = SentBurst(
                t_s=now,
                first_sequence=sequences[0] if sequences else None,
                subframes=len(datagrams),
                mcs_index=int(burst.mcs_index),
                airtime_s=airtime,
                control_only=not datagrams,
                tx_gain_db=self._tx_gain_db,
            )
            if record.control_only:
                self._counts["control_bursts"] += 1
            if self._control_mode is not None:
                self._control_mode.on_sent(now)
            self._guard("la_errors", "on_sent", None, self._la.on_sent, record)

    def on_air(self, burst: Any, device_time_s: float,
               clock_pair: tuple[float, float, float]) -> None:
        """Device times for the reporter's optional hooks (transports with a device clock).

        ``on_transmitted(report_seq, device_time_s)`` when ``burst`` carried a
        report (the one of the plan before its ``on_sent``); ``on_clock_pair(
        host_before_s, device_s, host_after_s)`` at most every
        :data:`CLOCK_PAIR_INTERVAL_S`.
        """

        with self._lock:
            report_seq = self._reports_on_the_way.pop(id(burst), None)
            on_transmitted = getattr(self._reporter, "on_transmitted", None)
            # A plan whose standalone burst failed to encode leaves the data
            # burst without CONTROL frames: the report never went out.
            if report_seq is not None and on_transmitted is not None and tuple(
                getattr(burst, "control_sequences", ()) or ()
            ):
                self._guard("reporter_errors", "on_transmitted", None, on_transmitted,
                            report_seq, device_time_s)
            on_clock_pair = getattr(self._reporter, "on_clock_pair", None)
            host_before = clock_pair[0]
            if on_clock_pair is not None and (
                self._last_clock_pair_t is None
                or host_before - self._last_clock_pair_t >= CLOCK_PAIR_INTERVAL_S - 1e-9
            ):
                self._last_clock_pair_t = host_before
                self._guard("reporter_errors", "on_clock_pair", None, on_clock_pair,
                            *clock_pair)

    # -- ControlHandler ---------------------------------------------------------

    def on_control(self, payload: bytes, context: ControlContext) -> ControlVerdict:
        events: list[tuple[str, dict[str, Any]]] = []
        notify = False
        with self._lock:
            try:
                decoded = self._codec.decode(bytes(payload))
            except Exception:
                decoded = None
            if decoded is None:
                # An LCP of another version is ignored as the wire format says,
                # but counted apart from bytes that are no LCP at all.
                unsupported = getattr(self._codec, "unsupported_version", None)
                if callable(unsupported) and self._guard(
                    "la_errors", "unsupported_version", False, unsupported, bytes(payload)
                ):
                    self._counts["control_unsupported"] += 1
                else:
                    self._counts["control_undecodable"] += 1
                return ControlVerdict.ACCEPT
            if decoded.src_node == self.node_id:
                self._counts["own_bursts_heard"] += 1
                return ControlVerdict.DROP_BURST
            if decoded.dst_node not in (0, self.node_id):
                self._counts["control_other_dst"] += 1
                return ControlVerdict.ACCEPT
            if self._control_mode is not None:
                self._control_mode.on_heard(self._clock())
            if decoded.feedback is not None:
                now = self._clock()
                report = replace(decoded.feedback, received_t_s=now,
                                 received_device_time_s=context.device_time_s)
                self._counts["feedback_received"] += 1
                delta = self._feedback.update(report, now)
                if delta is None:
                    self._counts["feedback_ignored"] += 1
                else:
                    self._last_feedback_t = now
                    self._check_stale(now)
                    if self._control_mode is not None:
                        self._control_mode.on_feedback(now, report)
                    if delta.rebaselined is None:
                        self._peer_counts.append((now, delta.ok, delta.lost))
                    elif delta.rebaselined != "first":
                        self._counts["peer_rebaselines"] += 1
                    while (
                        self._peer_counts and now - self._peer_counts[0][0] > PEER_LOSS_WINDOW_S
                    ):
                        self._peer_counts.popleft()
                self._guard("la_errors", "on_feedback", None, self._la.on_feedback, report)
                notify = (
                    self._last_feedback_event_t is None
                    or now - self._last_feedback_event_t >= FEEDBACK_EVENT_MIN_S
                )
                if notify:
                    self._last_feedback_event_t = now
                if notify or self._la_log is not None:
                    events.append(("feedback", self._feedback_record(report, now)))
        if self._retx is not None:
            if decoded.flags & FLAG_CONTROL_ONLY and context.mcs_index is not None:
                self._retx.set_long_range(peer=mcs_entry(context.mcs_index).opening == "long")
            if decoded.status is not None:
                self._retx.on_status(decoded.status, self._clock())
            elif decoded.feedback is not None:
                self._retx.on_report()
        self._emit(events, notify=notify)
        return ControlVerdict.ACCEPT

    def _la_snapshot(self) -> Mapping[str, Any]:
        snapshot = self._guard("la_errors", "snapshot", {}, self._la.snapshot)
        return snapshot if isinstance(snapshot, Mapping) else {}

    def _feedback_record(self, report: FeedbackReport, now: float) -> dict[str, Any]:
        snapshot = self._la_snapshot()
        return {
            "t": now, "seq": report.report_seq, "snr_mean_db": report.snr_mean_db,
            "ok": report.data_ok_total, "lost": report.data_lost_total,
            "overflow": report.rx_overflow_total,
            "snr_f_db": snapshot.get("snr_f_db"), "offset_db": snapshot.get("offset_db"),
        }

    # -- ReceiveObserver ----------------------------------------------------------

    def on_receive(
        self,
        now: float,
        *,
        snrs: tuple[float, ...],
        bursts: tuple[BurstReport, ...],
        health: RxHealth,
    ) -> None:
        with self._lock:
            reporter = self._reporter
            if snrs:
                # A chunk with preambles but no DATA burst held control-only bursts.
                self._guard("reporter_errors", "on_preambles", None, reporter.on_preambles,
                            now, snrs, control_only=not bursts)
            if self._control_mode is not None:
                self._held_bursts += bursts
                self._health = health
                if self._fcs_fail_told is None:
                    self._fcs_fail_told = health.fcs_fail_total
                self._tell_held(now)
                bursts = ()
                if health.fcs_fail_total != self._fcs_fail_told:
                    health = replace(health, fcs_fail_total=self._fcs_fail_told)
            for burst in bursts:
                self._guard("reporter_errors", "on_burst", None, reporter.on_burst, burst)
            self._guard("reporter_errors", "on_rx_health", None, reporter.on_rx_health,
                        now, health)

    def _holds_news(self) -> bool:
        """Whether something that makes a report due is kept from the reporter."""

        return bool(self._held_bursts) or (
            self._health is not None and self._health.fcs_fail_total != self._fcs_fail_told
        )

    def _tell_held(self, now: float, *, whatever_the_time: bool = False) -> None:
        """Hand the reporter what was kept from it, once the last report is old enough."""

        if not self._holds_news() or not (
            whatever_the_time
            or self._last_report_t is None
            or now - self._last_report_t >= STATISTICS_GAP_S - 1e-9
        ):
            return
        bursts, self._held_bursts = self._held_bursts, []
        for burst in bursts:
            self._guard("reporter_errors", "on_burst", None, self._reporter.on_burst, burst)
        self._fcs_fail_told = self._health.fcs_fail_total
        self._guard("reporter_errors", "on_rx_health", None, self._reporter.on_rx_health,
                    now, self._health)

    # -- operator controls ----------------------------------------------------------

    @property
    def mode(self) -> str:
        return self._mode

    def set_fixed(self, entry: McsTableEntry | None) -> None:
        """Fix the MCS at ``entry`` (fixed mode), or return to the LA with None."""

        events: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            now = self._clock()
            if entry is None:
                self._mode = "auto"
                events.append(("mode", {"t": now, "mode": "auto"}))
            else:
                reason = why_not_selectable(entry, v6_tx=self._v6_tx)
                if reason is not None:
                    raise ValueError(reason)
                self._mode = "fixed"
                self._fixed_entry = entry
                events.append(("mode", {"t": now, "mode": "fixed", "mcs_index": entry.index}))
            self._tell_mode()
        self._emit(events)

    def _tell_mode(self) -> None:
        """Pass the mode to an algorithm that wants it (optional ``on_mode``).

        In fixed mode the feedback describes the operator's MCS, not the
        algorithm's; the built-in algorithms freeze their learning then.
        """

        on_mode = getattr(self._la, "on_mode", None)
        if callable(on_mode):
            self._guard("la_errors", "on_mode", None, on_mode, self._mode)

    def set_la_mode(self, mode: str) -> None:
        """``"auto"`` hands the MCS to the LA; ``"fixed"`` freezes the current MCS."""

        if mode not in {"auto", "fixed"}:
            raise ValueError("mode must be 'auto' or 'fixed'")
        with self._lock:
            if mode == "fixed":
                current = self._entry if self._entry is not None else self._fixed_entry
            else:
                current = None
        self.set_fixed(current)

    def set_tx_gain(self, gain_db: float | None) -> None:
        with self._lock:
            self._tx_gain_db = gain_db

    def mark(self, text: str) -> None:
        self._emit([("mark", {"t": self._clock(), "text": str(text)})])

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            self._check_stale(now)
            la_state = dict(self._la_snapshot())
            ok = sum(row[1] for row in self._peer_counts if now - row[0] <= PEER_LOSS_WINDOW_S)
            lost = sum(row[2] for row in self._peer_counts if now - row[0] <= PEER_LOSS_WINDOW_S)
            decision = self._decision
            return {
                "mode": self._mode,
                "mcs_index": None if self._entry is None else self._entry.index,
                "reason": None if decision is None else decision.reason,
                "snr_f_db": la_state.get("snr_f_db"),
                "offset_db": la_state.get("offset_db"),
                "snr_eff_db": None if decision is None else decision.snr_eff_db,
                "feedback_age_s": (
                    None if self._last_feedback_t is None else now - self._last_feedback_t
                ),
                "stale": self._stale,
                "peer_loss_10s": lost / (ok + lost) if ok + lost else None,
                # How control bursts are sent and why; None without the new format.
                "control_mode": (
                    None if self._control_mode is None else self._control_mode_state()
                ),
                "algorithm": la_state,
                "last_error": self._last_error,
                **self._counts,
            }


__all__ = [
    "FLAG_CONTROL_ONLY",
    "FLAG_LBT_MODE",
    "FLAG_TX_QUEUE_NONEMPTY",
    "ControlCodec",
    "DecodedControl",
    "LinkController",
]
