"""Transmit-only demo app: type a message, watch it leave as an OFDM burst.

Run this in one terminal and ``rx_app`` in another.  The two processes share
nothing but the sample transport, so the receiver really is decoding what came
off the wire rather than reading a variable the transmitter set.

A UDP ingress port is open the whole time, so any other program can hand this
transmitter bytes without going through the window::

    import socket
    socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(
        b"Hello from USRP B210!", ("127.0.0.1", 52001)
    )

Typed messages and ingress datagrams take exactly the same path from there on.
"""

from __future__ import annotations

import argparse
import functools
import json
import math
import queue
import socket
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Protocol

from PyQt5 import QtCore, QtGui, QtWidgets

from ofdm_link.phy.ampdu import ampdu_body_length
from ofdm_link.phy.mcs_table import (
    McsTableEntry,
    describe_mcs_entry,
    mcs_entry,
    tx_entries,
    why_not_sendable,
)
from ofdm_link.runtime.airtime import v5_burst_samples_with_guards

from . import dashboard_widgets as widgets
from . import log_limits, options, qt_runtime
from .aggregation import AggregationLimits
from .dashboard import TxDashboard, TxView, tx_light
from .datagram import Datagram
from .link import (
    FRAME_OVERHEAD_BYTES,
    MessageTransmitter,
    OutgoingBurst,
    RateMeter,
    control_mpdu_length,
    sequence_runs,
)
from .plots import PlotBuffers, SpectrumPlot, TrendPlot
from .radio_panel import RadioPanel
from .retx import Retransmission, Status
from .rx_app import _stats_log_backups, _stats_log_max_mb, open_stats_log
from .transport import set_transport_gain, set_transport_tx_lead
from .tx_health import tx_health

_SEND_QUEUE_DEPTH = 256
# After a failed iteration the worker waits this long before the next one,
# so a persistent error cannot spin the thread; and it reports one message
# per kind at most every _ERROR_REPORT_S (the rest are counted into it).
_ERROR_BACKOFF_S = 0.05
_ERROR_REPORT_S = 1.0
# A sink that declares ``retry_failed_send = True`` has its burst kept and
# retried after a send raised.  The retries of one burst on one sink stop
# after _SEND_GIVE_UP_S (and at least _SEND_GIVE_UP_ATTEMPTS attempts): the
# transient errors a retry is for (an ICMP-driven ECONNREFUSED, ENOBUFS) clear
# in milliseconds, while 2 s (about 40 attempts at the back-off) bounds how
# long a dead transport can hold the queue.  A failure streak is reported
# again every _SEND_STREAK_REPORT_S with its running counts.
_SEND_GIVE_UP_S = 2.0
_SEND_GIVE_UP_ATTEMPTS = 5
_SEND_STREAK_REPORT_S = 5.0
# A failure that starts more than this after the previous one ended begins a
# new streak (retries again, counts from 0).  A failing transport is tried
# again every _ERROR_BACKOFF_S (50 ms) plus at most the aggregation wait
# (max_wait / min_burst_interval, added per worker), so a gap of 1 s plus
# that wait only happens when there was nothing to send in between.
_SEND_STREAK_GAP_S = 1.0
# While bursts sent through a sink with on-air reports (UHD) are on their way,
# the worker looks for their reports at least this often, also while idle.
_ON_AIR_POLL_S = 0.003
# Bursts waiting for their on-air report; more means the sink lost track (its
# report list overflowed), and the oldest are forgotten.
_IN_FLIGHT_MAX = 1024
_MODULATION_LABEL = {"QPSK": "QPSK", "QAM16": "16QAM", "QAM64": "64QAM"}


def mcs_menu_label(entry: McsTableEntry, sample_rate: float) -> str:
    """Menu text naming the format the way an operator compares them.

    "QPSK 2/3" plus the PHY rate (data carriers x bits per symbol x code rate
    per OFDM symbol) says more at a glance than the scheme name, which is the
    same for every entry of one family.
    """

    rate_mbps = entry.spectral_efficiency * entry.data_symbols_per_sample * sample_rate / 1e6
    modulation = _MODULATION_LABEL[entry.modulation.name]
    hidden = "" if entry.tx_visible else "  [experiment]"
    return f"MCS {entry.index} — {modulation} {entry.code_rate}, {rate_mbps:.1f} Mbit/s PHY{hidden}"


def tx_menu_entries(
    current: McsTableEntry, *, v6_tx: bool = False
) -> tuple[McsTableEntry, ...]:
    """The entries the configuration may send, plus ``current`` if it is a hidden one.

    A hidden entry chosen on the command line for an experiment must still
    show as selected rather than silently snapping to another format.
    """

    entries = tx_entries(v6_tx=v6_tx)
    if current not in entries:
        entries = tuple(sorted((*entries, current), key=lambda entry: entry.index))
    return entries


@dataclass(frozen=True, slots=True)
class SentRecord:
    """What one burst carried on the wire.

    ``source`` and ``text`` describe the message of the burst's first
    subframe.  ``message_count`` counts messages whose final fragment went
    out in this burst, so summing it over records counts messages sent.
    """

    source: str
    text: str
    byte_count: int
    message_count: int
    subframe_count: int
    sample_count: int
    first_sequence: int | None
    mcs_index: int
    mcs_label: str
    # Only with a BurstPolicy: CONTROL frames in the burst, and whether it
    # carried nothing else (then source is "control" and the counts are 0).
    control_subframes: int = 0
    control_only: bool = False
    # For the ``node_app --events`` "sent" line (burst_events.EventLogWriter).
    # The first CONTROL sequence (None without CONTROL frames); a control-only
    # burst the policy put ahead of queued data (not an idle one); the MCS
    # the aggregation wait sized the burst with (None: there was no wait to
    # size, or --events is off); the send attempt that was accepted (> 1 after a
    # raising send or a detach); bursts accepted by this worker so far,
    # this one included.
    control_sequence: int | None = None
    standalone: bool = False
    planned_mcs: int | None = None
    attempt: int = 1
    n: int = 0
    # Host clocks right after the transport accepted the burst, stamped on
    # the transmit thread; None unless the worker has ``events``.
    mono: float | None = None
    wall: float | None = None
    # With a Retransmitter only, for the "sent" line: the v6 burst number, the attempt
    # (2: first retransmission), the burst sent again, the reliable sequences as
    # link.sequence_runs, and whether a STATUS is in it.
    retx: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ControlPlan:
    """CONTROL payloads for the next burst.

    ``standalone`` sends them in a control-only burst (at the policy's
    control entry) before the next data burst instead of in front of it.
    """

    payloads: tuple[bytes, ...] = ()
    standalone: bool = False


class BurstPolicy(Protocol):
    """Per-burst decisions a link layer makes for the transmit worker.

    Called on the transmit thread only.  ``now`` is the worker's clock.
    """

    def entry_for_next_burst(self, now: float) -> McsTableEntry:
        """The format of the next data burst (the link-adaptation decision)."""
        ...

    def control_plan(self, now: float, *, idle: bool) -> ControlPlan:
        """CONTROL payloads for the next burst; ``idle``: no data is queued."""
        ...

    def control_entry(self) -> McsTableEntry:
        """The format of control-only bursts."""
        ...

    def idle_wait_s(self, now: float) -> float | None:
        """Seconds until an idle control burst is due; None if none is pending.

        The idle worker sleeps at most this long (and at most 0.1 s); when it
        wakes with no data and this is <= 0, it asks ``control_plan(idle=True)``
        and sends any payloads as a control-only burst.
        """
        ...

    def on_sent(self, burst: OutgoingBurst, now: float) -> None:
        """Called after the transport accepted ``burst``."""
        ...

    # Optional: ``peek_next_entry() -> McsTableEntry | None``, the format the
    # next data burst will most likely get, without deciding it (no side
    # effects).  The worker sizes its aggregation wait with it; without it, or
    # when it returns None, the wait is sized at the transmitter's active entry.
    #
    # Optional (v2.4.0): ``on_air(burst, device_time_s, clock_pair)``, called
    # after ``on_sent``, with the same burst object, once the transport has
    # handed the burst to the radio and timed it (UHD: the sink's
    # ``take_on_air``, a few ms later; bursts are reported in the order sent).
    # ``device_time_s`` is the device time, in seconds, of the burst's first
    # preamble sample (the sink's settle guard and the burst's own leading
    # guard skipped); ``clock_pair`` is (host ``time.monotonic()`` before,
    # device seconds, host after) of the device-clock read the sink's
    # estimate stands on (a real read, about once a second).  A burst the
    # transport dropped before handing it over (stop, detach) gets none.
    # Never called on udp or Pluto.


class Retransmitter(Protocol):
    """What the transmit worker asks and tells ``retx_node.RetxNode``."""

    wake: Callable[[], None]

    def status(self, now: float, *, control_only: bool) -> tuple[Status, bytes] | None: ...

    def status_due(self, now: float) -> bool: ...

    def next_retransmission(
        self, now: float, current: McsTableEntry
    ) -> Retransmission | None: ...

    def wait_s(self, now: float, current: McsTableEntry) -> float | None: ...

    def on_sent(self, burst: OutgoingBurst, now: float) -> None: ...


@dataclass(frozen=True, slots=True)
class _Submitted:
    """One message as it was handed to the worker."""

    source: str
    payload: bytes
    submitted_at: float
    reliable: bool = False


@dataclass(frozen=True, slots=True)
class _Pending:
    """One datagram waiting for a burst, and the message it belongs to."""

    datagram: Datagram
    message: _Submitted
    is_last: bool


@dataclass(frozen=True, slots=True)
class _Encoded:
    """A burst that has its sequence numbers and must go out exactly as is."""

    burst: OutgoingBurst
    pieces: tuple[_Pending, ...]
    planned_mcs: int | None = None  # SentRecord.planned_mcs
    standalone: bool = False  # SentRecord.standalone


@dataclass(slots=True)
class _SendStreak:
    """Consecutive raising sends on one sink (a retrying sink only)."""

    sink: object
    started_at: float
    attempts: int = 0
    burst: object = None  # the kept burst being retried
    burst_since: float = 0.0
    burst_attempts: int = 0
    gave_up: bool = False  # bursts now get one attempt until a send succeeds
    reported_at: float | None = None
    last_failed_at: float = 0.0  # when the latest failed attempt returned


class _Bridge(QtCore.QObject):
    """Qt signal carrier for the transmit worker thread."""

    sent = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)


class TransmitWorker:
    """Aggregate queued datagrams into v5 bursts and push them to the transport.

    The thread outlives any one radio.  Messages typed before a radio is
    started stay queued and go out when one is, rather than being silently
    dropped or forcing the operator to retype them.

    Aggregation is opportunistic.  When the radio accepts the next burst the
    worker packs whatever datagrams are queued (FIFO, within
    :class:`AggregationLimits`) into it.  While a burst is on the air the
    worker is blocked in the send, the queue grows, and the next burst
    carries more: at low load every datagram still goes out alone and at
    once, at high load bursts fill up and the per-burst preamble, SIG and
    guard cost is shared.  ``max_wait_s > 0`` trades latency for fuller
    bursts by holding a burst that still has room for up to that long after
    its oldest message was submitted.  ``min_burst_interval_s > 0`` spaces
    bursts while the pending data fits in one burst: that burst is held until
    that long after the previous one started to be handed to the radio (start
    to start, so a burst longer than the interval is followed at once),
    collecting more datagrams meanwhile.  It is not a hard rate cap: with more
    than one burst of data queued the next burst goes at once.  A lone
    datagram after an idle period still goes at once, and a full burst is
    never held.

    A ``policy`` (:class:`BurstPolicy`, used by ``node_app``) picks the
    format of each data burst, puts its CONTROL payloads first in the burst,
    and wakes the idle worker for control-only bursts.  Without one the
    worker behaves exactly as it always has.  A policy that raises never
    stops the data: the burst goes at the transmitter's active entry with no
    CONTROL payload, and the error is reported (rate-limited, counted in
    ``policy_errors``).

    A send that raises is counted in ``send_failures``.  If the sink
    declares ``retry_failed_send = True`` (a raising send of it put nothing
    on the air that a receiver could take, see :mod:`.transport`), the burst
    is kept as after a detach: same samples, sequence numbers and MCS, sent
    first once a send succeeds, retried every ``_ERROR_BACKOFF_S``.  After
    ``_SEND_GIVE_UP_S`` of failures of one burst on one sink it is dropped,
    and until a send succeeds every later burst gets one attempt, as without
    the retry; a streak is reported when it starts, when it gives up and every
    ``_SEND_STREAK_REPORT_S``.  Any other sink (a Pluto: a timed-out push may
    already be on the air) keeps the old behaviour: the burst is dropped and
    reported.  Dropped bursts are counted in ``dropped_send_failed_bursts``
    and their datagrams in ``dropped_send_failed``.  A burst whose encoding
    raises cannot be retried (the same input fails again), so its datagrams
    are dropped, reported and counted in ``encode_failures`` and
    ``dropped_encode_datagrams``.

    ``events(kind, value)`` (``node_app --events``; None, the default, turns
    all of this off) only adds logging: each :class:`SentRecord` then carries
    the host clocks of the moment the transport accepted the burst and the
    MCS the aggregation wait sized it with, and every dropped burst is
    reported as a ``tx_dropped`` dict (``reason`` ``encode_failed`` or
    ``send_failed``, ``first_sequence`` and ``subframes`` of its datagrams).
    No decision of the worker reads any of it.

    ``retx`` (``node_app`` with ``link.retx``; None, the default, changes nothing) sends
    lost blocks again.  Then a due STATUS goes first, a retransmission next and new data
    last, every accepted burst is reported to it, and it can :meth:`wake` the worker out
    of its wait for data or for a fuller burst.
    """

    def __init__(
        self,
        transmitter: MessageTransmitter,
        bridge: _Bridge,
        plot_buffers: PlotBuffers | None = None,
        *,
        aggregation: AggregationLimits | None = None,
        clock: Callable[[], float] = time.monotonic,
        policy: BurstPolicy | None = None,
        events: Callable[[str, dict], None] | None = None,
        max_queue_wait_s: float | None = None,
        retx: Retransmitter | None = None,
    ) -> None:
        if max_queue_wait_s is not None and not (
            math.isfinite(max_queue_wait_s) and max_queue_wait_s > 0.0
        ):
            raise ValueError("max_queue_wait_s must be a finite positive number or None")
        self._max_queue_wait_s = max_queue_wait_s
        self._transmitter = transmitter
        self._policy = policy
        self._retx = retx
        self._woken = False  # guarded by the queue's mutex
        if retx is not None:
            retx.wake = self.wake
        self._events = events
        # Logging only (SentRecord): the MCS the latest _fill sized with,
        # the send attempt of the burst in hand, bursts accepted so far.
        self._planned_mcs: int | None = None
        self._attempt = 0
        self._accepted_bursts = 0
        self._bridge = bridge
        self._plot_buffers = plot_buffers if plot_buffers is not None else PlotBuffers()
        self._limits = AggregationLimits() if aggregation is None else aggregation
        self._clock = clock
        self._sink = None
        self._lock = threading.Lock()
        self._queue: queue.Queue[_Submitted] = queue.Queue(maxsize=_SEND_QUEUE_DEPTH)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Messages taken off the queue but not yet completely sent; written
        # only by the worker thread, read by the window.
        self._held_messages = 0
        self.policy_errors = 0
        self._policy_failed = False  # the idle worker backs off after a failure
        self._error_reports: dict[str, tuple[float, int]] = {}
        self._event_flush_reported = False
        self._last_burst_at: float | None = None
        # Send attempts that raised; bursts (and their datagrams) dropped
        # after a raising send; the current failure streak of a retrying sink.
        self.send_failures = 0
        self.dropped_send_failed_bursts = 0
        self.dropped_send_failed = 0
        self._streak: _SendStreak | None = None
        self._streak_gap_s = (
            _SEND_STREAK_GAP_S + self._limits.max_wait_s + self._limits.min_burst_interval_s
        )
        # Bursts whose encoding raised, and the datagrams they took with them.
        self.encode_failures = 0
        self.dropped_encode_datagrams = 0
        self._encode_dropped_now = 0
        # On-air reports (sinks with ``take_on_air``): bursts by ticket until
        # their report, and the sink the tickets belong to.
        self._next_ticket = 0
        self._in_flight: OrderedDict[int, OutgoingBurst] = OrderedDict()
        self._on_air_sink = None
        self.on_air_forgotten = 0
        self.rejected_queue_wait = 0

    @property
    def pending(self) -> int:
        """Messages accepted but not yet completely on the air."""

        return self._queue.qsize() + self._held_messages

    @property
    def aggregation(self) -> AggregationLimits:
        return self._limits

    @property
    def sink(self):
        with self._lock:
            return self._sink

    @property
    def active_mcs_entry(self) -> McsTableEntry:
        return self._transmitter.active_mcs_entry

    def select_mcs_entry(self, entry: McsTableEntry) -> None:
        self._transmitter.select_mcs_entry(entry)

    def set_gain(self, gain_db: float) -> float:
        """Change the running radio's transmit gain; returns the readback."""

        return set_transport_gain(self.sink, gain_db)

    def set_tx_lead(self, seconds: float) -> tuple[float, float]:
        """Change the running radio's TX lead: (before, now), seconds."""

        return set_transport_tx_lead(self.sink, seconds)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="tx-worker", daemon=True)
        self._thread.start()

    def attach(self, sink) -> None:
        """Start one transport and send through it until it is detached."""

        sink.start()
        with self._lock:
            self._sink = sink

    def attach_from(self, factory) -> str:
        sink = factory()
        self.attach(sink)
        return sink.description

    def detach(self) -> None:
        with self._lock:
            sink, self._sink = self._sink, None
        if sink is not None:
            sink.stop()

    def submit(self, source: str, payload: bytes, *, reliable: bool = False) -> bool:
        """Queue one message; False (the caller counts it) when the queue is full.

        ``reliable``: it is sent again if it is lost (with ``retx``).

        With ``max_queue_wait_s`` also False while the oldest queued message has
        waited longer than that: the worker is not keeping up, and a new message
        would wait longer still (counted in ``rejected_queue_wait`` too).
        """

        now = self._clock()
        cap = self._max_queue_wait_s
        if cap is not None:
            with self._queue.mutex:
                oldest = self._queue.queue[0].submitted_at if self._queue.queue else None
            if oldest is not None and now - oldest > cap:
                self.rejected_queue_wait += 1
                return False
        try:
            self._queue.put_nowait(_Submitted(source, payload, now, reliable))
            return True
        except queue.Full:
            return False

    def wake(self) -> None:
        """From another thread: ``retx`` has something to send, or will earlier than it said."""

        with self._queue.mutex:
            self._woken = True
            self._queue.not_empty.notify()

    def _take(self, timeout: float) -> _Submitted | None:
        """The next message; None after ``timeout``, or as soon as :meth:`wake` is called."""

        try:
            if self._retx is None:
                return self._queue.get(timeout=timeout)
            with self._queue.not_empty:
                if not self._queue.queue and not self._woken:
                    self._queue.not_empty.wait(timeout)
                if self._woken:
                    self._woken = False
                    return None
            return self._queue.get_nowait()
        except queue.Empty:
            return None

    def _run(self) -> None:
        pending: deque[_Pending] = deque()
        unsent: _Encoded | None = None
        tried: _Encoded | None = None  # the burst self._attempt counts for
        # An engine child's bridge batches its events (engine._EventSink):
        # send them once per iteration (one burst, or one idle wait).  The
        # flush at the top ends the previous iteration, whichever
        # ``continue`` ended it.
        flush = getattr(self._bridge, "flush_events", None) or (lambda: None)
        while not self._stop.is_set():
            try:
                flush()
            except Exception as error:
                self._event_flush_failed(error)
            sink = self.sink
            self._poll_on_air(sink)
            if sink is None:
                # Hold the queue rather than draining it into nothing.  Time
                # without a radio is no failure: a new radio starts afresh.
                self._streak = None
                self._stop.wait(0.1)
                continue
            try:
                if unsent is None and self._retx is not None:
                    unsent = self._encode_retx()
                if unsent is None:
                    if not pending:
                        first = self._take(self._idle_timeout())
                        if first is None:
                            unsent = self._encode_idle_control()
                            if unsent is None:
                                continue
                        else:
                            self._admit(pending, first)
                    if unsent is None:
                        if not self._fill(pending):
                            continue  # something goes before the data
                        unsent = self._encode_next(pending)
                # Logging only: which hand-over of this burst this is.
                if unsent is not tried:
                    tried, self._attempt = unsent, 0
                self._attempt += 1
                # The minimum burst interval runs from start to start: a
                # Pluto push of a long burst blocks for about its airtime, so
                # stamping after the push returned would add the whole
                # interval as idle air after every long burst.
                handed_at = self._clock()
                ticket = None
                if self._on_air_sink is sink:
                    ticket, self._next_ticket = self._next_ticket, self._next_ticket + 1
                try:
                    accepted = self._send_when_there_is_room(sink, unsent.burst.samples, ticket)
                except Exception as error:
                    verdict = self._send_failed(sink, unsent, error, handed_at)
                    if verdict == "raise":
                        raise  # not a retrying sink: dropped and reported below, as always
                    if verdict == "drop":
                        unsent = None  # retries given up; counted and reported
                        self._held_messages = sum(piece.is_last for piece in pending)
                    # "keep": as after a detach (below), it goes out first next time.
                    continue
                if not accepted:
                    # The radio was stopped underneath us.  The burst keeps
                    # its sequence numbers and goes out first on the next one.
                    continue
                # --events: stamped here, the moment the transport took it.
                accepted_at = (
                    None if self._events is None else (time.monotonic(), time.time())
                )
                self._accepted_bursts += 1
                self._streak = None
                # Kept for on_air only: a policy without it gets none, and the
                # sink's reports are still taken (and dropped) every iteration.
                if ticket is not None and getattr(self._policy, "on_air", None) is not None:
                    self._in_flight[ticket] = unsent.burst
                    if len(self._in_flight) > _IN_FLIGHT_MAX:
                        self._in_flight.popitem(last=False)
                        self.on_air_forgotten += 1
                self._last_burst_at = handed_at
                self._plot_buffers.set_samples(unsent.burst.samples)
                if self._retx is not None:
                    self._retx.on_sent(unsent.burst, self._clock())
                self._report(unsent, accepted_at)
                if self._policy is not None:
                    self._policy_call("on_sent", None, self._policy.on_sent,
                                      unsent.burst, self._clock())
            except Exception as error:  # surfaced in the window, never silent
                text = f"{type(error).__name__}: {error}"
                if self._encode_dropped_now:
                    text = (
                        f"encode failed, {self._encode_dropped_now} datagram(s) dropped "
                        f"({self.dropped_encode_datagrams} so far): {text}"
                    )
                    self._encode_dropped_now = 0
                self._report_error("worker", text)
                # Never spin on an error that repeats every iteration.
                self._stop.wait(_ERROR_BACKOFF_S)
            unsent = None
            self._held_messages = sum(piece.is_last for piece in pending)
        try:
            flush()
        except Exception as error:
            self._event_flush_failed(error)

    def _event_flush_failed(self, error: Exception) -> None:
        """Events that cannot be sent must not end the transmit thread.

        Reported as an event, at most once per second, and the first time on
        stderr too: the event may travel the very channel that is failing.
        """

        text = f"event flush failed: {type(error).__name__}: {error}"
        if not self._event_flush_reported:
            self._event_flush_reported = True
            print(f"[tx] {text}", file=sys.stderr, flush=True)
        try:
            self._report_error("event_flush", text)
        except Exception:
            pass

    def _send_failed(
        self, sink, unsent: _Encoded, error: Exception, attempted_at: float
    ) -> str:
        """Count a send that raised; "keep", "drop" or "raise" the burst.

        "raise" (a sink without ``retry_failed_send``): the burst is counted
        as dropped and the caller's error path drops and reports it, exactly
        as before retries existed.  A retrying sink detached while sending
        (``detach`` stops it, so its send may raise) is a detach: "keep",
        nothing counted.  Otherwise the attempt joins the sink's failure
        streak and the worker backs off (the wait ends at once on ``stop``):
        "keep" while the burst is within its retry bound, "drop" (counted)
        once it is not or the streak has given up.  An attempt that started
        more than ``_streak_gap_s`` after the previous failure returned opens
        a new streak: a quiet spell in between is no outage, so a lone later
        failure is retried again.  The reports are guarded: a failing report
        never costs the kept burst.
        """

        retry = getattr(sink, "retry_failed_send", False) is True
        if retry and self.sink is not sink:
            return "keep"
        self.send_failures += 1
        if not retry:
            self._count_send_drop(unsent)
            return "raise"
        now = self._clock()
        streak = self._streak
        if (
            streak is None
            or streak.sink is not sink
            or attempted_at - streak.last_failed_at > self._streak_gap_s
        ):
            streak = self._streak = _SendStreak(sink, now)
        streak.attempts += 1
        if streak.burst is not unsent:
            streak.burst, streak.burst_since, streak.burst_attempts = unsent, now, 0
        streak.burst_attempts += 1
        verdict = "keep"
        newly_given_up = False
        if streak.gave_up or (
            streak.burst_attempts >= _SEND_GIVE_UP_ATTEMPTS
            and now - streak.burst_since >= _SEND_GIVE_UP_S
        ):
            newly_given_up = not streak.gave_up
            streak.gave_up = True
            self._count_send_drop(unsent)
            verdict = "drop"
        if (
            newly_given_up
            or streak.reported_at is None
            or now - streak.reported_at >= _SEND_STREAK_REPORT_S
        ):
            self._report_streak(streak, now, error)
        streak.last_failed_at = now
        self._stop.wait(_ERROR_BACKOFF_S)
        return verdict

    def _count_send_drop(self, unsent: _Encoded) -> None:
        self.dropped_send_failed_bursts += 1
        self.dropped_send_failed += len(unsent.burst.datagrams)
        if self._events is not None:
            burst = unsent.burst
            self._log_drop(
                "send_failed",
                burst.sequences[0] if burst.sequences else None,
                len(burst.sequences),
                burst.mcs_index,
                len(burst.control_sequences),
                burst.control_sequences[0] if burst.control_sequences else None,
            )

    def _log_drop(self, reason: str, first_sequence: int | None, subframes: int,
                  mcs: int | None, control_subframes: int,
                  control_sequence: int | None) -> None:
        """A ``tx_dropped`` event (``events`` only); never raises into the worker."""

        try:
            self._events("tx_dropped", {
                "mono": time.monotonic(), "wall": time.time(), "reason": reason,
                "first_sequence": first_sequence, "subframes": subframes,
                "control_subframes": control_subframes, "control_sequence": control_sequence,
                "mcs": mcs, "attempt": self._attempt if reason == "send_failed" else 0,
            })
        except Exception:
            pass

    def _report_streak(self, streak: _SendStreak, now: float, error: Exception) -> None:
        """Report a failure streak; it counts as reported only once a report went out."""

        state = (
            f"gave up: {self.dropped_send_failed_bursts} burst(s), "
            f"{self.dropped_send_failed} datagram(s) dropped so far; one attempt per "
            "burst until a send succeeds"
            if streak.gave_up
            else "the burst is kept and sent again"
        )
        text = (
            f"{type(error).__name__}: {error} (send failing for "
            f"{now - streak.started_at:.1f} s, {streak.attempts} attempt(s); {state})"
        )
        try:
            emitted = self._report_error("send", text)
        except Exception:  # e.g. the window is being torn down
            emitted = False
        if emitted:
            streak.reported_at = now

    def _report_error(self, kind: str, text: str) -> bool:
        """Emit ``text`` at once, then at most once per second per ``kind``.

        Returns whether it was emitted (False: suppressed and counted).
        """

        now = self._clock()
        last, suppressed = self._error_reports.get(kind, (None, 0))
        if last is not None and now - last < _ERROR_REPORT_S:
            self._error_reports[kind] = (last, suppressed + 1)
            return False
        suffix = f" (+{suppressed} more)" if suppressed else ""
        self._error_reports[kind] = (now, 0)
        self._bridge.failed.emit(text + suffix)
        return True

    def _policy_call(self, name: str, fallback, method, *args, **kwargs):
        """Call one policy method; on an exception report it and return ``fallback``."""

        try:
            return method(*args, **kwargs)
        except Exception as error:
            self.policy_errors += 1
            self._policy_failed = True
            self._report_error(
                f"policy.{name}", f"policy {name}: {type(error).__name__}: {error}"
            )
            return fallback

    def _poll_on_air(self, sink) -> None:
        """Hand the sink's on-air reports to the policy's optional ``on_air``.

        Tickets belong to one sink: when the radio changes, the old one's last
        reports are taken (a stopped sink still has those it handed over) and the
        rest forgotten (dropped before they were handed over: no report).
        """

        if sink is not self._on_air_sink:
            if self._on_air_sink is not None:
                self._dispatch_on_air(self._on_air_sink)
            self._in_flight.clear()
            self._on_air_sink = sink if callable(getattr(sink, "take_on_air", None)) else None
            return
        if sink is not None:
            self._dispatch_on_air(sink)

    def _dispatch_on_air(self, sink) -> None:
        try:
            reports = sink.take_on_air()
        except Exception as error:
            self._report_error("on_air", f"take_on_air: {type(error).__name__}: {error}")
            return
        if not reports:
            return
        on_air = getattr(self._policy, "on_air", None)
        if on_air is None:
            return
        profile = self._transmitter.profile
        guard_s = profile.guard_pre_samples / float(profile.sample_rate)
        pair = sink.clock_pair
        for ticket, device_time_s in reports:
            burst = self._in_flight.pop(ticket, None)
            if burst is not None:
                self._policy_call("on_air", None, on_air, burst, device_time_s + guard_s, pair)

    def _poll_wait(self, wait: float) -> float:
        """``wait``, or less while on-air reports are due."""

        return min(wait, _ON_AIR_POLL_S) if self._in_flight else wait

    def _admit(self, pending: deque[_Pending], item: _Submitted) -> None:
        """Fragment one submitted message onto the end of ``pending``."""

        pieces = self._transmitter.fragment_message(item.payload)
        for index, piece in enumerate(pieces):
            pending.append(_Pending(piece, item, index == len(pieces) - 1))
        self._held_messages += 1

    def _subframe_cap(self) -> int:
        return self._limits.max_subframes if self._limits.enabled else 1

    def _fill(self, pending: deque[_Pending]) -> bool:
        """Move queued messages into ``pending`` until a burst could be full.

        False if ``retx`` has something to send first; what was moved stays there.

        Messages are fragmented only once they are about to be planned, so a
        long queue does not turn into a long list of datagrams here, and the
        window's queue count keeps meaning messages.
        """

        cap = self._subframe_cap()
        self._planned_mcs = None
        while len(pending) < cap:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            self._admit(pending, item)
        if not self._limits.enabled or not pending:
            return True
        # The effective deadline is the later of the max-wait one and the
        # minimum burst interval since the previous burst; the loop below
        # ends early as soon as the burst cannot take more.
        deadlines = []
        if self._limits.max_wait_s > 0.0:
            deadlines.append(pending[0].message.submitted_at + self._limits.max_wait_s)
        if self._limits.min_burst_interval_s > 0.0 and self._last_burst_at is not None:
            deadlines.append(self._last_burst_at + self._limits.min_burst_interval_s)
        if not deadlines:
            return True
        deadline = max(deadlines)
        # Sized at the entry the burst will get: a policy's, not the
        # transmitter's active one (node_app never changes that one).
        entry = self._fill_entry()
        if self._events is not None:
            # plan_burst below sizes at the active entry when entry is None.
            planned = self._transmitter.active_mcs_entry if entry is None else entry
            self._planned_mcs = planned.index
        while len(pending) < cap and not self._stop.is_set():
            datagrams = [piece.datagram for piece in pending]
            if self._transmitter.plan_burst(
                datagrams, self._limits, entry, **self._classes(pending)
            ) < len(datagrams):
                return True  # already more than one burst holds; waiting gains nothing
            now = self._clock()
            remaining = deadline - now
            if remaining <= 0.0:
                return True
            if self._retx is not None:
                wait = self._retx.wait_s(now, self._last_entry())
                if wait is not None and not self._policy_failed:
                    if wait <= 0.0:
                        return False
                    remaining = min(remaining, wait)
            item = self._take(self._poll_wait(remaining))
            if item is None:
                if self._in_flight:
                    self._poll_on_air(self.sink)
                elif self._retx is None:
                    return True
                continue
            self._admit(pending, item)
        return True

    def _fill_entry(self) -> McsTableEntry | None:
        """The entry ``_fill`` sizes the burst with; None means the active one.

        ``entry_for_next_burst`` makes the decision and has side effects (the
        LA algorithm, events, counts), so it is called once per burst, by
        ``_encode_next`` as always; here the policy's side-effect-free
        ``peek_next_entry`` is used when it has one.
        """

        if self._policy is None:
            return None
        peek = getattr(self._policy, "peek_next_entry", None)
        if peek is None:
            return None
        entry = self._policy_call("peek_next_entry", None, peek)
        # Only an entry that can be planned: anything else would make plan_burst
        # raise in _fill on every pass instead of waiting at the active entry.
        if isinstance(entry, McsTableEntry) and why_not_sendable(entry, v6_tx=True) is None:
            return entry
        return None

    def _last_entry(self) -> McsTableEntry:
        """The format of the data now: what a retransmission must not be faster than."""

        return self._fill_entry() or self._transmitter.active_mcs_entry

    def _encode_retx(self) -> _Encoded | None:
        """What goes before new data: a STATUS that is due, then blocks to send again."""

        now = self._clock()
        if self._policy is not None and self._retx.status_due(now):
            plan = self._policy_call(
                "control_plan", ControlPlan(), self._policy.control_plan, now, idle=True
            )
            encoded = self._policy_call(
                "control_entry", None, self._encode_control, plan.payloads
            )
            if encoded is not None:
                return encoded
        again = self._retx.next_retransmission(now, self._last_entry())
        if again is None:
            return None
        return _Encoded(self._transmitter.encode_retransmission(again), ())

    def _encode_next(self, pending: deque[_Pending]) -> _Encoded:
        """Plan and encode the next burst from the head of ``pending``.

        With a policy, one entry serves both the plan and the encode, and the
        plan's CONTROL payloads count against the caps; a standalone plan
        returns a control-only burst and leaves ``pending`` for the next one.
        """

        payloads: tuple[bytes, ...] = ()
        if self._policy is None:
            entry = self._transmitter.active_mcs_entry
        else:
            # A failing policy falls back to the active entry with no CONTROL
            # payload, so the data keeps flowing.
            now = self._clock()
            entry = self._policy_call(
                "entry_for_next_burst", None, self._policy.entry_for_next_burst, now
            )
            if entry is None:
                entry = self._transmitter.active_mcs_entry
            plan = self._policy_call(
                "control_plan", ControlPlan(), self._policy.control_plan, now, idle=False
            )
            if plan.standalone and plan.payloads:
                encoded = self._policy_call(
                    "control_entry", None, self._encode_control, plan.payloads
                )
                if encoded is not None:
                    return replace(encoded, standalone=True)
            else:
                payloads = tuple(plan.payloads)
        datagrams = [piece.datagram for piece in pending]
        take = self._transmitter.plan_burst(
            datagrams,
            self._limits,
            entry,
            extra_mpdu_lengths=[control_mpdu_length(payload) for payload in payloads],
            **self._classes(pending),
        )
        pieces = tuple(pending.popleft() for _ in range(take))
        before = None if self._events is None else self._next_sequence()
        try:
            burst = self._transmitter.encode_datagrams(
                [piece.datagram for piece in pieces], entry=entry, control_payloads=payloads,
                **self._classes(pieces), **self._status(control_only=False),
            )
        except Exception:
            # Encoding is deterministic: the same pieces would fail again on
            # every retry and stall the queue behind them, so they are dropped
            # (as before), counted here and reported by the caller.
            self.encode_failures += 1
            self.dropped_encode_datagrams += len(pieces)
            self._encode_dropped_now = len(pieces)
            if self._events is not None:
                self._log_encode_drop(before, len(pieces), entry, len(payloads))
            raise
        return _Encoded(burst, pieces, self._planned_mcs)

    def _next_sequence(self) -> int | None:
        return getattr(self._transmitter, "next_sequence", None)

    def _log_encode_drop(self, before: int | None, count: int, entry, controls: int) -> None:
        """Log datagrams an encode dropped; their sequences only if it had assigned them.

        An encode that raised after numbering the datagrams used up
        ``count`` sequences (the receiver will see that gap); one that raised
        before did not, and ``first_sequence`` is None.
        """

        try:
            after = self._next_sequence()
            numbered = (
                before is not None and after is not None
                and (after - before) % 65536 == count and count > 0
            )
            self._log_drop("encode_failed", before if numbered else None, count,
                           getattr(entry, "index", None), controls, None)
        except Exception:
            pass

    def _idle_timeout(self) -> float:
        """How long the idle worker may wait for a message (0.1 s without a policy)."""

        if self._policy is None:
            return 0.1
        if self._policy_failed:
            self._policy_failed = False
            return _ERROR_BACKOFF_S
        now = self._clock()
        wait = self._policy_call("idle_wait_s", None, self._policy.idle_wait_s, now)
        if self._retx is not None:
            retx_wait = self._retx.wait_s(now, self._last_entry())
            wait = min((w for w in (wait, retx_wait) if w is not None), default=None)
        # At least 1 ms, so a policy that stays due without a plan cannot spin.
        return self._poll_wait(0.1 if wait is None else min(0.1, max(0.001, float(wait))))

    def _encode_idle_control(self) -> _Encoded | None:
        """A control-only burst if the policy has one due while idle, else None."""

        if self._policy is None:
            return None
        now = self._clock()
        wait = self._policy_call("idle_wait_s", None, self._policy.idle_wait_s, now)
        if wait is None or wait > 0.0:
            return None
        plan = self._policy_call(
            "control_plan", ControlPlan(), self._policy.control_plan, now, idle=True
        )
        if not plan.payloads:
            return None
        return self._policy_call("control_entry", None, self._encode_control, plan.payloads)

    def _encode_control(self, payloads: tuple[bytes, ...]) -> _Encoded:
        assert self._policy is not None
        burst = self._transmitter.encode_datagrams(
            (), entry=self._policy.control_entry(), control_payloads=tuple(payloads),
            **self._status(control_only=True),
        )
        return _Encoded(burst, ())

    # What ``retx`` adds to the transmitter's arguments; nothing without it.

    def _classes(self, pieces: Iterable[_Pending]) -> dict[str, frozenset[int]]:
        if self._retx is None:
            return {}
        return {"reliable": frozenset(
            index for index, piece in enumerate(pieces) if piece.message.reliable
        )}

    def _status(self, *, control_only: bool) -> dict[str, tuple[Status, bytes] | None]:
        if self._retx is None:
            return {}
        return {"status": self._retx.status(self._clock(), control_only=control_only)}

    def _retx_fields(self, burst: OutgoingBurst) -> dict[str, object] | None:
        if self._retx is None:
            return None
        again = burst.carried if burst.is_retransmission else None
        return {
            "bid": burst.burst_id,
            "try": 1 if again is None else 1 + again.attempt,
            "orig_bid": None if again is None else again.original_burst_id,
            "rel": sequence_runs(burst.sequences[index] for index in burst.reliable),
            "status": burst.status is not None,
        }

    def _report(self, sent: _Encoded, accepted_at: tuple[float, float] | None = None) -> None:
        burst = sent.burst
        mono, wall = (None, None) if accepted_at is None else accepted_at
        control_sequence = burst.control_sequences[0] if burst.control_sequences else None
        if not sent.pieces:
            self._bridge.sent.emit(
                SentRecord(
                    source="control" if burst.control_only else "retx",
                    text="",
                    byte_count=0,
                    message_count=0,
                    subframe_count=0,
                    sample_count=burst.sample_count,
                    first_sequence=burst.sequence,
                    mcs_index=burst.mcs_index,
                    mcs_label=describe_mcs_entry(mcs_entry(burst.mcs_index)),
                    control_subframes=len(burst.control_sequences),
                    control_only=burst.control_only,
                    control_sequence=control_sequence,
                    standalone=sent.standalone,
                    attempt=self._attempt,
                    n=self._accepted_bursts,
                    mono=mono,
                    wall=wall,
                    retx=self._retx_fields(burst),
                )
            )
            return
        first = sent.pieces[0].message
        self._bridge.sent.emit(
            SentRecord(
                source=first.source,
                text=qt_runtime.preview_payload(first.payload),
                byte_count=burst.payload_bytes,
                message_count=sum(piece.is_last for piece in sent.pieces),
                subframe_count=burst.subframe_count,
                sample_count=burst.sample_count,
                first_sequence=burst.sequence,
                mcs_index=burst.mcs_index,
                mcs_label=describe_mcs_entry(mcs_entry(burst.mcs_index)),
                control_subframes=len(burst.control_sequences),
                control_sequence=control_sequence,
                planned_mcs=sent.planned_mcs,
                attempt=self._attempt,
                n=self._accepted_bursts,
                mono=mono,
                wall=wall,
                retx=self._retx_fields(burst),
            )
        )

    def _send_when_there_is_room(self, sink, samples, ticket=None) -> bool:
        """Block this worker until the transport accepts the burst.

        The radio's queue is short by design, and a batch of messages fills it
        far faster than the air can drain it.  Dropping the overflow would
        report loss the link never caused, so the worker waits instead: the
        transmit thread paces itself against the radio and the window stays
        responsive because the wait is not on the UI thread.
        """

        while not self._stop.is_set():
            if (sink.send(samples) if ticket is None else sink.send(samples, ticket)):
                return True
            if self.sink is not sink:
                return False  # the radio was stopped underneath us
            self._poll_on_air(sink)
            self._stop.wait(0.005)
        return False

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self.detach()


class IngressListener:
    """Accept application bytes over UDP and feed them to the transmitter.

    ``reuse_address`` keeps ``SO_REUSEADDR``, as tx_app always had.  On Linux
    that lets a second process bind the same UDP port and silently take its
    traffic; ``reuse_address=False`` makes such a clash fail with
    EADDRINUSE instead.
    """

    def __init__(self, host: str, port: int, submit, *, reuse_address: bool = True) -> None:
        self._address = (host, int(port))
        self._reuse_address = bool(reuse_address)
        self._submit = submit
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.datagrams = 0
        # Datagrams the transmit worker refused because its send queue was
        # full: counted, where they used to vanish silently.
        self.dropped_queue_full = 0

    @property
    def address(self) -> str:
        return f"{self._address[0]}:{self._address[1]}"

    def start(self) -> None:
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if self._reuse_address:
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._socket.bind(self._address)
        except OSError:
            self._socket.close()
            self._socket = None
            raise
        self._socket.settimeout(0.2)
        self._thread = threading.Thread(target=self._run, name="tx-ingress", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        assert self._socket is not None
        while not self._stop.is_set():
            try:
                payload, _ = self._socket.recvfrom(1 << 16)
            except TimeoutError:
                continue
            except OSError:
                return
            self.datagrams += 1
            if self._submit("udp", payload) is False:
                self.dropped_queue_full += 1

    def stop(self) -> None:
        self._stop.set()
        if self._socket is not None:
            self._socket.close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


class TransmitWindow(QtWidgets.QWidget):
    """The transmit demo window."""

    def __init__(
        self,
        resolved: options.ResolvedOptions,
        ingress_port: int,
        *,
        build_sink,
        radio_panel: RadioPanel | None = None,
        ui_fps: int = options.DEFAULT_UI_FPS,
        log_lines: int = options.DEFAULT_LOG_LINES,
        process_engine: bool = False,
        ready_file: str | None = None,
        stats_log=None,
    ) -> None:
        super().__init__()
        self._log_lines = log_lines
        self._stats_log = stats_log
        self._resolved = resolved
        self._build_sink = build_sink
        self._panel = radio_panel
        self._ready_file = ready_file
        self._bridge = _Bridge()
        self._plot_buffers = PlotBuffers(max_symbol_batches=1)
        if process_engine:
            from .engine import ProcessTransmitWorker

            # The child owns the UDP ingress too; build_sink must be picklable.
            self._worker = ProcessTransmitWorker(
                resolved.profile,
                resolved.mcs_entry,
                self._bridge,
                self._plot_buffers,
                ingress_port=ingress_port,
                ui_fps=ui_fps,
                aggregation=resolved.aggregation,
                cpu_cores=resolved.cpu_cores,
            )
            self._ingress = None
        else:
            self._worker = TransmitWorker(
                MessageTransmitter(resolved.profile, mcs_entry=resolved.mcs_entry),
                self._bridge,
                self._plot_buffers,
                aggregation=resolved.aggregation,
            )
            self._ingress = IngressListener("127.0.0.1", ingress_port, self._worker.submit)
        self._ingress_address = f"127.0.0.1:{ingress_port}"
        self._started = time.monotonic()
        self._goodput_now = RateMeter()
        self._messages = 0
        self._bursts = 0
        self._subframes = 0
        self._messages_base = 0
        self._bursts_base = 0
        self._subframes_base = 0
        self._bytes = 0
        self._samples = 0
        self._sample_rate = float(resolved.profile.sample_rate)
        self._selection = None
        self._dashboard = TxDashboard(self._sample_rate)
        self._last_view: TxView | None = None

        self.setWindowTitle("OFDM message link - transmitter")
        self.resize(1040, 780)
        self._build_ui()

        self._bridge.sent.connect(self._on_sent)
        self._bridge.failed.connect(self._on_failed)

        self._worker.start()
        if self._ingress is not None:
            self._ingress.start()
        self._status.setText(f"UDP ingress open on {self._ingress_address}")

        if self._panel is None:
            # UDP needs no device choice, so the transport comes up with the
            # window and there is nothing for the operator to select.
            description = self._worker.attach_from(functools.partial(self._build_sink, None))
            options.mark_ready(self._ready_file, description)
        else:
            self._panel.startRequested.connect(self._start_radio)
            self._panel.stopRequested.connect(self._stop_radio)
            self._panel.gainChangeRequested.connect(self._change_gain)

        self._plot_timer = QtCore.QTimer(self)
        self._plot_timer.timeout.connect(self._refresh_plot)
        self._plot_timer.start(max(1, round(1000 / ui_fps)))
        self._stats_timer = QtCore.QTimer(self)
        self._stats_timer.timeout.connect(self._refresh_stats)
        self._stats_timer.start(500)

    # -- radio lifecycle --------------------------------------------------

    def _start_radio(self, selection) -> None:
        if self._panel is None:
            return
        self._panel.set_running(True, f"starting {selection.describe()}\u2026")
        QtWidgets.QApplication.processEvents()
        try:
            description = self._worker.attach_from(
                functools.partial(self._build_sink, selection)
            )
        except Exception as error:
            self._panel.set_running(False, f"{type(error).__name__}: {error}")
            self._status.setText(f"radio did not start: {error}")
            self._refresh_tab_collapse()
            return
        self._sample_rate = float(selection.sample_rate)
        self._dashboard.sample_rate = self._sample_rate
        self._selection = selection
        self._panel.set_running(True, f"transmitting on {description}")
        options.mark_ready(self._ready_file, selection.describe())
        self._refresh_tab_collapse()
        self._status.setText(
            f"RADIO ON - {selection.describe()}. "
            f"{self._worker.pending} queued message(s) will go out now."
        )

    def _minimum_gain_warning(self) -> str | None:
        """Warn when the transmitter is on but as good as off.

        Transmit gain defaults to the bottom of the device's range so that
        starting a radio never keys an amplifier at an arbitrary power.  The
        cost of that default is that a first run looks broken rather than
        quiet, so say which it is.
        """

        if self._selection is None or self._panel is None:
            return None
        minimum, maximum = self._panel.gain_range_db()
        if self._selection.gain_db > minimum + 3.0:
            return None
        return (
            f"TX gain is {self._selection.gain_db:g} dB, the minimum for this device. "
            f"Bursts are going out but the receiver will almost certainly hear nothing. "
            f"Raise Gain on the Hardware tab (range {minimum:g}-{maximum:g} dB); "
            "it takes effect immediately."
        )

    def _change_gain(self, gain_db: float) -> None:
        """Apply a gain the operator changed while the radio runs."""

        try:
            self._worker.set_gain(self._panel.device_gain_db(gain_db))
        except Exception as error:
            self._panel.show_status(f"gain change failed: {error}", error=True)
            return
        if self._selection is not None:
            self._selection = replace(self._selection, gain_db=float(gain_db))
        self._panel.show_status(f"TX gain set to {gain_db:g} dB while transmitting")

    def _stop_radio(self) -> None:
        self._selection = None
        options.clear_ready(self._ready_file)
        self._worker.detach()
        if self._panel is not None:
            self._panel.set_running(False, "radio stopped; no RF is being emitted")
        self._status.setText("radio stopped")
        self._refresh_tab_collapse()

    # -- construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Top: evidence line, cards, MCS selector, light and trend.  Below: tabs."""

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(4)
        layout.addWidget(widgets.one_line_banner(options.evidence_banner(self._resolved)))

        # In a widget, not a bare layout, so a short window can fold it.
        self._cards = QtWidgets.QWidget()
        cards = QtWidgets.QHBoxLayout(self._cards)
        cards.setContentsMargins(0, 0, 0, 0)
        self._goodput_card = widgets.Card("Goodput (2 s)")
        self._airtime_card = widgets.Card("Airtime (2 s)")
        self._queue_card = widgets.Card("Queue")
        for card in (self._goodput_card, self._airtime_card, self._queue_card):
            cards.addWidget(card)
        mcs_card = widgets.Card("MCS for next message")
        self._mcs_combo = QtWidgets.QComboBox()
        for entry in tx_menu_entries(
            self._resolved.mcs_entry, v6_tx=self._resolved.profile.v6_tx
        ):
            self._mcs_combo.addItem(mcs_menu_label(entry, self._sample_rate), entry.index)
        selected = self._mcs_combo.findData(self._resolved.mcs_entry.index)
        self._mcs_combo.setCurrentIndex(selected)
        self._mcs_combo.currentIndexChanged.connect(self._on_mcs_changed)
        mcs_card.replace_value(self._mcs_combo)
        cards.addWidget(mcs_card)
        self._light_card = widgets.LightCard("TX")
        self._light_card.set_light(
            tx_light(radio_on=False, faults_10s=0, queue_rising=False, airtime=0.0)
        )
        if self._resolved.uses_radio:
            self._light_card.set_badge("RF OFF", "grey")
        else:
            self._light_card.set_badge("SIMULATED", "grey")
        cards.addWidget(self._light_card, stretch=1)
        self._reset_button = widgets.reset_button()
        self._reset_button.clicked.connect(self._reset_stats)
        cards.addWidget(self._reset_button)
        layout.addWidget(self._cards)

        # Only UHD reports late or underflowed bursts; a Pluto and the
        # simulated channel have no such events to name.
        fault = "UHD transmit fault" if self._resolved.transport == "uhd" else "transmit fault"
        self._trend = TrendPlot(
            f"Last 60 s (red: {fault})",
            primary_label="Goodput",
            primary_scale=1e6,
            primary_unit="Mbit/s",
            secondary_label="Airtime",
            secondary_unit="%",
            secondary_range=(0.0, 100.0),
        )
        layout.addWidget(self._trend, stretch=1)

        self._tabs = widgets.tab_area()
        layout.addWidget(self._tabs, stretch=3)

        send = QtWidgets.QWidget()
        left = QtWidgets.QVBoxLayout(send)
        self._mcs_detail = QtWidgets.QLabel()
        self._mcs_detail.setWordWrap(True)
        left.addWidget(self._mcs_detail)
        self._mcs_warning = QtWidgets.QLabel()
        self._mcs_warning.setWordWrap(True)
        self._mcs_warning.setStyleSheet("color:#b35c00; font-weight:bold;")
        left.addWidget(self._mcs_warning)
        self._show_mcs_details(self._resolved.mcs_entry)

        entry = QtWidgets.QHBoxLayout()
        self._input = QtWidgets.QLineEdit()
        self._input.setPlaceholderText("Type a message and press Enter to transmit it")
        self._input.returnPressed.connect(self._send_typed)
        send_button = QtWidgets.QPushButton("Send")
        send_button.clicked.connect(self._send_typed)
        entry.addWidget(self._input, stretch=1)
        entry.addWidget(send_button)
        left.addLayout(entry)

        repeat = QtWidgets.QHBoxLayout()
        repeat.addWidget(QtWidgets.QLabel("Loss test:"))
        self._repeat_count = QtWidgets.QSpinBox()
        self._repeat_count.setRange(1, 5000)
        self._repeat_count.setValue(100)
        repeat.addWidget(self._repeat_count)
        repeat.addWidget(QtWidgets.QLabel("numbered messages"))
        burst_button = QtWidgets.QPushButton("Send batch")
        burst_button.clicked.connect(self._send_batch)
        repeat.addWidget(burst_button)
        repeat.addStretch(1)
        left.addLayout(repeat)
        left.addStretch(1)
        self._tabs.addTab(send, "Send")

        self._spectrum = SpectrumPlot("Last transmitted burst")
        self._tabs.addTab(self._spectrum, "Signal")

        hardware = QtWidgets.QWidget()
        hardware_layout = QtWidgets.QVBoxLayout(hardware)
        hardware_layout.addWidget(_profile_label(self._resolved))
        if self._panel is not None:
            hardware_layout.addWidget(self._panel)
        self._hardware_text = widgets.monospace_view()
        hardware_layout.addWidget(self._hardware_text, stretch=1)
        self._hardware_text.setMinimumHeight(200)
        hardware_page = widgets.scroll_page(hardware)
        self._tabs.addTab(hardware_page, "Hardware")

        self._log = widgets.monospace_view()
        self._log.setMaximumBlockCount(self._log_lines)
        self._tabs.addTab(self._log, "Log")
        if self._panel is not None and not bool(getattr(self._panel, "_auto_start", False)):
            # Nothing is sent until a device is chosen, and that is on this tab.
            self._tabs.setCurrentWidget(hardware_page)

        self._status = QtWidgets.QLabel()
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(event)
        self._refresh_tab_collapse()

    def _refresh_tab_collapse(self) -> None:
        widgets.apply_tab_collapse(
            self,
            self._tabs,
            choosing_radio=widgets.choosing_radio(self._panel),
            live_view=(self._cards, self._trend),
        )

    # -- actions ---------------------------------------------------------

    def _on_mcs_changed(self, combo_index: int) -> None:
        del combo_index
        entry = mcs_entry(int(self._mcs_combo.currentData()))
        try:
            self._worker.select_mcs_entry(entry)
        except Exception as error:
            self._status.setText(f"MCS change failed: {error}")
            return
        self._show_mcs_details(entry)
        self._status.setText(
            f"{describe_mcs_entry(entry)} will apply to the next encoded message"
        )

    def _show_mcs_details(self, entry: McsTableEntry) -> None:
        airtime_ms = _airtime_ms(self._resolved, entry)
        limits = self._resolved.aggregation
        if limits.enabled:
            aggregation = (
                f"up to {limits.max_subframes} datagrams share a burst of at most "
                f"{limits.max_burst_airtime_s * 1e3:g} ms"
            )
        else:
            aggregation = "aggregation off: one datagram per burst"
        self._mcs_detail.setText(
            f"Spectral efficiency {entry.spectral_efficiency:.2f} bit/symbol; "
            f"a full {self._resolved.profile.frame_payload_bytes}-byte frame is a "
            f"{airtime_ms:.2f} ms burst at "
            f"{self._resolved.profile.sample_rate / 1e6:g} MS/s, guards included; "
            f"{aggregation}."
        )
        hidden = not entry.tx_visible
        self._mcs_warning.setText(
            "WARNING: experiment-only entry. It is decodable but not offered by "
            "default, because its threshold has not been measured on hardware "
            "or it is expected to sit above the radio's EVM floor."
            if hidden
            else ""
        )
        self._mcs_warning.setVisible(hidden)

    def _send_typed(self) -> None:
        text = self._input.text()
        if not text:
            return
        if not self._worker.submit("typed", text.encode("utf-8")):
            self._status.setText("send queue is full; the transport is not keeping up")
            return
        self._input.clear()
        if self._worker.sink is None:
            self._status.setText(
                f"queued ({self._worker.pending}); nothing is transmitted until you start the radio"
            )

    def _send_batch(self) -> None:
        total = int(self._repeat_count.value())
        accepted = 0
        for index in range(1, total + 1):
            payload = f"seq-test {index}/{total}".encode()
            if not self._worker.submit("batch", payload):
                break
            accepted += 1
        self._status.setText(
            f"queued {accepted} of {total} batch messages"
            + ("" if accepted == total else "; queue filled up")
        )

    # -- slots -----------------------------------------------------------

    def _on_sent(self, record: SentRecord) -> None:
        self._messages += record.message_count
        self._bursts += 1
        self._subframes += record.subframe_count
        self._bytes += record.byte_count
        self._samples += record.sample_count
        stamp = time.strftime("%H:%M:%S")
        qt_runtime.append_line_following_tail(
            self._log,

            f"{stamp}  seq {record.first_sequence:5d}  "
            f"{record.byte_count:6d} B  {record.subframe_count:2d} subframe(s)  "
            f"{record.mcs_label}  [{record.source}]  {record.text}"
        )

    def _refresh_plot(self) -> None:
        snapshot = self._plot_buffers.snapshot()
        if snapshot.samples is not None:
            self._spectrum.set_samples(
                snapshot.samples,
                sample_rate=self._resolved.profile.sample_rate,
            )
        self._spectrum.refresh()

    def _on_failed(self, message: str) -> None:
        self._status.setText(f"transmit error: {message}")

    def _refresh_stats(self) -> None:
        now = time.monotonic()
        elapsed = max(now - self._started, 1e-9)
        self._goodput_now.update(now, self._bytes)
        sink = self._worker.sink
        snapshot = None if sink is None else sink.snapshot()
        faults = None if snapshot is None else snapshot.get("uhd_faults")
        pending = self._worker.pending
        view = self._dashboard.refresh(
            now,
            radio_on=sink is not None,
            sent_bytes=self._bytes,
            samples=self._samples,
            pending=pending,
            faults=faults if isinstance(faults, dict) else None,
        )
        self._last_view = view
        self._goodput_card.set_value(f"{view.goodput_bps / 1e6:.3f}", "Mbit/s sent")
        self._airtime_card.set_value(f"{view.airtime * 100:.1f} %", "transmit duty")
        self._queue_card.set_value(f"{pending}", "messages queued to send")
        self._light_card.set_light(view.light)
        health = self._tx_health(snapshot, pending)
        if self._stats_log is not None:
            self._write_stats_log(now, elapsed, view, health, snapshot)
        if self._resolved.uses_radio:
            self._light_card.set_badge(
                *(("RF ON", "red") if sink is not None else ("RF OFF", "grey"))
            )
        self._trend.set_points(view.trend)

        if self._tabs.isVisible():
            qt_runtime.set_text_preserving_scroll(
                self._hardware_text,
                follow_tail=False,
                text=self._hardware_rows(view, snapshot, elapsed),
            )

        warning = self._minimum_gain_warning()
        if warning is not None and self._messages > 0:
            self._status.setStyleSheet("color:#b35c00; font-weight:bold;")
            self._status.setText(warning)
        elif warning is None:
            self._status.setStyleSheet("")

    def _aggregation_text(self) -> str:
        limits = self._resolved.aggregation
        if not limits.enabled:
            return "aggregation off"
        return (
            f"cap {limits.max_subframes} / {limits.max_burst_airtime_s * 1e3:g} ms / "
            f"{limits.max_psdu_bytes} B, wait {limits.max_wait_s * 1e3:g} ms, "
            f"min interval {limits.min_burst_interval_s * 1e3:g} ms"
        )

    def _ingress_dropped(self) -> int:
        if self._ingress is None:
            return int(getattr(self._worker, "ingress_dropped_queue_full", 0))
        return self._ingress.dropped_queue_full

    def _tx_health(self, snapshot, pending: int) -> dict:
        return tx_health(
            snapshot,
            queue_datagrams=pending,
            ingress_dropped_queue_full=self._ingress_dropped(),
            send_failures=getattr(self._worker, "send_failures", None),
            dropped_send_failed=getattr(self._worker, "dropped_send_failed", None),
            dropped_encode_failed=getattr(self._worker, "dropped_encode_datagrams", None),
        )

    def _write_stats_log(self, now: float, elapsed: float, view: TxView, health, snapshot) -> None:
        """One JSON line per stats refresh; every counter is cumulative."""

        transport = None
        if snapshot is not None:
            transport = dict(snapshot)
            faults = transport.get("uhd_faults")
            if isinstance(faults, dict):
                transport["uhd_faults"] = {k: v for k, v in faults.items() if k != "events"}
        record = {
            "t": round(now, 3),
            # Wall clock (Unix seconds) beside the monotonic ``t``, so the line can be
            # lined up with other machines' logs without a separate clock offset.
            "wall_time": round(time.time(), 3),
            "elapsed_s": round(elapsed, 3),
            "messages_sent": self._messages,
            "bursts_sent": self._bursts,
            "subframes_sent": self._subframes,
            "application_bytes": self._bytes,
            "goodput_bps": round(view.goodput_bps, 1),
            "airtime": round(view.airtime, 4),
            # Averages since the start (or the last stats reset).  The two fields above
            # are 2 s windows and fall to 0 once traffic stops; these keep the run's value.
            "goodput_avg_bps": round(8.0 * view.totals["sent_bytes"] / elapsed, 1),
            "airtime_avg": round(view.totals["samples"] / self._sample_rate / elapsed, 4),
            "ingress_datagrams": (
                self._worker.ingress_datagrams if self._ingress is None else self._ingress.datagrams
            ),
            "tx_health": health,
            "transport": transport,
        }
        self._stats_log.write(json.dumps(record, default=str) + "\n")
        self._stats_log.flush()

    def _hardware_rows(self, view: TxView, snapshot, elapsed: float) -> str:
        airtime = view.totals["samples"] / self._sample_rate
        bursts = self._bursts - self._bursts_base
        subframes = self._subframes - self._subframes_base
        ingress = (
            self._worker.ingress_datagrams if self._ingress is None else self._ingress.datagrams
        )
        rows = [
            f"radio              {'ON' if snapshot is not None else 'off':>10}",
            f"messages sent      {self._messages - self._messages_base:10d}   (since reset)",
            f"bursts sent        {bursts:10d}",
            f"subframes/burst    {subframes / bursts if bursts else 0.0:10.2f}"
            f"   ({self._aggregation_text()})",
            f"application bytes  {view.totals['sent_bytes']:10d}",
            f"waveform airtime   {airtime:10.3f} s"
            f"  ({airtime / elapsed * 100:.1f}% duty since reset)",
            f"offered goodput    {view.totals['sent_bytes'] * 8 / elapsed:10.0f} bit/s"
            "   (average since reset)",
            f"udp ingress        {ingress:10d} datagrams"
            f"   ({self._ingress_dropped()} dropped: send queue full)",
            f"active MCS         {describe_mcs_entry(self._worker.active_mcs_entry)}",
            "",
        ]
        if snapshot is None:
            rows.append("transport: no radio started")
            return "\n".join(rows)
        faults = snapshot.get("uhd_faults")
        if isinstance(faults, dict):
            rows.append("UHD faults:")
            rows += [f"  {key:<28} {value}" for key, value in faults.items() if key != "events"]
            rows.append("")
        rows.append("transport:")
        rows += [
            f"  {key:<28} {value}" for key, value in snapshot.items() if key != "uhd_faults"
        ]
        return "\n".join(rows)

    def _reset_stats(self) -> None:
        """Zero what this window shows; the radio keeps transmitting."""

        now = time.monotonic()
        sink = self._worker.sink
        snapshot = None if sink is None else sink.snapshot()
        faults = None if snapshot is None else snapshot.get("uhd_faults")
        self._dashboard.reset(
            now,
            sent_bytes=self._bytes,
            samples=self._samples,
            faults=faults if isinstance(faults, dict) else None,
        )
        self._messages_base = self._messages
        self._bursts_base = self._bursts
        self._subframes_base = self._subframes
        self._started = now
        self._goodput_now = RateMeter()
        self._trend.set_points(())
        self._status.setText("stats reset; the radio kept running")

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # noqa: N802 (Qt override)
        self._plot_timer.stop()
        self._stats_timer.stop()
        if self._ingress is not None:
            self._ingress.stop()
        self._worker.stop()
        stats_log, self._stats_log = self._stats_log, None
        if stats_log is not None:
            stats_log.close()
        options.clear_ready(self._ready_file)
        super().closeEvent(event)


def _profile_label(resolved: options.ResolvedOptions) -> QtWidgets.QLabel:
    described = resolved.profile.describe()
    text = (
        f"startup {describe_mcs_entry(resolved.mcs_entry)} | "
        f"frame payload {described['frame_payload_bytes']} B "
        f"({described['max_message_payload_bytes']} B usable) | "
        f"sample rate {resolved.profile.sample_rate / 1e6:g} MS/s must match; "
        "the receiver learns MCS/FEC from each burst header"
    )
    label = QtWidgets.QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color:#9fb3c8; padding:2px;")
    return label


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ofdm-message-tx",
        description="One-way OFDM message transmitter with a Qt demo window.",
    )
    options.add_common_arguments(parser)
    app = parser.add_argument_group("transmitter")
    app.add_argument(
        "--ingress-port",
        type=int,
        default=options.DEFAULT_INGRESS_PORT,
        help=(
            "localhost UDP port that accepts application bytes to transmit "
            f"(default: {options.DEFAULT_INGRESS_PORT})"
        ),
    )
    app.add_argument(
        "--peak-amplitude",
        type=float,
        default=0.7,
        help="scale each burst to this peak magnitude before transmission (default: 0.7)",
    )
    app.add_argument(
        "--engine",
        choices=("process", "thread"),
        default="process",
        help=(
            "process runs the radio, encoder and UDP ingress in a child process so "
            "the GUI cannot stall them; thread keeps them in this process "
            "(default: process)"
        ),
    )
    app.add_argument(
        "--stats-log",
        default=None,
        metavar="PATH",
        help=(
            "append one JSON line per stats refresh: messages, bursts, goodput, airtime and "
            "tx_health (queue depths, ingress drops, bursts rejected, UHD underflow and late, "
            "send_failures, and datagrams dropped after a failed send or encode: "
            "dropped_send_failed, dropped_encode_failed)"
        ),
    )
    app.add_argument(
        "--stats-log-max-mb",
        type=_stats_log_max_mb,
        default=log_limits.DEFAULT_MAX_MB,
        metavar="MB",
        help=f"rotate the stats log at this many MiB; 0 = no limit "
        f"(default: {log_limits.DEFAULT_MAX_MB:g})",
    )
    app.add_argument(
        "--stats-log-backups",
        type=_stats_log_backups,
        default=log_limits.DEFAULT_BACKUPS,
        metavar="N",
        help=f"rotated stats logs to keep (default: {log_limits.DEFAULT_BACKUPS})",
    )
    options.add_aggregation_arguments(parser)
    rf = parser.add_argument_group("RF safety gate")
    rf.add_argument(
        "--enable-rf",
        action="store_true",
        help="required for --transport uhd or pluto; this process will key a transmitter",
    )
    rf.add_argument(
        "--acknowledgement",
        default=None,
        help=f"must be exactly {options.RF_ACKNOWLEDGEMENT!r}",
    )
    return parser


def _airtime_ms(resolved: options.ResolvedOptions, entry: McsTableEntry) -> float:
    """Airtime of a burst carrying one full-size frame, guards included."""

    profile = resolved.profile
    body = ampdu_body_length([FRAME_OVERHEAD_BYTES + profile.frame_payload_bytes])
    samples = v5_burst_samples_with_guards(
        entry, body, profile.guard_pre_samples, profile.guard_post_samples
    )
    return samples / profile.sample_rate * 1000.0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    resolved = options.resolve(args)
    options.apply_performance_options(args)
    if resolved.profile.v6_tx:
        options.check_new_format(resolved)
    # After --cpu-affinity, so cpu_cores 0 counts the pinned CPUs.  Plots use
    # NumPy too; keep its BLAS pool from spinning idle cores.
    options.apply_cpu_budget(resolved)
    if resolved.uses_radio:
        # Taken before any window exists, so a process that was not authorised
        # to transmit cannot become one by clicking Start.
        options.require_rf_capability(args)

    # The QApplication must stay referenced: collecting it before the first
    # QWidget is constructed aborts the process.
    application = qt_runtime.create_application()
    panel = (
        RadioPanel(
            direction="tx",
            center_frequency_hz=resolved.config.phy.center_frequency,
            sample_rate=resolved.config.phy.sample_rate,
            backend=resolved.transport,
            preferred_serial=args.serial,
            preferred_antenna=args.antenna or resolved.config.radio.tx_antenna,
            preferred_channel=args.channel,
            preferred_gain_db=args.gain,
            auto_start=args.auto_start,
        )
        if resolved.uses_radio
        else None
    )
    window = TransmitWindow(
        resolved,
        args.ingress_port,
        build_sink=functools.partial(options.build_sink, args, resolved),
        radio_panel=panel,
        ui_fps=args.ui_fps,
        log_lines=args.log_lines,
        process_engine=args.engine == "process",
        ready_file=args.ready_file,
        stats_log=open_stats_log(args),
    )
    return qt_runtime.run_window(window, application, args.geometry)


if __name__ == "__main__":
    raise SystemExit(main())
