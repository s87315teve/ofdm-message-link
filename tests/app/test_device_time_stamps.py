"""Device-time stamps handed to plug-ins (v2.4.0): when a feedback report went on
the air, when the burst carrying a peer's report started, and host/device clock pairs."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
import tx_stand_in
from test_la_controller import FakeReporter, _controller
from test_rx_chunk_merge import _Bridge as _RxBridge
from test_rx_chunk_merge import _QueueSource
from test_rx_ingest_batching import fake_usrp  # noqa: F401 (fixture)
from test_tx_policy import _Sink, _start, _wait_for

from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_message_link import transport
from ofdm_message_link.aggregation import AggregationLimits
from ofdm_message_link.control import link_header
from ofdm_message_link.la.api import ReporterContext, RxHealth
from ofdm_message_link.la.reporter import DefaultReporter
from ofdm_message_link.link import (
    MessageReceiver,
    MessageTransmitter,
    build_phy_profile,
    load_link_config,
    node_seed_range,
)
from ofdm_message_link.rx_app import ReceiveWorker
from ofdm_message_link.tx_app import ControlPlan

RATE = 5_000_000.0


def test_uhd_sink_gives_the_device_time_its_first_given_sample_goes_on_air():
    sink = tx_stand_in.sink(RATE)
    device = tx_stand_in.start(sink)
    radio = tx_stand_in.Radio(sink._queue, device)
    radio.start()
    try:
        assert sink.take_on_air() == []
        assert sink.send(np.ones(1000, dtype=np.complex64), "x")
        assert tx_stand_in.wait_for(lambda: radio.starts())
        ((start, _),) = radio.starts()
        # Timed 50 ms past the device clock, then the 250 us settle guard of zeros.
        assert sink.take_on_air() == [("x", pytest.approx(start + 250e-6, abs=1e-12))]
        assert sink.take_on_air() == []
    finally:
        sink.stop()
        radio.stop()


def test_uhd_sink_brackets_its_device_clock_read_with_host_monotonic():
    sink = tx_stand_in.sink(RATE)
    assert sink.clock_pair is None
    before = time.monotonic()
    device = tx_stand_in.start(sink)
    host_before, device_s, host_after = sink.clock_pair
    assert before <= host_before < host_after <= time.monotonic()
    assert device_s == pytest.approx(device.offset + (host_before + host_after) / 2, abs=1e-3)
    sink.stop()


# -- transmit worker: the policy hears when each burst goes on the air ----------------


class _TimedSink:
    """A sink with on-air reports, like UhdSampleSink: each accepted send gets a time.

    The reports come only once ``release`` lets them (the radio took the bursts
    later), so several bursts can be on their way at once.
    """

    def __init__(self, held: bool = False):
        self.times: list[float] = []
        self.tickets: list[object] = []
        self.clock_pair = (25.0, 19.95, 25.001)
        self._ready: list[tuple[object, float]] = []
        self._held = held
        self._lock = threading.Lock()

    def start(self):
        pass

    def stop(self):
        pass

    def send(self, samples, ticket=None):
        with self._lock:
            t = 20.0 + len(self.times)
            self.times.append(t)
            self.tickets.append(ticket)
            self._ready.append((ticket, t))
        return True

    def release(self):
        self._held = False

    def take_on_air(self):
        with self._lock:
            if self._held:
                return []
            taken, self._ready = self._ready, []
        return taken


class _AirPolicy:
    """A BurstPolicy with the optional ``on_air`` hook."""

    def __init__(self):
        self.order: list[str] = []
        self.air: list[tuple] = []

    def entry_for_next_burst(self, now):
        return mcs_entry(8)

    def control_plan(self, now, *, idle):
        return ControlPlan((link_header(1),))

    def control_entry(self):
        return mcs_entry(8)

    def idle_wait_s(self, now):
        return None

    def on_sent(self, burst, now):
        self.order.append("sent")

    def on_air(self, burst, device_time_s, clock_pair):
        self.order.append("air")
        self.air.append((burst, device_time_s, clock_pair))


def _run_worker(sink, policy, messages=1):
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    worker, bridge = _start(profile, policy=policy)
    for n in range(messages):
        assert worker.submit("t", b"hello %d" % n)
    worker.start()
    worker.attach(sink)
    try:
        assert _wait_for(lambda: len(bridge.sent.values) >= messages)
        if hasattr(sink, "take_on_air"):
            assert _wait_for(lambda: len(policy.air) >= messages)
    finally:
        worker.stop()
    return profile


def test_the_policy_hears_the_preamble_device_time_of_each_accepted_burst():
    sink, policy = _TimedSink(), _AirPolicy()

    profile = _run_worker(sink, policy)

    burst, device_time_s, clock_pair = policy.air[0]
    # The burst's own leading guard (guard_pre_samples of zeros) precedes the preamble.
    assert (profile.guard_pre_samples, profile.sample_rate) == (16, 10_000_000)
    assert device_time_s == pytest.approx(20.0 + 1.6e-6, abs=1e-12)
    assert clock_pair == (25.0, 19.95, 25.001)
    assert burst.datagrams  # the data burst itself
    assert policy.order[:2] == ["sent", "air"]


def test_a_sink_without_a_device_clock_never_calls_on_air():
    policy = _AirPolicy()

    _run_worker(_Sink(), policy)

    assert policy.order and "air" not in policy.order


# -- link controller: which report went out when; clock pairs -------------------------


class _TimedReporter(FakeReporter):
    """FakeReporter plus the optional device-time hooks."""

    def __init__(self):
        super().__init__()
        self.transmitted: list[tuple[int, float]] = []
        self.pairs: list[tuple[float, float, float]] = []

    def on_transmitted(self, report_seq, device_time_s):
        self.transmitted.append((report_seq, device_time_s))

    def on_clock_pair(self, host_before_s, device_s, host_after_s):
        self.pairs.append((host_before_s, device_s, host_after_s))


def _air_burst(controls: int, datagrams: tuple = ()):
    return SimpleNamespace(control_sequences=tuple(range(controls)), sequences=(),
                           datagrams=datagrams, mcs_index=8, sample_count=1000)


def test_the_reporter_hears_when_the_burst_carrying_its_report_went_on_the_air():
    reporter = _TimedReporter()
    ctl, *_ = _controller(reporter=reporter)
    reporter.is_due = True
    plan = ctl.control_plan(0.0, idle=True)
    assert plan.payloads
    first = _air_burst(1)
    ctl.on_sent(first, 0.0)

    reporter.is_due = False
    ctl.control_plan(0.01, idle=False)  # a link header only
    second = _air_burst(1, ("d",))
    ctl.on_sent(second, 0.01)
    reporter.is_due = True
    ctl.control_plan(0.02, idle=True)  # the next report is planned before either is on the air
    # The transport times bursts later: the report goes with the burst that carried it.
    ctl.on_air(first, 30.000123, (1.0, 29.95, 1.0002))
    ctl.on_air(second, 30.01, (1.01, 29.96, 1.0102))

    assert reporter.transmitted == [(1, 30.000123)]  # FakeReporter's first report_seq is 1


def test_a_burst_that_lost_its_planned_report_is_not_attributed_to_it():
    reporter = _TimedReporter()
    ctl, *_ = _controller(reporter=reporter)
    reporter.is_due = True
    ctl.control_plan(0.0, idle=False)
    # e.g. the standalone control burst failed to encode: the data went without CONTROL.
    burst = _air_burst(0, ("d",))
    ctl.on_sent(burst, 0.0)
    ctl.on_air(burst, 30.0, (1.0, 29.95, 1.0002))

    assert reporter.transmitted == []


def test_clock_pairs_reach_the_reporter_at_most_once_a_second():
    reporter = _TimedReporter()
    ctl, *_ = _controller(reporter=reporter)
    for k in range(25):  # one burst every 0.1 s of host time
        host = 100.0 + 0.1 * k
        ctl.on_air(_air_burst(1), 50.0 + 0.1 * k, (host, 50.0 + 0.1 * k - 0.05, host + 0.0002))

    assert [round(p[0], 6) for p in reporter.pairs] == [100.0, 101.0, 102.0]
    assert reporter.pairs[0] == (100.0, 49.95, 100.0002)


def test_a_reporter_without_the_hooks_is_left_alone():
    ctl, _, _, reporter, *_ = _controller()
    reporter.is_due = True
    ctl.control_plan(0.0, idle=True)
    ctl.on_air(_air_burst(1), 30.0, (1.0, 29.95, 1.0002))

    assert ctl.snapshot()["reporter_errors"] == 0


# -- receive side: device time of a stream offset ------------------------------------


def test_device_time_of_a_stream_offset_follows_the_last_rx_time_tag_before_it():
    counter = transport.RxTimeGapCounter(sample_rate=1_000_000.0)
    assert counter.device_time_at(0) is None

    counter.observe(100, 7.0)
    counter.observe(5_000, 7.0049 + 0.002)  # an overflow lost 2000 samples before 5000

    assert counter.device_time_at(99) is None  # before the first tag: unknown
    assert counter.device_time_at(100) == pytest.approx(7.0, abs=1e-12)
    assert counter.device_time_at(4_999) == pytest.approx(7.004899, abs=1e-12)
    assert counter.device_time_at(6_000) == pytest.approx(7.0079, abs=1e-12)


@pytest.mark.gnuradio
def test_the_uhd_source_gives_the_device_time_of_samples_it_handed_on(fake_usrp):
    from test_rx_ingest_batching import T0, _drain, _ramp, _settings

    fake_usrp(_ramp(30_000), {0: T0, 20_000: T0 + 0.021})  # 1000 samples lost at 20000
    source = transport.UhdSampleSource(_settings())
    assert source.device_time_at(0) is None  # not started
    source.start()
    try:
        _drain(source, 30_000)
        assert source.device_time_at(10_000) == pytest.approx(T0 + 0.01, abs=1e-12)
        assert source.device_time_at(25_000) == pytest.approx(T0 + 0.026, abs=1e-12)
    finally:
        source.stop()


# -- receive side: the report handed to on_feedback carries its burst's device time ---


class _ClockedSource(_QueueSource):
    """Queued chunks, and a device clock like UhdSampleSource's: 50 s at offset 0."""

    def device_time_at(self, offset):
        return 50.0 + offset / 10e6 if offset >= 0 else None


def _peer_feedback_samples(profile, lead: int) -> np.ndarray:
    """``lead`` samples of quiet, then node 2's control-only burst with a real report."""

    peer, *_ = _controller(node_id=2, peer_id=1, codec=None,
                           reporter=DefaultReporter(ReporterContext(node_id=2, peer_node_id=1)))
    peer.control_plan(0.0, idle=True)  # the reporter's first look starts its keepalive
    plan = peer.control_plan(0.3, idle=True)
    assert plan.payloads
    burst = MessageTransmitter(profile, seed_range=node_seed_range(2)).encode_datagrams(
        (), entry=mcs_entry(8), control_payloads=plan.payloads)
    rng = np.random.default_rng(1)
    quiet = (rng.standard_normal(lead) + 1j * rng.standard_normal(lead)) * 1e-3
    tail = np.zeros(20_000, dtype=np.complex64)
    return np.concatenate((quiet.astype(np.complex64), burst.samples, tail))


def _receive(profile, sources):
    """Node 1 receives ``sources`` one after another; returns what its LA got."""

    ctl, _, la, *_ = _controller(codec=None)
    receiver = MessageReceiver(profile, control_handler=ctl)
    worker = ReceiveWorker(receiver, _RxBridge())
    worker.start()
    try:
        for source, expected in sources:
            worker.attach(source)
            assert _wait_for(lambda s=source: s.empty(), 10.0)
            assert _wait_for(lambda n=expected: len(la.feedback) >= n, 10.0)
            worker.detach()
    finally:
        worker.stop()
    return la.feedback


def test_the_feedback_report_carries_the_device_time_its_burst_started():
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    lead = 30_000
    samples = _peer_feedback_samples(profile, lead)

    (report,) = _receive(profile, [(_ClockedSource([samples]), 1)])

    # The preamble starts after the burst's 16 leading zeros: offset 30016 (found exactly
    # here; 2 samples of slack for the acquisition's timing).
    assert report.received_device_time_s == pytest.approx(50.0 + 30_016 / 10e6, abs=2e-7)
    assert report.received_t_s is not None


def test_a_reattached_source_counts_offsets_from_its_own_start():
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    first = _ClockedSource([_peer_feedback_samples(profile, 50_000)])
    second = _ClockedSource([_peer_feedback_samples(profile, 30_000)])

    reports = _receive(profile, [(first, 1), (second, 2)])

    assert reports[1].received_device_time_s == pytest.approx(
        50.0 + 30_016 / 10e6, abs=2e-7)


def test_without_a_device_clock_the_report_has_no_device_time():
    profile = build_phy_profile(load_link_config("configs/default.yaml"))

    (report,) = _receive(profile, [(_QueueSource([_peer_feedback_samples(profile, 30_000)]), 1)])

    assert report.received_device_time_s is None


def test_an_idle_nodes_report_and_clock_pair_reach_its_reporter_through_the_worker():
    class Reporter(DefaultReporter):
        def __init__(self, context, **kwargs):
            super().__init__(context, **kwargs)
            self.built: list[int] = []
            self.transmitted: list[tuple[int, float]] = []
            self.pairs: list[tuple[float, float, float]] = []

        def build(self, now_s):
            report = super().build(now_s)
            self.built.append(report.report_seq)
            return report

        def on_transmitted(self, report_seq, device_time_s):
            self.transmitted.append((report_seq, device_time_s))

        def on_clock_pair(self, host_before_s, device_s, host_after_s):
            self.pairs.append((host_before_s, device_s, host_after_s))

    reporter = Reporter(ReporterContext(node_id=1, peer_node_id=2), keepalive_ms=20.0)
    ctl, *_ = _controller(codec=None, reporter=reporter, clock=time.monotonic)
    # The receive side runs on a live node: its first feed starts the keepalive.
    reporter.on_rx_health(time.monotonic(), RxHealth(0, 0, 0, False, False))
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    worker, _bridge = _start(profile, policy=ctl)
    sink = _TimedSink()
    worker.start()
    worker.attach(sink)
    try:
        assert _wait_for(lambda: len(reporter.transmitted) >= 2)
    finally:
        worker.stop()

    seqs = [seq for seq, _ in reporter.transmitted]
    assert seqs == reporter.built[: len(seqs)]
    # Each control-only burst's preamble: the sink's time plus 16 guard samples at 10 MS/s.
    assert reporter.transmitted[0][1] == pytest.approx(sink.times[0] + 1.6e-6, abs=1e-12)
    assert reporter.pairs[0] == (25.0, 19.95, 25.001)  # the first send's pair


def test_a_standalone_reports_time_is_its_control_bursts_not_the_data_burst_after_it():
    class OneReport(_TimedReporter):
        def due(self, now_s):  # one report, then link headers only
            return self.built == 0

    reporter = OneReport()
    ctl, _, la, *_ = _controller(codec=None, reporter=reporter, clock=time.monotonic)
    la.mcs = 15  # data above MCS 9: the first report goes standalone at the control MCS
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    worker, bridge = _start(profile, policy=ctl)
    assert worker.submit("t", b"queued data")
    sink = _TimedSink()
    worker.start()
    worker.attach(sink)
    try:
        assert _wait_for(lambda: len(bridge.sent.values) >= 2)
    finally:
        worker.stop()

    control, data = bridge.sent.values[:2]
    assert control.control_only and control.standalone and data.mcs_index == 15
    # The report went in the first send (the standalone control burst), 16 guard samples in.
    assert reporter.transmitted == [(1, pytest.approx(sink.times[0] + 1.6e-6, abs=1e-12))]


def test_each_report_pairs_with_its_own_burst_while_several_are_on_the_way():
    reporter = _TimedReporter()
    reporter.is_due = True  # every burst carries a report
    ctl, *_ = _controller(codec=None, reporter=reporter, clock=time.monotonic)
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    # One message per burst, so several bursts (and reports) are on their way.
    worker, bridge = _start(profile, policy=ctl, limits=AggregationLimits(enabled=False))
    sink = _TimedSink(held=True)  # the radio takes nothing yet
    for n in range(6):
        assert worker.submit("t", b"message %d" % n)
    worker.start()
    worker.attach(sink)
    try:
        assert _wait_for(lambda: len(bridge.sent.values) >= 4)
        assert reporter.transmitted == []
        sink.release()
        assert _wait_for(lambda: len(reporter.transmitted) >= 4)
    finally:
        worker.stop()

    sent = len(reporter.transmitted)
    assert [seq for seq, _ in reporter.transmitted] == list(range(1, sent + 1))
    assert [t for _, t in reporter.transmitted] == pytest.approx(
        [t + 1.6e-6 for t in sink.times[:sent]], abs=1e-12)


def test_a_burst_dropped_by_a_detach_before_it_was_handed_over_gets_no_on_air():
    sink, policy = _TimedSink(held=True), _AirPolicy()
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    worker, bridge = _start(profile, policy=policy)
    assert worker.submit("t", b"never on the air")
    worker.start()
    worker.attach(sink)
    try:
        assert _wait_for(lambda: len(bridge.sent.values) >= 1)
        sink._ready.clear()  # the stop dropped it: the radio never took it
        worker.detach()
        sink.release()
        time.sleep(0.05)
    finally:
        worker.stop()
    assert policy.air == [] and "sent" in policy.order


def test_an_idle_worker_hands_on_a_late_report_within_a_few_ms():
    sink, policy = _TimedSink(held=True), _AirPolicy()
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    worker, bridge = _start(profile, policy=policy)
    assert worker.submit("t", b"one")
    worker.start()
    worker.attach(sink)
    try:
        assert _wait_for(lambda: len(bridge.sent.values) >= 1)
        time.sleep(0.2)  # idle: nothing more to send; the radio has not taken it yet
        assert policy.air == []
        released = time.monotonic()
        sink.release()
        assert _wait_for(lambda: policy.air, 1.0)
        assert time.monotonic() - released < 0.02
    finally:
        worker.stop()


def test_the_queue_wait_cap_refuses_new_messages_while_the_oldest_waits_too_long():
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    transmitter = MessageTransmitter(profile)
    now = [100.0]
    from ofdm_message_link.tx_app import TransmitWorker, _Bridge

    worker = TransmitWorker(transmitter, _Bridge(), clock=lambda: now[0],
                            max_queue_wait_s=0.05)
    assert worker.submit("t", b"a")
    now[0] += 0.04
    assert worker.submit("t", b"b")
    now[0] += 0.02  # the oldest has waited 60 ms
    assert not worker.submit("t", b"c")
    assert worker.rejected_queue_wait == 1
    with pytest.raises(ValueError):
        TransmitWorker(transmitter, _Bridge(), max_queue_wait_s=0.0)


class _NoAirPolicy(_AirPolicy):
    """A BurstPolicy without the optional on_air hook."""

    on_air = None


def test_without_an_on_air_hook_nothing_is_kept_and_the_idle_worker_does_not_poll_fast():
    sink, policy = _TimedSink(), _NoAirPolicy()
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    worker, bridge = _start(profile, policy=policy, limits=AggregationLimits(enabled=False))
    for n in range(10):
        assert worker.submit("t", b"m%d" % n)
    calls = [0]
    take = sink.take_on_air

    def counting():
        calls[0] += 1
        return take()

    sink.take_on_air = counting
    worker.start()
    worker.attach(sink)
    try:
        assert _wait_for(lambda: len(bridge.sent.values) >= 10)
        time.sleep(0.05)
        idle_from = calls[0]
        time.sleep(0.5)
        idle_calls = calls[0] - idle_from
    finally:
        worker.stop()
    assert len(worker._in_flight) == 0
    assert sink._ready == []  # the sink's reports were still taken
    assert idle_calls < 20  # not every 3 ms


class _LateReportSink(_TimedSink):
    """Its reports show only after the stop: the last bursts it handed over."""

    def stop(self):
        self.release()


def test_a_new_radio_does_not_lose_the_on_air_of_the_old_ones_last_bursts():
    old, new, policy = _LateReportSink(held=True), _TimedSink(), _AirPolicy()
    profile = build_phy_profile(load_link_config("configs/default.yaml"))
    worker, bridge = _start(profile, policy=policy)
    assert worker.submit("t", b"on the old radio")
    worker.start()
    worker.attach(old)
    try:
        assert _wait_for(lambda: len(bridge.sent.values) >= 1)
        worker.detach()
        worker.attach(new)
        assert _wait_for(lambda: policy.air, 1.0)
    finally:
        worker.stop()
    ((burst, device_time_s, _pair),) = policy.air
    assert device_time_s == pytest.approx(old.times[0] + 1.6e-6, abs=1e-12)
