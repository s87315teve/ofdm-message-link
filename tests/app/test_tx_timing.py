"""The B210 sink times each burst when work() hands it over (tx_timing, v3).

The device clock is read about once a second; a burst's tx_time is the estimate of
"now" plus the lead, taken right after its samples were copied out, so a host stall
before that makes the burst later, never late.
"""

from __future__ import annotations

import math
import threading
import time

import numpy as np
import pytest
import tx_stand_in
from tx_stand_in import Radio, wait_for

from ofdm_message_link import transport
from ofdm_message_link.tx_timing import (
    AUTO_LEAD_RELAX_S,
    DRIFT_BOUND,
    OPEN,
    AutoLead,
    ClockRead,
    DeviceClock,
    HandoffQueue,
    TxTiming,
)

RATE = 5_000_000.0
GAP = 20e-6
GUARD = 1250  # the default 250 us settle guard at 5 MS/s


NOTHING = (0, None, False, False)


def _burst(n=1000):
    return np.ones(n, dtype=np.complex64)


def _stamp(timing, host, samples):
    """The tx_time of a burst handed over at ``host``, its own run."""

    assert timing.step(host, True) == OPEN
    return timing.place(OPEN, samples)


# -- the clock --------------------------------------------------------------------------


def test_a_slow_read_is_left_out_until_the_estimate_has_drifted_past_it():
    clock = DeviceClock()
    assert clock.observe(ClockRead(100.0, 10.0, 100.0002)) == "first"
    # 0.5 s later a read held up for 4 ms: the estimate (0.1 ms + 0.26 ms drift) is better.
    assert clock.observe(ClockRead(100.5, 10.5021, 100.504)) == "slow"
    assert clock.read == ClockRead(100.0, 10.0, 100.0002)
    # 5 s on, the estimate may be 2.6 ms off: the same slow read is better now.
    assert clock.observe(ClockRead(105.0, 15.0021, 105.004)) == "adopted"
    assert clock.now(106.0) == pytest.approx(16.0001, abs=1e-9)
    assert (clock.slow_rejected, clock.jumps, clock.generation) == (1, 0, 0)


def test_a_device_time_set_again_is_taken_at_once_as_a_new_clock():
    clock = DeviceClock()
    clock.observe(ClockRead(100.0, 50.0, 100.0002))
    # Set back to 0.3 s; even a slow read of it is taken.
    assert clock.observe(ClockRead(100.5, 0.3, 100.505)) == "jump"
    assert clock.generation == 1
    assert clock.now(100.6) == pytest.approx(0.3975, abs=1e-6)


def test_starts_never_go_back_nor_overlap_when_the_estimate_steps_back():
    timing = TxTiming(RATE, AutoLead(0.005), gap_s=GAP)
    timing.observe_read(ClockRead(100.0, 10.0, 100.0002))
    first = _stamp(timing, 100.001, 50_000)  # 10 ms of air
    # A new read puts "now" 0.5 ms earlier (within the drift bound: the same clock).
    timing.observe_read(ClockRead(100.0019, 10.0013, 100.0021))
    second = _stamp(timing, 100.002, 1000)
    assert first == pytest.approx(10.0009 + 0.005, abs=1e-9)  # read at its middle
    assert second == pytest.approx(first + 0.01 + GAP, abs=1e-9)


def test_a_stamp_from_an_old_read_adds_the_drift_bound_and_is_counted():
    timing = TxTiming(RATE, AutoLead(0.005), gap_s=GAP)
    timing.observe_read(ClockRead(100.0, 10.0, 100.0))
    assert _stamp(timing, 101.5, 100) == pytest.approx(11.505, abs=1e-9)
    assert timing.stale_stamps == 0
    late = _stamp(timing, 104.0, 100)
    assert late == pytest.approx(14.005 + DRIFT_BOUND * 4.0, abs=1e-9)
    assert timing.stale_stamps == 1


# -- the sink: send, then work() stamps --------------------------------------------------


@pytest.fixture
def running():
    """A started stand-in sink and its radio thread; stopped after the test."""

    made = []

    def make(radio_paused_s=0.0, **limits):
        sink = tx_stand_in.sink(RATE, **limits)
        device = tx_stand_in.start(sink)
        radio = Radio(sink._queue, device)
        radio.pause_s = radio_paused_s
        radio.start()
        made.append((sink, radio))
        return sink, device, radio

    yield make
    for sink, radio in made:
        sink.stop()
        radio.stop()


def test_a_50_ms_stall_before_work_sends_the_burst_later_with_its_full_lead(running):
    sink, device, radio = running(radio_paused_s=0.05, tx_lead_seconds=0.004)
    sent_at = device.now()
    assert sink.send(_burst(), ticket="a")
    assert wait_for(lambda: radio.starts())
    (handed,) = [h for h in radio.handed if h.start is not None]
    # The stall moved the burst back by 50 ms; the lead from the stamp is whole.
    assert handed.start >= sent_at + 0.045 + 0.004
    # Off by at most half the clock read's round trip (the stand-in's USB read
    # sleeps, and a loaded host stretches that) plus the time to the return.
    slack = sink._timing.clock.read.half + 0.0015
    assert handed.start - handed.device_at == pytest.approx(0.004, abs=slack)
    (on_air,) = sink.take_on_air()
    assert on_air == ("a", pytest.approx(handed.start + GUARD / RATE, abs=1e-12))
    waits = sink.snapshot()["tx_handoff_wait"]
    assert waits["count"] == 1 and 45.0 <= waits["max_ms"] < 200.0  # the pause began just before


def test_without_keyed_runs_back_to_back_bursts_follow_each_other_by_the_gap(running):
    sink, device, radio = running(radio_paused_s=0.03, tx_lead_seconds=0.004, keyed_runs=False)
    sizes = [1000, 30_000, 5000, 80_000, 2000]
    for k, size in enumerate(sizes):
        assert sink.send(_burst(size), ticket=k)
    assert wait_for(lambda: len(radio.starts()) == len(sizes))
    starts = radio.starts()
    assert [size for _, size in starts] == [size + GUARD for size in sizes]
    for (start, size), (later, _) in zip(starts, starts[1:], strict=False):
        assert later == pytest.approx(start + size / RATE + GAP, abs=1e-9)
    # Each call handed a whole burst (the radio has room for the longest), as a run.
    assert all(h.start is not None and h.sob and h.eob for h in radio.handed)
    # The guard's zeros lead every burst.
    assert not np.any(radio.handed[0].samples[:GUARD]) and radio.handed[0].samples[GUARD] != 0


def test_the_clock_is_read_about_once_a_second_not_per_burst(running):
    sink, device, radio = running(tx_lead_seconds=0.004, keyed_runs=False)
    reads = device.reads
    for k in range(12):  # within the 16-burst queue
        assert sink.send(_burst(), ticket=k)
    assert wait_for(lambda: len(radio.starts()) == 12)
    assert device.reads == reads
    # A send a second later reads again; the pair handed on is that real read.
    _age_the_read(sink)
    assert sink.send(_burst(), ticket=20)
    assert device.reads == reads + 1
    before, dev, after = sink.clock_pair
    assert 0.0 < after - before < 0.005
    assert dev == pytest.approx(device.offset + (before + after) / 2, abs=0.001)


def test_a_failed_clock_read_raises_and_queues_nothing_then_a_send_reads_again(running):
    sink, device, radio = running(radio_paused_s=10.0)  # nothing handed over meanwhile
    _age_the_read(sink)
    device.fail = RuntimeError("USB disconnected")
    depth = sink._queue.snapshot()["depth"]
    with pytest.raises(RuntimeError, match="USB disconnected"):
        sink.send(_burst(), ticket=1)
    assert sink._queue.snapshot()["depth"] == depth == 0
    assert sink.snapshot()["tx_clock"]["read_failures"] == 1
    device.fail = None
    assert sink.send(_burst(), ticket=1)
    assert sink._queue.snapshot()["depth"] == 1


def _age_the_read(sink, seconds=1.5):
    fit = sink._timing.clock._fit
    read = fit.read
    sink._timing.clock._fit = type(fit)(
        ClockRead(read.host_before - seconds, read.device - seconds, read.host_after - seconds),
        fit.offset, fit.generation)


def test_a_device_time_set_again_restarts_the_schedule_instead_of_waiting_for_the_old_one(
        running):
    sink, device, radio = running(tx_lead_seconds=0.004)
    device.set_time(500.0)
    assert sink.send(_burst(200_000), ticket=0)  # 40 ms: next_free far on the old clock
    assert wait_for(lambda: len(radio.starts()) == 1)
    device.set_time(0.25)  # e.g. the radio re-clocked
    _age_the_read(sink)  # the next send reads the clock
    assert sink.send(_burst(), ticket=1)
    assert wait_for(lambda: len(radio.starts()) == 2)
    start, _ = radio.starts()[1]
    assert start == pytest.approx(device.now() + 0.004, abs=0.005)
    clock = sink.snapshot()["tx_clock"]
    assert clock["jumps"] == 1 and clock["schedule_restarts"] == 1


def test_a_receiver_starting_on_the_radio_holds_stamping_until_a_new_read(running, monkeypatch):
    pytest.importorskip("gnuradio.gr")
    from test_rx_ingest_batching import _settings

    import ofdm_link.radio.uhd as uhd

    sink, device, radio = running(tx_lead_seconds=0.004)
    device.set_time(40.0)
    created = threading.Event()
    stamped_during = []

    def create(settings, *, recv_frames=None):
        # Opening the receiver sets the device time again, and takes a while;
        # a burst sent meanwhile must not be timed on the old clock.
        device.set_time(0.5)
        assert sink.send(_burst(), ticket="during")
        time.sleep(0.05)
        stamped_during.extend(radio.starts())
        created.set()
        raise RuntimeError("stand-in: no receiver block")  # the hold must end anyway

    monkeypatch.setattr(uhd, "create_b210_source", create)
    source = transport.UhdSampleSource(_settings())
    with pytest.raises(RuntimeError, match="no receiver"):
        source.start()
    assert created.is_set() and stamped_during == []
    assert wait_for(lambda: len(radio.starts()) == 1)
    (start, _), = radio.starts()
    assert start == pytest.approx(device.now() + 0.004, abs=0.01)
    assert start < 1.0


# -- stop: nothing not yet handed over goes out ----------------------------------------


def _queue_with_clock():
    timing = TxTiming(RATE, AutoLead(0.004), gap_s=GAP)
    timing.observe_read(ClockRead(time.monotonic(), 10.0, time.monotonic()))
    return HandoffQueue(16, timing)


def test_a_stop_wakes_a_waiting_work_at_once_and_hands_nothing_more():
    queue = _queue_with_clock()
    results = []
    output = np.zeros(10_000, dtype=np.complex64)
    worker = threading.Thread(target=lambda: results.append(queue.fill(output)))
    worker.start()
    time.sleep(0.01)  # work() waits for a burst
    started = time.monotonic()
    queue.shutdown()
    worker.join(1.0)
    assert time.monotonic() - started < 0.02
    assert results == [NOTHING]
    assert not queue.enqueue(_burst())
    assert queue.fill(output) == NOTHING


def test_a_stop_drops_every_queued_burst():
    queue = _queue_with_clock()
    for _ in range(5):
        assert queue.enqueue(_burst())
    output = np.zeros(10_000, dtype=np.complex64)
    assert queue.fill(output)[0] == 1000
    queue.shutdown()
    assert queue.fill(output) == NOTHING
    assert len(queue.take_stamped()) == 1
    assert queue.snapshot()["bursts_dropped_at_stop"] == 4


class _StopWhileCopying(np.ndarray):
    """An output buffer whose copy is interrupted by a stop."""

    queue = None

    def __setitem__(self, key, value):
        type(self).queue.shutdown()
        super().__setitem__(key, value)


def test_a_burst_being_copied_when_the_stop_comes_is_not_handed_over():
    queue = _queue_with_clock()
    assert queue.enqueue(_burst())
    assert queue.enqueue(_burst())
    _StopWhileCopying.queue = queue
    output = np.zeros(10_000, dtype=np.complex64).view(_StopWhileCopying)
    assert queue.fill(output) == NOTHING
    assert queue.take_stamped() == []
    assert queue.snapshot()["bursts_emitted"] == 0


def test_a_stop_wakes_a_work_held_back_by_the_ahead_limit():
    queue = _queue_with_clock()
    queue.timing.scheduler.next_free = queue.timing.clock.now(time.monotonic()) + 1.0
    assert queue.enqueue(_burst())
    results = []
    worker = threading.Thread(
        target=lambda: results.append(queue.fill(np.zeros(5000, dtype=np.complex64))))
    worker.start()
    time.sleep(0.02)
    assert not results  # waits: the burst would start 1 s ahead
    started = time.monotonic()
    queue.shutdown()
    worker.join(1.0)
    assert results == [NOTHING] and time.monotonic() - started < 0.02


def test_work_hands_a_burst_over_only_up_to_the_ahead_limit(running):
    sink, device, radio = running(tx_lead_seconds=0.004, keyed_runs=False)
    for k in range(6):
        assert sink.send(_burst(100_000), ticket=k)  # 20 ms each, 120 ms in all
    time.sleep(0.03)
    for h in radio.handed:
        # Handed over at most lead + 10 ms (+ scheduling slack) before it starts.
        assert h.start - h.device_at <= 0.004 + 0.01 + 0.003
    assert wait_for(lambda: len(radio.starts()) == 6, timeout=2.0)


# -- caps --------------------------------------------------------------------------------


def test_the_scheduled_air_cap_counts_what_work_already_handed_over(running):
    sink, device, radio = running(tx_lead_seconds=0.004, max_scheduled_seconds=0.02)
    assert sink.send(_burst(50_000), ticket=0)  # 10 ms, alone: always taken
    assert wait_for(lambda: len(radio.starts()) == 1)
    # 4 ms lead + 10 ms stamped and not yet over; 10 ms more passes 20 ms.
    assert not sink.send(_burst(50_000), ticket=1)
    snapshot = sink.snapshot()
    assert snapshot["bursts_rejected_queue_full"] == 1
    assert snapshot["tx_source"]["bursts_rejected_scheduled"] == 1
    assert sink.send(_burst(5_000), ticket=2)  # 1 ms fits
    time.sleep(0.03)  # the first is over
    assert sink.send(_burst(50_000), ticket=1)


def test_a_burst_longer_than_the_cap_goes_when_nothing_is_scheduled(running):
    sink, device, radio = running(tx_lead_seconds=0.004, max_scheduled_seconds=0.005)
    assert sink.send(_burst(100_000), ticket=0)


# -- the auto lead ----------------------------------------------------------------------


def test_the_auto_lead_grows_on_late_bursts_up_to_its_ceiling_and_relaxes_to_the_setting():
    lead = AutoLead(0.004, enabled=True, ceiling_s=0.02)
    lead.observe(0, 0.0)
    lead.observe(1, 0.1)
    assert lead.active_s == pytest.approx(0.005)
    lead.observe(3, 0.2)
    assert lead.active_s == pytest.approx(0.006)
    for late, at in ((4, 0.3), (5, 0.4), (6, 0.5), (7, 0.6)):
        lead.observe(late, at)
    assert lead.active_s == pytest.approx(0.02)  # the ceiling
    lead.observe(7, 0.6 + AUTO_LEAD_RELAX_S - 0.01)
    assert lead.active_s == pytest.approx(0.02)
    lead.observe(7, 0.6 + AUTO_LEAD_RELAX_S)
    assert lead.active_s == pytest.approx(0.004 + 0.016 * 0.8)
    at = 0.6 + AUTO_LEAD_RELAX_S
    for _ in range(60):
        at += AUTO_LEAD_RELAX_S
        lead.observe(7, at)
    assert lead.active_s == 0.004 and lead.raises == 5 and lead.relaxes > 10
    # The setting changes the floor; a higher one is in use at once.
    lead.set_setting(0.008)
    assert (lead.setting_s, lead.active_s) == (0.008, 0.008)


def test_without_the_auto_lead_the_lead_is_the_setting_whatever_uhd_says():
    lead = AutoLead(0.004)
    for late in range(10):
        lead.observe(late, late * 0.1)
    assert lead.active_s == 0.004


def test_the_sink_reads_late_bursts_from_uhd_and_shows_both_leads(running):
    sink, device, radio = running(tx_lead_seconds=0.004, tx_auto_lead=True,
                                  tx_auto_lead_max_seconds=0.03)
    sink.take_on_air()
    sink._fault_collector.record("time_error")
    sink._faults_checked_at = -math.inf
    sink.take_on_air()
    snapshot = sink.snapshot()
    assert snapshot["tx_lead_s"] == pytest.approx(0.005)
    assert snapshot["tx_lead_setting_s"] == 0.004
    assert snapshot["tx_auto_lead"]["raises"] == 1
    assert sink.set_tx_lead(0.003) == 0.003
    assert sink.snapshot()["tx_lead_s"] == pytest.approx(0.005)  # steps down later


def test_a_stopped_sink_hands_nothing_more_over_and_reports_only_what_it_did(running):
    sink, device, radio = running(radio_paused_s=0.1, tx_lead_seconds=0.004)
    # One burst handed over by hand (as work() would), five more waiting.
    assert sink.send(_burst(), ticket="handed")
    assert sink._queue.fill(np.zeros(10_000, dtype=np.complex64))[1] is not None
    for k in range(5):
        assert sink.send(_burst(), ticket=k)
    started = time.monotonic()
    sink.stop()
    assert time.monotonic() - started < 0.01
    time.sleep(0.15)  # the radio thread is back from its pause
    assert radio.starts() == []
    assert [ticket for ticket, _ in sink.take_on_air()] == ["handed"]
    assert sink.snapshot()["tx_source"]["bursts_dropped_at_stop"] == 5
    with pytest.raises(transport.TransportError):
        sink.send(_burst(), ticket="after")


def test_a_stamp_reads_the_clock_once_so_a_jump_cannot_mix_two_clocks():
    from ofdm_message_link.tx_timing import _Fit

    old = _Fit(ClockRead(100.0, 500.0, 100.0), 400.0, 0)
    new = _Fit(ClockRead(100.0, 0.3, 100.0), -99.7, 1)  # the device time was set again

    class Switching(DeviceClock):
        """Gives the old estimate to the first look, the new one after (a read in between)."""

        looks = 0

        def _look(self):
            self.looks += 1
            return old if self.looks == 1 else new

        def state(self):
            return self._look()

        @property
        def generation(self):
            return self._look().generation

        def age(self, host):
            return host - self._look().read.middle

        def now(self, host):
            return host + self._look().offset

    clock = Switching()
    timing = TxTiming(RATE, AutoLead(0.004), gap_s=GAP, clock=clock)
    timing.scheduler.next_free = 500.001  # a burst just stamped on the old clock
    # On one clock: the old one, so the start follows the old schedule ...
    assert _stamp(timing, 100.0, 100) == pytest.approx(500.004, abs=1e-9)
    # ... and the next stamp starts over on the new clock, never 500 s ahead of it.
    assert _stamp(timing, 100.0, 100) == pytest.approx(0.304, abs=1e-9)


def test_the_lead_in_use_never_drops_below_a_setting_raised_meanwhile():
    class Paused(AutoLead):
        """Holds the TX thread just after it read the setting for its step down."""

        def __init__(self, *args, **kwargs):
            self.tx_thread = None
            self.reads = 0
            self.inside, self.go = threading.Event(), threading.Event()
            super().__init__(*args, **kwargs)

        @property
        def setting_s(self):
            value = self._setting
            if threading.current_thread() is self.tx_thread:
                self.reads += 1
                if self.reads == 3:  # the one the new lead is computed from
                    self.inside.set()
                    self.go.wait(1.0)
            return value

        @setting_s.setter
        def setting_s(self, value):
            self._setting = value

    lead = Paused(0.004, enabled=True, ceiling_s=0.04)
    lead.active_s, lead._seen, lead._clean_since = 0.02, 0, 0.0
    tx = threading.Thread(target=lead.observe, args=(0, AUTO_LEAD_RELAX_S))
    lead.tx_thread = tx
    tx.start()
    assert lead.inside.wait(1.0)
    control = threading.Thread(target=lead.set_setting, args=(0.03,))
    control.start()
    control.join(0.05)  # waits for the TX thread's step (or not, without a lock)
    lead.go.set()
    tx.join(1.0)
    control.join(1.0)
    assert lead.setting_s == 0.03
    assert lead.active_s >= lead.setting_s
