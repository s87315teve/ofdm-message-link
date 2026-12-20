"""When timed bursts go on the air: the device clock on the host's clock, and the schedule.

A timed transmitter (the B210 sink) gives each burst a ``tx_time`` on the radio's
device clock.  Reading that clock is a USB round trip, so it is read about once a
second (:class:`DeviceClock`) and the device time of "now" is the latest read plus
the host's ``time.monotonic()`` since.  The start of a burst is decided at the last
moment before its samples are handed to the radio (:class:`HandoffQueue`, called
from the GNU Radio source block's ``work()``): a Python stall before that makes the
burst go out later, with its full lead, instead of late (dropped by UHD).

**Runs.**  A run is the bursts sent between one key-up of the transmitter and its end
of burst (EOB), with no sample missing in between.  Every run starts with the settle
guard's zeros.  Without ``keyed_runs`` each burst is its own run.  With it, a burst
that can still go right behind the one before is appended to the run, without guard
or gap, and when none can any more the run is closed by one zero sample with the EOB.
:meth:`TxTiming.step` alone decides which of the three comes next.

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
WAIT, OPEN, APPEND, CLOSE = range(4)
"""What ``work()`` does next (:meth:`TxTiming.step`)."""
RUN_END_SLACK_S = 1e-6
"""UHD times the underflow of a run left without an EOB 0.25 us past its last sample
(every one of 165 on a B210, 10 MS/s); one timed earlier lost samples of the run."""
RUNS_REMEMBERED = 1024
"""Ended runs kept to place an underflow in: gr-uhd polls UHD's reports only every
100 ms or so, and the shortest run takes about 0.3 ms."""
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
    """Clock, schedule, lead and the open run together: what ``work()`` asks per burst.

    ``step`` decides; ``place`` and ``close_run`` carry the decision out, at the time
    ``step`` looked at.  All three are called with the queue's lock held, on the GNU
    Radio thread; ``observe_read`` on the sending thread (or the thread starting the
    receiver).  ``hold()`` stops stamping until the next adopted read (``release``
    after one): the receiver of the same radio is being started, which may set the
    device time again, and a burst timed on the old clock would wait for it inside
    the radio.
    """

    def __init__(self, sample_rate: float, auto: AutoLead, *, gap_s: float,
                 clock: DeviceClock | None = None, max_ahead_s: float = MAX_AHEAD_S,
                 keyed_runs: bool = False) -> None:
        self.rate = float(sample_rate)
        self.auto = auto
        self.clock = clock if clock is not None else DeviceClock()
        self.scheduler = BurstScheduler(gap_s)
        self.max_ahead_s = float(max_ahead_s)
        self.keyed_runs = bool(keyed_runs)
        self._generation = 0
        # Held: no stamps until a read taken after this host time is adopted
        # (inf while the receiver is still starting).
        self._held_until_read_after: float | None = None
        self.holds = 0
        self.stale_stamps = 0
        self.restarts = 0
        # The run handed over and not closed: its tx_time and samples so far.  Only
        # whole samples are added up, so a long run's times do not drift.
        self.run_open = False
        self._run_start = -math.inf
        self._run_samples = 0
        self._run_broken = False  # UHD reported an underflow inside it
        self._ended: deque[tuple[float, float]] = deque(maxlen=RUNS_REMEMBERED)
        # What the last step() looked at, and how long to wait after a WAIT.
        self._at = 0.0
        self._lead = 0.0
        self._margin = 0.0
        self.wait_s = 0.0
        self.runs = 0
        self.bursts_appended = 0
        self.runs_cut = 0
        self.runs_broken = 0
        self.underflows_at_run_end = 0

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
            self._run_start = -math.inf  # an open run is over: close it, append nothing
            self._ended.clear()
            self.restarts += 1
        age = host - fit.read.middle
        margin = DRIFT_BOUND * age if age > STALE_S else 0.0
        return host + fit.offset, margin

    @property
    def run_end(self) -> float:
        """The device time right after the last sample handed over in the last run."""

        return self._run_start + self._run_samples / self.rate

    def step(self, host: float, waiting: bool) -> int:
        """What to hand over now; ``waiting``: is there a burst?

        ``APPEND``: the burst goes right behind the open run, which still lasts at
        least the lead.  ``CLOSE``: the open run ends, because from now on no burst
        could be appended in time (or nothing may be timed any more: a hold, a new
        device clock; or the radio ran dry inside it: :meth:`underflow`).  ``OPEN``:
        no run is open, the burst starts one.  ``WAIT``: nothing yet; look again
        after ``wait_s``, or sooner when something changed (too far ahead, held, or
        an open run that a burst could still join).
        """

        if self.held and not self.run_open:
            self.wait_s = HOLD_POLL_S
            return WAIT
        now, margin = self._now(host)
        lead = self.auto.active_s + margin
        self._at, self._lead, self._margin = now, lead, margin
        ready = now + lead
        if self.run_open:
            end = self.run_end
            if self.held or self._run_broken or ready > end or (ready == end and not waiting):
                return CLOSE
            step, ahead = (APPEND, end - ready - self.max_ahead_s) if waiting else (
                WAIT, end - ready)
        else:
            step = OPEN
            ahead = self.scheduler.earliest(now, lead) - ready - self.max_ahead_s
        if ahead > 0.0:
            self.wait_s = ahead
            return WAIT
        return step

    def place(self, step: int, samples: int) -> float:
        """Carry out an OPEN or APPEND: the device time of its first sample."""

        if self._margin:
            self.stale_stamps += 1
        if step == APPEND:
            start = self.run_end
            self._run_samples += samples
            self.scheduler.next_free = self.run_end
            self.bursts_appended += 1
            return start
        start = self.scheduler.place(self._at, self._lead, samples / self.rate)
        self._run_start, self._run_samples = start, samples
        self.run_open, self._run_broken = self.keyed_runs, False
        self.runs += 1
        return start

    def close_run(self) -> None:
        """Carry out a CLOSE (``runs_cut``: the radio has already run out of samples)."""

        end = self.run_end
        self.run_open = False
        self.runs_cut += self._at >= end
        self.runs_broken += self._run_broken
        self._ended.append((self._run_start, end))
        self.scheduler.next_free = end + 1.0 / self.rate

    def underflow(self, device_s: float) -> bool:
        """UHD reports an underflow at this device time: was it harmless?

        At a run's end it is: all samples were sent, only the closing one came late.
        That is counted here and not as an underflow.  Inside the open run samples
        were lost and the transmitter switched off (the FPGA then throws the next
        packet away and goes on at the time of a later one, without guard zeros):
        the run is closed now, and the next burst opens one.
        """

        last = [(self._run_start, self.run_end)] if self.run_open else []
        for start, end in (*last, *reversed(self._ended)):
            if device_s >= start > -math.inf:
                harmless = device_s >= end - RUN_END_SLACK_S
                self.underflows_at_run_end += harmless
                if last and start == self._run_start:
                    self._run_broken = not harmless or self._run_broken
                return harmless
        return False

    def runs_snapshot(self) -> dict[str, object]:
        return {
            "keyed_runs": self.keyed_runs,
            "runs": self.runs,
            "bursts_appended": self.bursts_appended,
            "runs_cut": self.runs_cut,
            "runs_broken": self.runs_broken,
            "underflows_at_run_end": self.underflows_at_run_end,
        }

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

    ``fill(output)`` (GNU Radio thread) asks :meth:`TxTiming.step` what comes next,
    waiting while it says so (Condition.wait: no lock, no GIL; ``shutdown`` wakes it
    at once).  It copies the next samples into ``output`` -- ``guard`` zeros first
    when the burst opens a run, ``tail_pad(samples)`` zeros last -- and only then,
    for the first piece of a burst, asks again and takes the time, with as little as
    possible between that and the return: a stall during the copy changes what is
    done, it never makes a burst late.  Each stamped burst leaves (ticket, device
    time of its own first sample, enqueued, stamped) in a bounded list for
    ``take_stamped``.  After ``shutdown`` nothing more is handed out: waiting bursts
    are dropped, a burst being copied is not returned, an open run is left to
    gr-uhd's ``stop()``, which sends the EOB.

    ``first_samples``: the first burst is padded to at least this many samples.
    """

    def __init__(self, capacity: int, timing: TxTiming, *, max_scheduled_s: float | None = None,
                 stamped_capacity: int = 1024, clock=time.monotonic,
                 idle_wait_s: float = 0.05, guard: int = 0, tail_pad=None,
                 first_samples: int = 0) -> None:
        self.capacity = int(capacity)
        self.timing = timing
        self.max_scheduled_s = max_scheduled_s
        self._clock = clock
        self._idle_wait_s = idle_wait_s
        self._guard = int(guard)
        self._tail_pad = tail_pad
        self._first_samples = int(first_samples)
        self._pending: deque[_Burst] = deque()
        self._pending_samples = 0
        # Of the first pending burst: samples handed over, zeros before it, and its
        # length with the zeros.
        self._offset = 0
        self._lead_in = 0
        self._total = 0
        self._stopping = False
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._stamped: deque[tuple[object, float, float, float]] = deque()
        self._stamped_capacity = int(stamped_capacity)
        self.stamped_overflow = 0
        self.bursts_enqueued = 0
        self.bursts_emitted = 0
        self.bursts_dropped_at_stop = 0
        self.bursts_tail_padded = 0
        self.samples_enqueued = 0
        self.samples_emitted = 0
        self.rejected_scheduled = 0

    # -- sending thread ---------------------------------------------------------------

    def enqueue(self, samples, ticket: object = None) -> bool:
        with self._lock:
            if self._stopping:
                return False
            if len(self._pending) >= self.capacity:
                return False
            if self.max_scheduled_s is not None:
                scheduled = self.timing.scheduled_s(self._clock()) + self._air_s(
                    len(self._pending) - (self._offset > 0), self._pending_samples)
                if scheduled > 0.0 and scheduled + self._air_s(1, samples.size) > (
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

    def _air_s(self, bursts: int, samples: int) -> float:
        """Air time of bursts not yet stamped (with keyed runs taken as appended: no guard)."""

        guard = 0 if self.timing.keyed_runs else self._guard
        return (samples + bursts * guard) / self.timing.rate

    def take_stamped(self) -> list[tuple[object, float, float, float]]:
        """(ticket, on air device s, enqueued host s, stamped host s) of each burst since."""

        with self._lock:
            taken = list(self._stamped)
            self._stamped.clear()
        return taken

    def wake(self) -> None:
        """Look again (a hold began, or a new clock read released it)."""

        with self._lock:
            self._ready.notify_all()

    def underflow(self, device_s: float) -> bool:
        """:meth:`TxTiming.underflow`, from any thread; a broken run is closed at once."""

        with self._lock:
            harmless = self.timing.underflow(device_s)
            self._ready.notify_all()
            return harmless

    def shutdown(self) -> None:
        """Hand nothing more out; wake a waiting ``fill`` at once."""

        with self._lock:
            self._stopping = True
            self.bursts_dropped_at_stop += len(self._pending)
            self._pending.clear()
            self._pending_samples = 0
            self._ready.notify_all()

    @property
    def stopping(self) -> bool:
        return self._stopping

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "capacity": self.capacity,
                "depth": len(self._pending),
                "bursts_enqueued": self.bursts_enqueued,
                "bursts_emitted": self.bursts_emitted,
                "samples_enqueued": self.samples_enqueued,
                "samples_emitted": self.samples_emitted,
                "bursts_rejected_scheduled": self.rejected_scheduled,
                "bursts_dropped_at_stop": self.bursts_dropped_at_stop,
                "stamped_overflow": self.stamped_overflow,
            }

    # -- GNU Radio thread -------------------------------------------------------------

    def _next_step(self) -> int:
        """The next step that hands something over; WAIT when stopping.  Lock held."""

        timing = self.timing
        while not self._stopping:
            waiting = bool(self._pending)
            if waiting or timing.run_open:
                step = timing.step(self._clock(), waiting)
                if step != WAIT:
                    return step
                self._ready.wait(timing.wait_s)
            else:
                self._ready.wait(self._idle_wait_s)
        return WAIT

    def _lay_out(self, step: int, size: int) -> None:
        """The zeros around the first pending burst when it goes out by this step."""

        self._lead_in = self._guard if step == OPEN else 0
        total = self._lead_in + size
        if self._tail_pad is not None:
            total += self._tail_pad(total)
        self._total = total if self.samples_emitted else max(total, self._first_samples)

    def fill(self, output: np.ndarray) -> tuple[int, float | None, bool, bool]:
        """Copy into ``output``: (items, tx_time or None, start of run, end of run).

        The tx_time is given with the first piece of a burst that opens a run.  The
        closing sample is a start and an end of run without one: it goes out as it
        comes, behind the run or, after the radio ran dry, as the packet the FPGA
        throws away then.  The end of run is the last item.  (0, None, False, False)
        only when stopping.
        """

        timing = self.timing
        while True:
            with self._lock:
                step = WAIT
                if not self._offset:
                    step = self._next_step()
                    if step == CLOSE:
                        timing.close_run()
                        output[0] = 0.0
                        self.samples_emitted += 1
                        return 1, None, True, True
                if self._stopping:
                    return 0, None, False, False
                burst, offset = self._pending[0], self._offset
                size = int(burst.samples.size)
                if not offset:
                    self._lay_out(step, size)
                lead_in, total = self._lead_in, self._total
            count = min(len(output), total - offset)
            first = min(max(lead_in - offset, 0), count)
            last = min(max(lead_in + size - offset, 0), count)
            output[:first] = 0.0
            output[first:last] = burst.samples[offset + first - lead_in : offset + last - lead_in]
            output[last:count] = 0.0
            with self._lock:
                if self._stopping:
                    return 0, None, False, False
                start = None
                if not offset:
                    stamped = self._clock()
                    if timing.step(stamped, True) != step:
                        continue  # held up in the copy: the burst may not go out like this
                    start = timing.place(step, total)
                    self._pending_samples -= size
                    self.bursts_tail_padded += total > lead_in + size
                    if len(self._stamped) < self._stamped_capacity:
                        self._stamped.append((burst.ticket, start + lead_in / timing.rate,
                                              burst.enqueued, stamped))
                    else:
                        self.stamped_overflow += 1
                self._offset = offset + count
                self.samples_emitted += count
                done = self._offset == total
                if done:
                    self._pending.popleft()
                    self._offset = 0
                    self.bursts_emitted += 1
                opens = step == OPEN
                return count, start if opens else None, opens, done and not timing.run_open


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
