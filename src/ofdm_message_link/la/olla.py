"""Default link adaptation: LTE-style inner and outer loop (``--link-adaptation olla``).

Inner loop: the filtered peer SNR plus an offset picks the highest ladder
rung whose threshold it clears, with hysteresis (going up needs the new
rung's threshold + ``hysteresis_up_db`` for ``up_hold_reports`` reports in a
row that carry a fresh SNR -- a keepalive without preambles neither counts
nor resets the run -- and ``min_dwell_s`` since the last change; going down
is immediate).

The SNR filter (time constant ``snr_tau_s``) restarts from the report when
``snr_drop_reports`` fresh reports in a row lie more than ``snr_drop_db``
below it: a fast attack on a step down, such as a TX gain step or a
blockage.  The plain filter needs 0.25 s to bring a 13 dB drop under the
next rungs' thresholds, and at hundreds of subframes per second the bursts
sent meanwhile at the old MCS were most of a step's loss (about 190
subframes in the M3 runs, 2.3 of the 3.3-3.6 % measured over the 30 s at
-20 dB).  Requiring two reports keeps a single outlier from doing it (the
window mean scatters by about 1.2 dB, with a long low tail), and so does a
report whose window straddles the step.  Replayed through this rule, the
M3 reports restart the filter once in about 9 node-minutes away from the
gain steps.

Outer loop (OLLA): per DATA subframe, the offset moves by ``+step_up_db``
for one the peer received and ``-step_down_db`` for one it lost, so it stops
drifting when ``step_up * ok = step_down * lost``: the loss settles at
``step_up / (step_up + step_down)``, which the default
``step_up = step_down * t / (1 - t)`` makes the target ``t`` (1 %: there is
no HARQ to recover losses, unlike LTE's 10 %).

The subframes of one aggregate fail together, so a report can lose dozens
at once.  To bound the reaction to one report without biasing that
equilibrium, a report's whole update is scaled by a gain that depends on
the report size only, never on its outcome::

    gain = min(1, n_cap / n_avg),   n_cap = max_report_down_db / step_down_db

where ``n_avg`` is a running mean of the subframes per report.  A report of
typical size whose every subframe was lost moves the offset by
``-max_report_down_db`` at once (2 dB), and a lossless one by
``+max_report_down_db * t / (1 - t)``; small reports (``n_avg <= n_cap``)
get the plain per-subframe steps.  Scaling good and bad reports alike keeps
the drift zero exactly at loss ``t``, also when whole windows are lost
together.  (The earlier per-report clamp cut only the lossy reports and moved
the equilibrium to about 4 % at 16 subframes per report and 9 % at 40.)
A hard clamp of ``-2 * max_report_down_db`` / ``+max_report_up_db`` per
report remains for outliers, such as a report that carries the losses of
an outage; it does not bind for reports of typical size.

Fixed mode (``on_mode("fixed")``, from the controller): the outer loop is
frozen and no up step is prepared, because the reports then describe the
operator's MCS; the counter baselines and the SNR filter keep following
the reports, so learning resumes cleanly with the same offset when the
mode returns to ``"auto"``.  (Freezing was chosen over resetting the
offset: what was learned before the operator stepped in stays valid.)

Stale: with no accepted report for ``stale_after_s``, or when reports keep
arriving but none has heard a burst sent more than ``stale_after_s`` ago
(no preambles and no DATA subframes: the forward link is dead), the MCS
steps down one rung per ``stale_step_s``, not below ``fallback_mcs`` (default:
the slowest rung).

Reports about bursts of the new format also carry the SNR seen over the whole
burst.  The smaller of it (median) and the preamble SNR is used, so an error
the preamble does not show counts too, the distortion of a clipped burst among
them.  The share of bursts that clipped is only reported: holding the rate on
it as well would leave a link that always clips at its slowest entry.

The ladder offers discrete rates, so the realised loss reaches the target
only where the SNR sits near a threshold.  Elsewhere the best rung loses
less than the target, the offset rises to ``offset_max_db`` and stays there.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping

from ofdm_link.phy.mcs_table import McsTableEntry, tx_entries

from .api import (
    Decision,
    FeedbackDelta,
    FeedbackReport,
    FeedbackTracker,
    LaContext,
    SentBurst,
)
from .thresholds import build_ladder, load_thresholds, rung_at_or_below

_N_AVG_WEIGHT = 0.1  # running mean of the report size: about the last 10 reports
_OUTLIER_FACTOR = 2.0  # hard per-report clamp, in units of max_report_down_db


class OllaLinkAdaptation:
    """Threshold table + hysteresis (inner loop) and loss-driven offset (outer)."""

    def __init__(
        self,
        context: LaContext,
        *,
        target_loss: float = 0.01,
        step_down_db: float = 0.5,
        step_up_db: float | None = None,
        max_report_down_db: float = 2.0,
        max_report_up_db: float = 0.5,
        offset_min_db: float = -10.0,
        offset_max_db: float = 3.0,
        initial_offset_db: float = 0.0,
        snr_tau_s: float = 0.10,
        snr_drop_db: float | None = 6.0,
        snr_drop_reports: int = 2,
        hysteresis_up_db: float = 1.0,
        hysteresis_down_db: float = 0.0,
        up_hold_reports: int = 2,
        min_dwell_s: float = 0.10,
        stale_after_s: float = 0.5,
        stale_step_s: float = 0.5,
        fallback_mcs: int | None = None,
        skip_outer_on_overflow: bool = True,
        outer_loop: bool = True,
        thresholds: str | None = None,
    ) -> None:
        if not 0.0 < target_loss < 1.0:
            raise ValueError("target_loss must be in (0, 1)")
        if offset_min_db > offset_max_db:
            raise ValueError("offset_min_db must not exceed offset_max_db")
        if stale_step_s <= 0:
            raise ValueError("stale_step_s must be positive")
        if snr_drop_db is not None and not snr_drop_db > 0:
            raise ValueError("snr_drop_db must be positive (or None to disable)")
        if int(snr_drop_reports) < 1:
            raise ValueError("snr_drop_reports must be at least 1")
        if thresholds is not None:
            self._thresholds: Mapping[int, float] = load_thresholds(thresholds)
            self._ladder: tuple[McsTableEntry, ...] = build_ladder(
                self._thresholds, tx_entries(v6_tx=context.v6_tx)
            )
        else:
            self._thresholds = context.thresholds_db
            self._ladder = tuple(context.ladder)
        if not self._ladder:
            raise ValueError("the MCS ladder is empty: no entry the node may send has a threshold")
        self.target_loss = float(target_loss)
        self.step_down_db = float(step_down_db)
        self.step_up_db = (
            self.step_down_db * self.target_loss / (1.0 - self.target_loss)
            if step_up_db is None
            else float(step_up_db)
        )
        self.max_report_down_db = float(max_report_down_db)
        self.max_report_up_db = float(max_report_up_db)
        self.offset_min_db = float(offset_min_db)
        self.offset_max_db = float(offset_max_db)
        self.snr_tau_s = float(snr_tau_s)
        self.snr_drop_db = None if snr_drop_db is None else float(snr_drop_db)
        self.snr_drop_reports = int(snr_drop_reports)
        self.hysteresis_up_db = float(hysteresis_up_db)
        self.hysteresis_down_db = float(hysteresis_down_db)
        self.up_hold_reports = int(up_hold_reports)
        self.min_dwell_s = float(min_dwell_s)
        self.stale_after_s = float(stale_after_s)
        self.stale_step_s = float(stale_step_s)
        self.skip_outer_on_overflow = bool(skip_outer_on_overflow)
        self.outer_loop = bool(outer_loop)
        self._floor = (
            0
            if fallback_mcs is None
            else self._position(rung_at_or_below(self._ladder, fallback_mcs).index)
        )

        self._cur = self._position(
            rung_at_or_below(self._ladder, context.initial_mcs_index).index
        )
        self._offset = min(max(float(initial_offset_db), self.offset_min_db), self.offset_max_db)
        self._snr_f: float | None = None
        self._snr_t: float | None = None
        self._snr_eff: float | None = None
        self._snr_low_run = 0  # fresh reports in a row more than snr_drop_db below SNR_f
        self._up_cand: int | None = None
        self._up_count = 0
        # Duplicates, peer restarts (session id, feedback gap, counters going
        # backwards) and the counter differences.
        self._feedback = FeedbackTracker(rebaseline_after_s=self.stale_after_s)
        self._n_avg: float | None = None  # running mean of DATA subframes per report
        self._n_cap = (
            self.max_report_down_db / self.step_down_db
            if self.step_down_db > 0 and self.max_report_down_db > 0
            else math.inf
        )
        self._started_t: float | None = None
        self._last_feedback_t: float | None = None
        self._next_stale_t: float | None = None
        # First burst sent since the last report that showed the forward link
        # alive (preambles, or DATA subframes counted); see decide().
        self._unanswered_since_t: float | None = None
        self._frozen = False  # fixed mode: no outer-loop update, no up candidate
        self._last_change_t: float | None = None
        self._reason = "init"
        self._now: float | None = None
        self._counts = {
            "reports": 0,
            "ignored_reports": 0,
            "peer_rebaselines": 0,
            "overflow_skips": 0,
            "changes": 0,
            "subframes_ok": 0,
            "subframes_lost": 0,
            "snr_drops": 0,
        }

    # -- helpers --------------------------------------------------------

    def _position(self, mcs_index: int) -> int:
        for position, entry in enumerate(self._ladder):
            if entry.index == mcs_index:
                return position
        raise ValueError(f"MCS {mcs_index} is not on the ladder")

    def _threshold(self, position: int) -> float:
        return float(self._thresholds[self._ladder[position].index])

    def _change(self, position: int, now_s: float) -> None:
        self._cur = position
        self._last_change_t = now_s
        self._counts["changes"] += 1
        self._up_count = 0
        self._up_cand = None

    @property
    def ladder(self) -> tuple[McsTableEntry, ...]:
        return self._ladder

    @property
    def offset_db(self) -> float:
        return self._offset

    @property
    def mcs_index(self) -> int:
        return self._ladder[self._cur].index

    # -- LinkAdaptation ---------------------------------------------------

    def on_mode(self, mode: str) -> None:
        """``"fixed"`` freezes the outer loop and the up run; ``"auto"`` resumes."""

        self._frozen = mode == "fixed"
        self._up_count = 0
        self._up_cand = None

    def on_sent(self, burst: SentBurst) -> None:
        if self._unanswered_since_t is None:
            self._unanswered_since_t = burst.t_s

    def on_feedback(self, report: FeedbackReport) -> None:
        t = report.received_t_s
        if t is None:
            t = self._now if self._now is not None else time.monotonic()
        delta = self._feedback.update(report, t)
        if delta is None:
            self._counts["ignored_reports"] += 1
            return
        self._counts["reports"] += 1
        if delta.rebaselined not in (None, "first"):
            self._counts["peer_rebaselines"] += 1
        self._last_feedback_t = t
        alive = report.preambles > 0 or (
            delta.rebaselined is None and delta.ok + delta.lost > 0
        )
        if alive:
            self._unanswered_since_t = None
            self._next_stale_t = None
        # A keepalive that carries no new SNR must not count toward an up step.
        fresh_snr = report.preambles > 0 and report.snr_mean_db is not None

        if fresh_snr:
            snr = float(report.snr_mean_db)
            if report.sinr_median_db is not None:
                snr = min(snr, float(report.sinr_median_db))
            low = (
                self._snr_f is not None
                and self.snr_drop_db is not None
                and snr < self._snr_f - self.snr_drop_db
            )
            self._snr_low_run = self._snr_low_run + 1 if low else 0
            if (
                self._snr_f is None
                or self._snr_t is None
                or self.snr_tau_s <= 0
                or self._snr_low_run >= self.snr_drop_reports
            ):
                self._snr_f = snr
                if self._snr_low_run:
                    self._counts["snr_drops"] += 1
                self._snr_low_run = 0
            else:
                weight = 1.0 - math.exp(-max(t - self._snr_t, 0.0) / self.snr_tau_s)
                self._snr_f += weight * (snr - self._snr_f)
            self._snr_t = t

        self._outer_update(delta)

        if self._snr_f is None:
            return
        self._snr_eff = self._snr_f + self._offset
        cand = None
        for position in range(len(self._ladder) - 1, self._cur, -1):
            if self._threshold(position) + self.hysteresis_up_db <= self._snr_eff:
                cand = position
                break
        self._up_cand = None if self._frozen else cand
        if cand is None or self._frozen:
            self._up_count = 0
        elif fresh_snr:
            self._up_count += 1

    def _outer_update(self, delta: FeedbackDelta) -> None:
        if delta.rebaselined is not None:
            return  # first report, or the peer restarted: only a new baseline
        d_ok, d_lost = delta.ok, delta.lost
        self._counts["subframes_ok"] += d_ok
        self._counts["subframes_lost"] += d_lost
        if d_ok + d_lost == 0 or not self.outer_loop or self._frozen:
            return
        if self.skip_outer_on_overflow and delta.overflow_changed:
            self._counts["overflow_skips"] += 1
            return
        n = d_ok + d_lost
        self._n_avg = n if self._n_avg is None else self._n_avg + _N_AVG_WEIGHT * (
            n - self._n_avg
        )
        gain = min(1.0, self._n_cap / self._n_avg)
        step = gain * (self.step_up_db * d_ok - self.step_down_db * d_lost)
        step = min(max(step, -_OUTLIER_FACTOR * self.max_report_down_db), self.max_report_up_db)
        self._offset = min(max(self._offset + step, self.offset_min_db), self.offset_max_db)

    def decide(self, now_s: float) -> Decision:
        self._now = now_s
        reason = "hold"
        if self._started_t is None:
            self._started_t = now_s
            self._last_change_t = now_s
            reason = "init"
        reference = self._last_feedback_t if self._last_feedback_t is not None else self._started_t
        stale_since = None
        if now_s - reference > self.stale_after_s:
            stale_since = reference + self.stale_after_s  # no feedback
        dead = self._unanswered_since_t
        if dead is not None and now_s - dead > self.stale_after_s:
            # Feedback arrives but has heard none of our bursts: the forward
            # link is dead, which no SNR or loss count in the reports shows.
            since = dead + self.stale_after_s
            stale_since = since if stale_since is None else min(stale_since, since)
        if stale_since is None:
            self._next_stale_t = None
        if stale_since is not None:
            # One rung down per stale_step_s, not below the floor.
            reason = "stale"
            if self._next_stale_t is None:
                self._next_stale_t = stale_since
            while self._next_stale_t <= now_s:
                self._next_stale_t += self.stale_step_s
                if self._cur > self._floor:
                    self._change(self._cur - 1, now_s)
        elif self._snr_eff is not None and (
            self._snr_eff < self._threshold(self._cur) - self.hysteresis_down_db
        ):
            target = 0
            for position in range(self._cur - 1, -1, -1):
                if self._threshold(position) <= self._snr_eff:
                    target = position
                    break
            if target != self._cur:
                self._change(target, now_s)
                reason = "down"
        elif (
            self._up_cand is not None
            and self._up_count >= self.up_hold_reports
            and now_s - (self._last_change_t or 0.0) >= self.min_dwell_s
        ):
            self._change(self._up_cand, now_s)
            reason = "up"
        self._reason = reason
        return Decision(self.mcs_index, reason, self._snr_eff, self._offset)

    def snapshot(self) -> Mapping[str, object]:
        def rounded(value: float | None) -> float | None:
            return None if value is None else round(value, 3)

        return {
            "algorithm": "olla",
            "mcs_index": self.mcs_index,
            "reason": self._reason,
            "frozen": self._frozen,
            "snr_f_db": rounded(self._snr_f),
            "offset_db": rounded(self._offset),
            "snr_eff_db": rounded(self._snr_eff),
            "up_count": self._up_count,
            "subframes_per_report": rounded(self._n_avg),
            "ladder": [entry.index for entry in self._ladder],
            **self._counts,
        }


__all__ = ["OllaLinkAdaptation"]
