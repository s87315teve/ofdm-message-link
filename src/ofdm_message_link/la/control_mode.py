"""Whether this node's control packets use the normal or the long-range opening (SPEC v6.1 5.2).

Each node runs one :class:`ControlModeSelector` for what it *sends*.  It looks at how
well the peer says it hears us, not at how well we hear the peer: the two directions
differ in power and interference.  Pure computation: the caller supplies every time, and
there is no I/O, clock or thread.

===========  ============================================================================
``long``     any of
             ``silent``   no valid control packet from the peer for ``silent_s``
             ``unheard``  at least two reports in a row heard none of our bursts, though
                          we sent at least 3 in the time they cover
             ``weak``     two SNRs in a row, in as many reports, below ``enter_snr_db``
             ``data``     our data itself is being sent at MCS 20-23
``normal``   for ``exit_hold_s`` without a break, and in at least 5 reports: SNR at least
             ``exit_snr_db``, the peer not silent, our bursts not ``unheard``, data not at
             MCS 20-23
===========  ============================================================================

"Report" above is :data:`WINDOW_S` of what the peer reported: shorter ones are put
together, their SNR weighted by the preambles heard, so the outcome does not depend on how
often the peer reports.

A node starts in ``long`` with reason ``start``, and the reason of ``normal`` is
``good``.  While ``long`` waits out ``exit_hold_s`` it keeps the reason it had.  A report
that heard nothing has no SNR: it counts towards ``unheard`` only, and a single one does
not break the hold.  With control packets alone, one per report, ``unheard`` takes three
reports.  ``fixed`` is the reason when ``la.control.mode`` pins the mode.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from .api import FeedbackReport

Mode = Literal["normal", "long"]
REPORTS_TO_ENTER = 2
SENT_TO_ENTER = 3
REPORTS_TO_EXIT = 5
# Reports are judged once they cover this long, a little less than the 0.1 s between two
# reports of a peer that has nothing but statistics to send.
WINDOW_S = 0.095
# Sent bursts are kept this long, to be matched with the window of a late report.
_SENT_HISTORY_S = 3.0


@dataclass(frozen=True, slots=True)
class ControlModeSettings:
    """``la.control`` of the configuration; the names are its keys."""

    mode: str = "auto"
    enter_snr_db: float = 3.0
    exit_snr_db: float = 6.0
    silent_s: float = 0.5
    exit_hold_s: float = 1.0

    def __post_init__(self) -> None:
        if self.mode not in ("auto", "normal", "long"):
            raise ValueError(f"la.control.mode must be auto, normal or long, not {self.mode!r}")


@dataclass(frozen=True, slots=True)
class ControlDecision:
    """The mode of the next control packet, and what put it there."""

    mode: Mode
    reason: str


@dataclass(slots=True)
class _Window:
    """The reports since the last judgement, put together."""

    begin_s: float
    preambles: int = 0
    unheard_sent: int = 0  # sent while a report heard nothing
    snr_db_sum: float = 0.0
    snr_weight: int = 0


class ControlModeSelector:
    """Feed it what happens, in time order; ask :meth:`decide` before each control packet."""

    def __init__(self, settings: ControlModeSettings | None = None) -> None:
        self._settings = ControlModeSettings() if settings is None else settings
        self._mode: Mode = "long"
        self._reason = "start"
        self._started_s: float | None = None
        self._last_heard_s: float | None = None
        self._session: int | None = None
        self._sent: deque[float] = deque()
        self._window: _Window | None = None
        self._judged_s: float | None = None  # end of the last window
        self._peer_snr_db: float | None = None
        self._weak_reports = 0
        self._unheard_reports = 0
        self._unheard_sent = 0
        self._good_since_s: float | None = None
        self._good_reports = 0

    def on_sent(self, now_s: float) -> None:
        """We sent a burst, data or control."""

        self._sent.append(now_s)
        while now_s - self._sent[0] > _SENT_HISTORY_S:
            self._sent.popleft()

    def on_heard(self, now_s: float) -> None:
        """A valid control packet of the peer arrived.  :meth:`on_feedback` includes this."""

        if self._silent(now_s):
            self._restart_hold()
        self._last_heard_s = now_s

    def on_feedback(self, now_s: float, report: FeedbackReport) -> None:
        """The peer's report arrived: how it heard us."""

        self.on_heard(now_s)
        if report.session_id != self._session:
            # The peer restarted: its counts start again, and so does the evidence.
            self._session = report.session_id
            self._weak_reports = self._unheard_reports = self._unheard_sent = 0
            self._window = self._judged_s = None
            self._restart_hold()
        end = now_s - report.age_s
        begin = end - report.window_s
        window = self._window
        if window is None:
            since = begin if self._judged_s is None else min(begin, self._judged_s)
            window = self._window = _Window(since)
        window.preambles += report.preambles
        if report.preambles == 0:
            window.unheard_sent += sum(begin <= sent < end for sent in self._sent)
        if report.snr_mean_db is not None:
            weight = max(report.preambles, 1)
            window.snr_db_sum += weight * report.snr_mean_db
            window.snr_weight += weight
        if end - window.begin_s >= WINDOW_S:
            self._window, self._judged_s = None, end
            self._judge(now_s, window)

    def _judge(self, now_s: float, window: _Window) -> None:
        if window.preambles == 0:
            self._unheard_reports += 1
            self._unheard_sent += window.unheard_sent
            if self._unheard():
                self._restart_hold()
        else:
            self._unheard_reports = self._unheard_sent = 0
        if window.snr_weight == 0:
            self._peer_snr_db = None
            return
        snr_db = self._peer_snr_db = window.snr_db_sum / window.snr_weight
        self._weak_reports = (
            self._weak_reports + 1 if snr_db < self._settings.enter_snr_db else 0
        )
        if snr_db < self._settings.exit_snr_db:
            self._restart_hold()
            return
        if self._good_since_s is None:
            self._good_since_s = now_s
        self._good_reports += 1

    def decide(self, now_s: float, *, data_long: bool) -> ControlDecision:
        """``data_long``: data are being sent with the long opening (MCS 20-23)."""

        if self._settings.mode != "auto":
            return ControlDecision(self._settings.mode, "fixed")  # type: ignore[arg-type]
        if self._started_s is None:
            self._started_s = now_s
        reason = self._reason_for_long(now_s, data_long)
        if reason in ("data", "silent"):
            self._restart_hold()
        if reason is not None:
            self._mode, self._reason = "long", reason
        elif self._mode == "long" and self._held(now_s):
            self._mode, self._reason = "normal", "good"
        return ControlDecision(self._mode, self._reason)

    def snapshot(self) -> Mapping[str, object]:
        """JSON-able state for the stats and the LA log."""

        return {
            "setting": self._settings.mode,
            "mode": self._mode if self._settings.mode == "auto" else self._settings.mode,
            "reason": self._reason if self._settings.mode == "auto" else "fixed",
            "peer_hears_us_snr_db": self._peer_snr_db,
            "good_reports": self._good_reports,
        }

    def _reason_for_long(self, now_s: float, data_long: bool) -> str | None:
        if data_long:
            return "data"
        if self._silent(now_s):
            return "silent"
        if self._unheard():
            return "unheard"
        if self._weak_reports >= REPORTS_TO_ENTER:
            return "weak"
        return None

    def _silent(self, now_s: float) -> bool:
        """Nothing from the peer for ``silent_s``, counted from the first decision at first."""

        since = self._started_s if self._last_heard_s is None else self._last_heard_s
        return since is not None and now_s - since >= self._settings.silent_s

    def _unheard(self) -> bool:
        return self._unheard_reports >= REPORTS_TO_ENTER and self._unheard_sent >= SENT_TO_ENTER

    def _held(self, now_s: float) -> bool:
        return (
            self._good_since_s is not None
            and now_s - self._good_since_s >= self._settings.exit_hold_s
            and self._good_reports >= REPORTS_TO_EXIT
        )

    def _restart_hold(self) -> None:
        self._good_since_s = None
        self._good_reports = 0


__all__ = ["ControlDecision", "ControlModeSelector", "ControlModeSettings"]
