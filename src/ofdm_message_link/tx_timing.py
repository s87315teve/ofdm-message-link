"""When timed bursts go on the air: the device clock on the host's clock, and the schedule.

A timed transmitter (the B210 sink) gives each burst a ``tx_time`` on the radio's
device clock.  Reading that clock is a USB round trip, so it is read about once a
second (:class:`DeviceClock`) and the device time of "now" is the latest read plus
the host's ``time.monotonic()`` since.  The start of a burst is decided at the last
moment before its samples are handed to the radio (:class:`HandoffQueue`, called
from the GNU Radio source block's ``work()``): a Python stall before that makes the
burst go out later, with its full lead, instead of late (dropped by UHD).

Nothing here imports GNU Radio or touches a device; the clock reads come in as
:class:`ClockRead` values, so all of it runs in unit tests.

**Error budget of the clock.**  A read (host before, device, host after) puts the
device time at the middle of the two host reads, within half their difference.
Between reads the estimate drifts by the rate difference of the two clocks: the
B210's TCXO is within a few ppm, and Linux slews ``CLOCK_MONOTONIC`` by at most
500 ppm while NTP corrects it (``adjtimex``'s limit; experiment days run without
NTP).  :data:`DRIFT_BOUND` (520 ppm) is the sum, so one second after a read the
estimate is off by at most about 0.5 ms plus half the read, well inside a 3-5 ms
lead.  A burst stamped from a read older than :data:`STALE_S` (2 s: twice the read
period; a read is due on every send after :data:`REFRESH_S`, so only a stall or a
long-queued burst gets there) is pushed later by the drift bound of that age, and
counted (``stale_stamps``), rather than timed on the old read as if it were fresh.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

REFRESH_S = 1.0
"""A send reads the device clock again when the adopted read is this old."""
DRIFT_BOUND = 520e-6
"""Largest rate difference of device and host clock (500 ppm NTP slew + 20 ppm)."""
STALE_S = 2.0
"""A stamp from an older read adds ``DRIFT_BOUND * age`` and counts as stale."""
JUMP_S = 0.02
"""A read this far (beyond both reads' uncertainty) from the estimate is a new clock."""
MAX_AHEAD_S = 0.01
"""``work()`` hands a burst over only when it would start at most this long past
now + lead: GNU Radio and UHD then hold at most that much timed air, which bounds
both the latency of a backlog and what still goes out after a stop."""
HOLD_POLL_S = 0.005
"""How often a held ``work()`` looks again (a stop or a new read wakes it at once)."""
WAIT_EDGES_MS = (0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0)
"""Upper edges of the send-to-stamp wait histogram (the last bucket is everything above)."""
AUTO_LEAD_RELAX_S = 5.0
"""Auto lead: this long without a new late burst takes the lead one step down."""
AUTO_LEAD_DOWN = 0.8
"""Auto lead: one step down multiplies the excess over the setting by this."""


@dataclass(frozen=True, slots=True)
class ClockRead:
    """One device-clock read between two host ``time.monotonic()`` reads."""

    host_before: float
    device: float
    host_after: float

    @property
    def middle(self) -> float:
        return (self.host_before + self.host_after) / 2.0

    @property
    def half(self) -> float:
        return max(0.0, (self.host_after - self.host_before) / 2.0)

    def as_tuple(self) -> tuple[float, float, float]:
        return (self.host_before, self.device, self.host_after)


@dataclass(frozen=True, slots=True)
class _Fit:
    read: ClockRead
    offset: float  # device - host at the read's middle
    generation: int  # +1 for every jump of the device clock


class DeviceClock:
    """The device clock estimated from occasional reads.

    ``observe`` takes a read: the first one; one that does not fit the estimate by
    more than :data:`JUMP_S` (the device time was set again; adopted at once,
    ``generation`` +1); or one whose own uncertainty (half its round trip) is no
    worse than the current estimate's has grown to.  A slow read (the host was held
    up between its two halves) is counted and left out while the estimate is better,
    and taken once the estimate has drifted past it.  The estimate is one immutable
    object, swapped in one assignment, so ``now`` on another thread never sees half
    of a read.
    """

    def __init__(self, *, drift_bound: float = DRIFT_BOUND, jump_s: float = JUMP_S) -> None:
        self._drift = float(drift_bound)
        self._jump_s = float(jump_s)
        self._fit: _Fit | None = None
        self._lock = threading.Lock()
        self.reads = 0
        self.slow_rejected = 0
        self.jumps = 0

    @property
    def read(self) -> ClockRead | None:
        """The read the estimate stands on (a real read, never an estimate)."""

        fit = self._fit
        return None if fit is None else fit.read

    @property
    def generation(self) -> int:
        fit = self._fit
        return 0 if fit is None else fit.generation

    def observe(self, read: ClockRead) -> str:
        """Take one read: "first", "jump", "adopted" or "slow" (not adopted)."""

        if not all(math.isfinite(v) for v in read.as_tuple()):
            raise ValueError(f"clock read must be finite, not {read!r}")
        with self._lock:
            self.reads += 1
            fit = self._fit
            offset = read.device - read.middle
            if fit is None:
                self._fit = _Fit(read, offset, 0)
                return "first"
            mismatch = abs(offset - fit.offset)
            if mismatch > self._jump_s + read.half + self._uncertainty(fit, read.middle):
                self.jumps += 1
                self._fit = _Fit(read, offset, fit.generation + 1)
                return "jump"
            if read.half <= self._uncertainty(fit, read.middle):
                self._fit = _Fit(read, offset, fit.generation)
                return "adopted"
            self.slow_rejected += 1
            return "slow"

    def _uncertainty(self, fit: _Fit, host: float) -> float:
        return fit.read.half + self._drift * max(0.0, host - fit.read.middle)

    def uncertainty(self, host: float) -> float:
        fit = self._fit
        return math.inf if fit is None else self._uncertainty(fit, host)

    def age(self, host: float) -> float:
        """Host seconds since the adopted read; inf before any."""

        fit = self._fit
        return math.inf if fit is None else host - fit.read.middle

    def state(self) -> _Fit | None:
        """The estimate as one object: read it once, so a read adopted meanwhile
        (a jump) cannot mix two clocks into one stamp."""

        return self._fit

    def now(self, host: float) -> float:
        """The device time at host time ``host``.  Raises before the first read."""

        fit = self._fit
        if fit is None:
            raise RuntimeError("the device clock has not been read yet")
        return host + fit.offset

    def snapshot(self) -> dict[str, object]:
        fit = self._fit
        return {
            "reads": self.reads,
            "slow_rejected": self.slow_rejected,
            "jumps": self.jumps,
            "read_half_us": None if fit is None else round(fit.read.half * 1e6, 1),
        }


class BurstScheduler:
    """Where the next burst starts: ``max(now + lead, previous end + gap)``.

    Starts never go back and bursts never overlap, whatever the estimate of "now"
    does between two reads, because the previous end only moves forward; only a
    jump of the device clock (``restart``) forgets it, since the old schedule is on
    a clock that no longer exists.
    """

    def __init__(self, gap_s: float) -> None:
        self._gap_s = float(gap_s)
        self.next_free = -math.inf

    def earliest(self, now_device: float, lead_s: float) -> float:
        return max(now_device + lead_s, self.next_free + self._gap_s)

    def place(self, now_device: float, lead_s: float, duration_s: float) -> float:
        start = self.earliest(now_device, lead_s)
        self.next_free = start + duration_s
        return start

    def restart(self) -> None:
        self.next_free = -math.inf


class AutoLead:
    """The TX lead in use: the setting, or (``enabled``) longer after late bursts.

    ``observe(late_count, host)`` with UHD's running count of late bursts (and
    underflows): a new one doubles the excess over the setting (at least +1 ms), up
    to ``ceiling_s``; :data:`AUTO_LEAD_RELAX_S` without one takes it one step back
    toward the setting (the excess times :data:`AUTO_LEAD_DOWN`, to the setting
    once it is under 0.1 ms).  The setting is the floor; disabled, the lead is
    always the setting.  Called on one thread; ``active_s`` is one float, read
    anywhere.
    """

    def __init__(self, setting_s: float, *, enabled: bool = False,
                 ceiling_s: float = 0.04) -> None:
        self.setting_s = check_lead(setting_s)
        self.enabled = bool(enabled)
        self.ceiling_s = max(float(ceiling_s), self.setting_s)
        self.active_s = self.setting_s
        self.raises = 0
        self.relaxes = 0
        self._seen: int | None = None
        self._clean_since: float | None = None
        # set_setting (control thread) and observe (TX thread) change both
        # leads together: the one in use is never below the setting.
        self._lock = threading.Lock()

    def set_setting(self, seconds: float) -> None:
        seconds = check_lead(seconds)
        with self._lock:
            self.setting_s = seconds
            self.ceiling_s = max(self.ceiling_s, seconds)
            if not self.enabled or self.active_s < seconds:
                self.active_s = seconds

    def observe(self, late_count: int, host: float) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._observe(late_count, host)

    def _observe(self, late_count: int, host: float) -> None:
        if self._seen is None or self._clean_since is None:
            self._seen, self._clean_since = int(late_count), host
            return
        if late_count > self._seen:
            self._seen = int(late_count)
            self._clean_since = host
            excess = self.active_s - self.setting_s
            raised = min(self.ceiling_s, self.setting_s + max(2.0 * excess, excess + 1e-3))
            if raised > self.active_s:
                self.active_s = raised
                self.raises += 1
            return
        self._seen = int(late_count)
        if self.active_s > self.setting_s and host - self._clean_since >= AUTO_LEAD_RELAX_S:
            self._clean_since = host
            excess = (self.active_s - self.setting_s) * AUTO_LEAD_DOWN
            self.active_s = self.setting_s + (excess if excess >= 1e-4 else 0.0)
            self.relaxes += 1


def check_lead(seconds: float) -> float:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not (
        math.isfinite(seconds) and seconds > 0.0
    ):
        raise ValueError(f"tx_lead_seconds must be a finite positive number, not {seconds!r}")
    return float(seconds)


class TxTiming:
    """Clock, schedule and lead together: what ``work()`` asks once per burst.

    ``stamp`` is called with the queue's lock held, on the GNU Radio thread;
    ``observe_read`` on the sending thread (or the thread starting the receiver).
    ``hold()`` stops stamping until the next adopted read (``release`` after one):
    the receiver of the same radio is being started, which may set the device time
    again, and a burst timed on the old clock would wait for it inside the radio.
    """

    def __init__(self, sample_rate: float, auto: AutoLead, *, gap_s: float,
                 clock: DeviceClock | None = None, max_ahead_s: float = MAX_AHEAD_S) -> None:
        self.rate = float(sample_rate)
        self.auto = auto
        self.clock = clock if clock is not None else DeviceClock()
        self.scheduler = BurstScheduler(gap_s)
        self.max_ahead_s = float(max_ahead_s)
        self._generation = 0
        # Held: no stamps until a read taken after this host time is adopted
        # (inf while the receiver is still starting).
        self._held_until_read_after: float | None = None
        self.holds = 0
        self.stale_stamps = 0
        self.restarts = 0

    @property
    def lead_s(self) -> float:
        return self.auto.active_s

    @property
    def held(self) -> bool:
        return self._held_until_read_after is not None

    @property
    def needs_read_after_hold(self) -> bool:
        """Held, and only a new read can end it (the receiver has started)."""

        after = self._held_until_read_after
        return after is not None and math.isfinite(after)

    def observe_read(self, read: ClockRead) -> str:
        verdict = self.clock.observe(read)
        after = self._held_until_read_after
        if verdict != "slow" and after is not None and read.host_before >= after:
            self._held_until_read_after = None
        return verdict

    def hold(self) -> None:
        """Stop stamping (the device time may be set again)."""

        self.holds += 1
        self._held_until_read_after = math.inf

    def release_after(self, host: float) -> None:
        """Stamp again once a read started at or after ``host`` is adopted."""

        if self._held_until_read_after is not None:
            self._held_until_read_after = float(host)

    def _now(self, host: float) -> tuple[float, float]:
        """(device time now, extra margin for a stale read); restarts after a jump."""

        fit = self.clock.state()
        if fit is None:
            raise RuntimeError("the device clock has not been read yet")
        if fit.generation != self._generation:
            self._generation = fit.generation
            self.scheduler.restart()
            self.restarts += 1
        age = host - fit.read.middle
        margin = DRIFT_BOUND * age if age > STALE_S else 0.0
        return host + fit.offset, margin

    def wait_s(self, host: float) -> float:
        """0 when a burst may be stamped now, else how long to wait first."""

        if self.held:
            return HOLD_POLL_S
        now, margin = self._now(host)
        lead = self.auto.active_s + margin
        ahead = self.scheduler.earliest(now, lead) - (now + lead)
        return max(0.0, ahead - self.max_ahead_s)

    def stamp(self, host: float, samples: int) -> float:
        """The device time the burst's first sample goes on the air."""

        now, margin = self._now(host)
        if margin:
            self.stale_stamps += 1
        return self.scheduler.place(now, self.auto.active_s + margin, samples / self.rate)

    def scheduled_s(self, host: float) -> float:
        """Timed air not yet over: from now to the end of the last stamped burst."""

        if self.clock.read is None:
            return 0.0
        now, _ = self._now(host)
        return max(0.0, self.scheduler.next_free - now)


@dataclass(slots=True)
class _Burst:
    samples: Any
    ticket: object
    enqueued: float  # host monotonic


class HandoffQueue:
    """The bursts between ``send`` and the radio; ``fill`` is the source block's ``work()``.

    ``enqueue`` (sending thread) takes a whole burst or refuses it: ``capacity``
    bursts at most, and with ``max_scheduled_s`` no more timed air than that (the
    stamped air not yet over, :meth:`TxTiming.scheduled_s`, plus the bursts waiting
    here); a burst is always taken when nothing is scheduled, however long.

    ``fill(output)`` (GNU Radio thread) copies the next samples into ``output`` and
    only then, for the first piece of a burst, takes the time and stamps it, with as
    little as possible between that and the return.  Before the copy it waits while
    the timing is held or the burst would start more than ``max_ahead_s`` past now +
    lead (Condition.wait: no lock, no GIL; ``shutdown`` wakes it at once).  Each
    stamped burst leaves (ticket, start, enqueued, stamped) in a bounded list for
    ``take_stamped``.  After ``shutdown`` nothing more is handed out: waiting bursts
    are dropped, a burst being copied is not returned.
    """

    def __init__(self, capacity: int, timing: TxTiming, *, max_scheduled_s: float | None = None,
                 stamped_capacity: int = 1024, clock=time.monotonic,
                 idle_wait_s: float = 0.05) -> None:
        self.capacity = int(capacity)
        self.timing = timing
        self.max_scheduled_s = max_scheduled_s
        self._clock = clock
        self._idle_wait_s = idle_wait_s
        self._pending: deque[_Burst] = deque()
        self._pending_samples = 0
        self._current: _Burst | None = None
        self._offset = 0
        self._stopping = False
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._stamped: deque[tuple[object, float, float, float]] = deque()
        self._stamped_capacity = int(stamped_capacity)
        self.stamped_overflow = 0
        self.bursts_enqueued = 0
        self.bursts_emitted = 0
        self.bursts_dropped_at_stop = 0
        self.samples_enqueued = 0
        self.samples_emitted = 0
        self.rejected_scheduled = 0

    # -- sending thread ---------------------------------------------------------------

    def enqueue(self, samples, ticket: object = None) -> bool:
        with self._lock:
            if self._stopping:
                return False
            if len(self._pending) + (self._current is not None) >= self.capacity:
                return False
            if self.max_scheduled_s is not None:
                waiting = self._pending_samples / self.timing.rate
                scheduled = self.timing.scheduled_s(self._clock()) + waiting
                if scheduled > 0.0 and scheduled + samples.size / self.timing.rate > (
                    self.max_scheduled_s
                ):
                    self.rejected_scheduled += 1
                    return False
            self._pending.append(_Burst(samples, ticket, self._clock()))
            self._pending_samples += int(samples.size)
            self.bursts_enqueued += 1
            self.samples_enqueued += int(samples.size)
            self._ready.notify()
            return True

    def take_stamped(self) -> list[tuple[object, float, float, float]]:
        """(ticket, start device s, enqueued host s, stamped host s) of each burst since."""

        with self._lock:
            taken = list(self._stamped)
            self._stamped.clear()
        return taken

    def wake(self) -> None:
        """Look again (after a new clock read released a hold)."""

        with self._lock:
            self._ready.notify_all()

    def shutdown(self) -> None:
        """Hand nothing more out; wake a waiting ``fill`` at once."""

        with self._lock:
            self._stopping = True
            self.bursts_dropped_at_stop += len(self._pending) + (self._current is not None)
            self._pending.clear()
            self._pending_samples = 0
            self._current = None
            self._ready.notify_all()

    @property
    def stopping(self) -> bool:
        return self._stopping

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "capacity": self.capacity,
                "depth": len(self._pending) + (self._current is not None),
                "bursts_enqueued": self.bursts_enqueued,
                "bursts_emitted": self.bursts_emitted,
                "samples_enqueued": self.samples_enqueued,
                "samples_emitted": self.samples_emitted,
                "bursts_rejected_scheduled": self.rejected_scheduled,
                "bursts_dropped_at_stop": self.bursts_dropped_at_stop,
                "stamped_overflow": self.stamped_overflow,
            }

    # -- GNU Radio thread -------------------------------------------------------------

    def fill(self, output: np.ndarray) -> tuple[int, float | None, int]:
        """Copy into ``output``: (items, start device time or None, burst length).

        The start is given with the first piece of a burst only; the caller tags it
        there.  (0, None, 0): nothing to hand out (idle timeout or stopping).
        """

        ready = self._ready
        timing = self.timing
        with self._lock:
            if self._current is None:
                while not self._pending and not self._stopping:
                    ready.wait(self._idle_wait_s)
                if self._stopping or not self._pending:
                    return 0, None, 0
                self._current = self._pending.popleft()
                self._pending_samples -= int(self._current.samples.size)
                self._offset = 0
            burst, offset = self._current, self._offset
            if offset == 0:
                while not self._stopping:
                    wait = timing.wait_s(self._clock())
                    if wait <= 0.0:
                        break
                    ready.wait(wait)
                if self._stopping:
                    return 0, None, 0
        size = int(burst.samples.size)
        count = min(len(output), size - offset)
        output[:count] = burst.samples[offset : offset + count]
        with self._lock:
            if self._stopping or self._current is not burst:
                return 0, None, 0
            start = None
            if offset == 0:
                stamped = self._clock()
                start = timing.stamp(stamped, size)
                if len(self._stamped) < self._stamped_capacity:
                    self._stamped.append((burst.ticket, start, burst.enqueued, stamped))
                else:
                    self.stamped_overflow += 1
            self._offset = offset + count
            self.samples_emitted += count
            if self._offset == size:
                self._current = None
                self._offset = 0
                self.bursts_emitted += 1
            return count, start, size


class WaitHistogram:
    """Send-to-stamp waits, in fixed buckets (:data:`WAIT_EDGES_MS`), plus the largest."""

    def __init__(self) -> None:
        self.counts = [0] * (len(WAIT_EDGES_MS) + 1)
        self.max_ms = 0.0
        self.total = 0

    def add(self, wait_s: float) -> None:
        ms = wait_s * 1e3
        index = 0
        while index < len(WAIT_EDGES_MS) and ms > WAIT_EDGES_MS[index]:
            index += 1
        self.counts[index] += 1
        self.total += 1
        if ms > self.max_ms:
            self.max_ms = ms

    def p50_ms(self) -> float | None:
        """Upper edge of the bucket holding the median (None: none yet, inf: above all)."""

        if not self.total:
            return None
        seen = 0
        for index, count in enumerate(self.counts):
            seen += count
            if 2 * seen >= self.total:
                return WAIT_EDGES_MS[index] if index < len(WAIT_EDGES_MS) else math.inf
        return math.inf

    def snapshot(self) -> dict[str, object]:
        p50 = self.p50_ms()
        return {
            "count": self.total,
            "p50_ms_at_most": None if p50 is None or math.isinf(p50) else p50,
            "max_ms": round(self.max_ms, 3),
            "edges_ms": list(WAIT_EDGES_MS),
            "counts": list(self.counts),
        }
