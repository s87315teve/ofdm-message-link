"""node_app on a USRP B210 (--transport uhd), without hardware.

The factory, the B210 gain rules of the command line and the TX LO offset are
checked against fakes; the over-the-air run is in experiments/duplex_fdd/README.md.
"""

from __future__ import annotations

import pickle
import time

import numpy as np
import pytest
import tx_stand_in

from ofdm_link.radio import acknowledge_rf_transmission
from ofdm_link.radio.uhd import (
    RF_ENABLE_ACKNOWLEDGEMENT,
    B210Settings,
    create_b210_sink,
    create_b210_source,
)
from ofdm_message_link import node_app, node_options
from ofdm_message_link.node_engine import (
    DEFAULT_UHD_TX_BANDWIDTH_HZ,
    DEFAULT_UHD_TX_LO_OFFSET_HZ,
    UhdDuplexFactory,
)

ACK = RF_ENABLE_ACKNOWLEDGEMENT


# --------------------------------------------------------------------------
# radio layer: the TX LO offset
# --------------------------------------------------------------------------


class _Block:
    def __init__(self, *args):
        self.args = args
        self.calls = []

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name, args))

        return record


class _Uhd:
    def __init__(self):
        self.tunes = []

    def stream_args(self, **kwargs):
        return kwargs

    def usrp_sink(self, *args):
        return _Block(*args)

    def usrp_source(self, *args):
        return _Block(*args)

    def tune_request(self, target, lo_off):
        self.tunes.append((target, lo_off))
        return ("tune_request", target, lo_off)


def _center(block):
    return [args[0] for name, args in block.calls if name == "set_center_freq"]


def test_a_lo_offset_tunes_through_a_tune_request():
    uhd = _Uhd()
    settings = B210Settings(device_args="serial=30FE782", sample_rate=5_000_000,
                            center_frequency=2.42e9, tx_gain=65.0, bandwidth=25e6,
                            lo_offset=8e6)
    sink = create_b210_sink(settings, acknowledge_rf_transmission(ACK), uhd_api=uhd)
    assert _center(sink) == [("tune_request", 2.42e9, 8e6)]
    assert uhd.tunes == [(2.42e9, 8e6)]
    assert ("set_bandwidth", (25e6, 0)) in sink.calls


def test_without_a_lo_offset_the_block_tunes_directly():
    uhd = _Uhd()
    settings = B210Settings(device_args="serial=3150380", sample_rate=5_000_000,
                            center_frequency=2.46e9, channel=1)
    source = create_b210_source(settings, uhd_api=uhd)
    assert _center(source) == [2.46e9] and uhd.tunes == []


@pytest.mark.parametrize("offset", [29e6, -29e6, float("nan")])
def test_a_lo_offset_outside_28_mhz_is_refused(offset):
    with pytest.raises(ValueError):
        B210Settings(lo_offset=offset)


# --------------------------------------------------------------------------
# UhdDuplexFactory
# --------------------------------------------------------------------------


def _factory(**overrides):
    values = dict(serial="30FE782", sample_rate=5_000_000, tx_frequency=2.42e9,
                  rx_frequency=2.46e9, tx_gain_db=65.0, rx_gain_db=30.0, acknowledgement=ACK)
    values.update(overrides)
    return UhdDuplexFactory(**values)


def test_the_factory_puts_tx_on_rf_a_and_rx_on_rf_b_by_default():
    tx, rx = _factory().settings()
    assert tx.device_args == rx.device_args == "serial=30FE782"
    assert (tx.channel, rx.channel) == (0, 1)
    assert (tx.center_frequency, rx.center_frequency) == (2.42e9, 2.46e9)
    assert tx.lo_offset == DEFAULT_UHD_TX_LO_OFFSET_HZ == 8e6 and rx.lo_offset == 0.0
    assert tx.bandwidth == DEFAULT_UHD_TX_BANDWIDTH_HZ == 25e6 and rx.bandwidth == 5e6
    assert (tx.tx_gain, rx.rx_gain) == (65.0, 30.0)
    assert tx.tx_antenna == "TX/RX" and rx.rx_antenna == "TX/RX"


def test_the_factory_swaps_front_ends_and_takes_overrides():
    tx, rx = _factory(rx_channel=0, rx_antenna="RX2", rx_bandwidth=4e6, tx_lo_offset=0.0,
                      tx_bandwidth=10e6).settings()
    assert (tx.channel, rx.channel) == (1, 0) and rx.rx_antenna == "RX2"
    assert rx.bandwidth == 4e6 and tx.lo_offset == 0.0 and tx.bandwidth == 10e6


@pytest.mark.parametrize("overrides", [
    {"tx_gain_db": -5.0},       # a Pluto gain
    {"tx_gain_db": 95.0},
    {"rx_gain_db": 80.0},
    {"rx_channel": 2},
    {"sample_rate": 4_000_000},
    {"serial": "serial=30FE782"},
])
def test_the_factory_refuses_settings_a_b210_cannot_take(overrides):
    with pytest.raises((ValueError, TypeError)):
        _factory(**overrides).settings()


def test_the_factory_pickles_and_builds_sink_first_with_the_rf_token(monkeypatch):
    from ofdm_message_link import transport

    factory = _factory()
    assert pickle.loads(pickle.dumps(factory)) == factory
    built = []

    class Sink:
        def __init__(self, settings, token, *, peak_amplitude):
            built.append(("sink", settings.channel, settings.lo_offset, peak_amplitude))
            assert token is not None

    class Source:
        def __init__(self, settings, *, recv_frames):
            built.append(("source", settings.channel, recv_frames))

    monkeypatch.setattr(transport, "UhdSampleSink", Sink)
    monkeypatch.setattr(transport, "UhdSampleSource", Source)
    endpoint = factory()
    assert built == [("sink", 0, 8e6, 0.7), ("source", 1, None)]
    assert endpoint.shared is None and endpoint.snapshot() is None
    assert "30FE782" in endpoint.description and "RF B" in endpoint.description


def test_the_factory_refuses_a_wrong_acknowledgement():
    with pytest.raises(ValueError):
        _factory(acknowledgement="yes")()


# --------------------------------------------------------------------------
# the command line
# --------------------------------------------------------------------------


def _uhd_args(*extra):
    return ["--node-id", "1", "--transport", "uhd", "--headless", "--serial", "30FE782", *extra]


def test_uhd_is_accepted_with_b210_default_gains():
    args = node_options.parse_args(_uhd_args())
    assert args.transport == "uhd"
    assert (args.tx_gain, args.rx_gain) == (0.0, 30.0)


def test_pluto_and_udp_keep_their_gain_defaults():
    for transport in ("udp", "pluto"):
        args = node_options.parse_args(
            ["--node-id", "1", "--transport", transport, "--serial", "x"]
        )
        assert (args.tx_gain, args.rx_gain) == (-89.75, 15.0)


@pytest.mark.parametrize("flags", [
    ["--tx-gain", "-5"],          # a Pluto attenuation is not a B210 gain
    ["--tx-gain", "90"],
    ["--rx-gain", "77"],
    ["--gain-profile", "0:65,30:-20"],
    ["--channel", "2"],
    ["--antenna", "RX1"],
])
def test_uhd_refuses_values_outside_a_b210s_range(flags):
    with pytest.raises(SystemExit):
        node_options.parse_args(_uhd_args(*flags))


def test_a_pluto_gain_stays_refused_on_a_pluto():
    with pytest.raises(SystemExit):
        node_options.parse_args(["--node-id", "1", "--tx-gain", "65"])
    with pytest.raises(SystemExit):
        node_options.parse_args(["--node-id", "1", "--gain-profile", "0:65"])


def test_uhd_gain_profile_uses_the_b210_range():
    args = node_options.parse_args(_uhd_args("--tx-gain", "70", "--gain-profile", "0:70,30:40"))
    assert args.gain_profile == ((0.0, 70.0), (30.0, 40.0))


def test_headless_uhd_needs_a_serial():
    with pytest.raises(SystemExit):
        node_options.parse_args(["--node-id", "1", "--transport", "uhd", "--headless"])


def test_uhd_only_flags_are_refused_on_other_transports():
    for flag in ("--tx-lo-offset", "--tx-analog-bw"):
        with pytest.raises(SystemExit):
            node_options.parse_args(["--node-id", "1", flag, "1e6"])


def test_uhd_factory_from_the_command_line():
    args = node_options.parse_args(_uhd_args(
        "--tx-gain", "68", "--rx-gain", "28", "--enable-rf", "--acknowledgement", ACK,
    ))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert factory.serial == "30FE782" and factory.rx_channel == 1
    assert (factory.tx_frequency, factory.rx_frequency) == (2.42e9, 2.46e9)
    assert (factory.tx_gain_db, factory.rx_gain_db) == (68.0, 28.0)
    assert factory.tx_lo_offset == 8e6 and factory.tx_bandwidth == 25e6


def test_uhd_factory_takes_the_lo_offset_and_front_end_flags():
    args = node_options.parse_args(_uhd_args(
        "--node-id", "2", "--tx-lo-offset", "0", "--tx-analog-bw", "10e6", "--channel", "0",
        "--antenna", "RX2",
    ))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert (factory.tx_frequency, factory.rx_frequency) == (2.46e9, 2.42e9)
    assert factory.tx_lo_offset == 0.0 and factory.tx_bandwidth == 10e6
    assert factory.rx_channel == 0 and factory.rx_antenna == "RX2"



# --------------------------------------------------------------------------
# TX analog filter: wide enough for the LO-shifted signal at every rate
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rate", "old", "new"),
    [(5_000_000, 25e6, 25e6), (10_000_000, 25e6, 29e6), (15_360_000, None, 35e6),
     (20_000_000, 25e6, 40e6)],
)
def test_the_default_tx_filter_covers_the_shifted_band(rate, old, new):
    from ofdm_message_link.node_engine import default_uhd_tx_bandwidth

    width = default_uhd_tx_bandwidth(rate)
    assert width == new
    # Half-width covers the LO offset plus half the sampled band.
    assert width / 2 >= DEFAULT_UHD_TX_LO_OFFSET_HZ + rate / 2
    if old is not None and old < new:
        assert old / 2 < DEFAULT_UHD_TX_LO_OFFSET_HZ + rate / 2  # the old 25 MHz cut the edge


def test_the_filter_follows_the_lo_offset_and_never_drops_below_25_mhz():
    from ofdm_message_link.node_engine import default_uhd_tx_bandwidth

    assert default_uhd_tx_bandwidth(10_000_000, 0.0) == 25e6
    assert default_uhd_tx_bandwidth(10_000_000, 12e6) == 38e6
    assert default_uhd_tx_bandwidth(20_000_000, 28e6) == 56e6  # capped at the AD9361 maximum


def test_node_app_uses_the_rate_default_and_the_override_reproduces_25_mhz():
    def factory(*extra):
        args = node_options.parse_args(
            ["--node-id", "1", "--transport", "uhd", "--serial", "30FE782", "--enable-rf",
             "--acknowledgement", ACK, "--overlay", "configs/profiles/duplex_fdd_2420_2460.yaml",
             "--overlay", str(_rate_overlay(10_000_000)), *extra])
        setup = node_options.resolve_node(args)
        return node_app.uhd_factory(args, setup, serial="30FE782", tx_gain_db=70.0,
                                    rx_gain_db=30.0)

    assert factory().tx_bandwidth == 29e6
    assert factory("--tx-analog-bw", "25e6").tx_bandwidth == 25e6
    assert factory("--tx-lo-offset", "0").tx_bandwidth == 25e6


def _rate_overlay(rate):
    import tempfile
    from pathlib import Path

    path = Path(tempfile.mkdtemp()) / "rate.yaml"
    path.write_text(f"phy:\n  sample_rate: {rate}\nradio:\n  bandwidth: {rate}\n",
                    encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# --tx-guard-us: the zero guard before every keyed burst
# --------------------------------------------------------------------------


def test_the_tx_guard_defaults_to_the_sinks_own_value():
    from ofdm_message_link import transport

    args = node_options.parse_args(_uhd_args("--enable-rf", "--acknowledgement", ACK))
    assert args.tx_guard_us is None
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    # None: the sink is built exactly as before, with UhdSinkLimits' 250 us.
    assert factory.tx_settle_guard_s is None
    assert transport.UhdSinkLimits().tx_settle_guard_seconds == 250e-6


def test_the_tx_guard_option_reaches_the_sink(monkeypatch):
    from ofdm_message_link import transport

    args = node_options.parse_args(_uhd_args("--tx-guard-us", "1000", "--enable-rf",
                                             "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert factory.tx_settle_guard_s == pytest.approx(1e-3)
    assert pickle.loads(pickle.dumps(factory)) == factory
    built = []

    class Sink:
        def __init__(self, settings, token, *, peak_amplitude, limits):
            built.append(limits)

    class Source:
        def __init__(self, settings, *, recv_frames):
            pass

    monkeypatch.setattr(transport, "UhdSampleSink", Sink)
    monkeypatch.setattr(transport, "UhdSampleSource", Source)
    factory()
    assert built == [transport.UhdSinkLimits(tx_settle_guard_seconds=1e-3)]


@pytest.mark.parametrize("value", ["-1", "20001", "nan"])
def test_a_tx_guard_outside_0_to_20_ms_is_refused(value):
    with pytest.raises(SystemExit):
        node_options.parse_args(_uhd_args("--tx-guard-us", value))


def test_the_tx_guard_is_refused_on_other_transports():
    for transport in ("udp", "pluto"):
        with pytest.raises(SystemExit):
            node_options.parse_args(["--node-id", "1", "--transport", transport, "--serial",
                                     "x", "--tx-guard-us", "1000"])


def test_the_sink_leads_each_burst_with_the_guard_it_was_given(stand_in):
    from ofdm_message_link import transport

    sizes = {}
    for guard in (None, 1e-3):
        limits = None if guard is None else transport.UhdSinkLimits(tx_settle_guard_seconds=guard)
        sink, radio = stand_in(limits)
        assert sink.send(np.ones(1000, dtype=np.complex64))
        assert tx_stand_in.wait_for(lambda radio=radio: radio.starts())
        burst = radio.handed[0].samples
        zeros = int(np.argmax(np.abs(burst) > 0))
        assert not np.any(burst[:zeros])
        sizes[guard] = zeros
    assert sizes == {None: 1250, 1e-3: 5000}  # 250 us and 1 ms at 5 MS/s


@pytest.mark.parametrize(("extra", "expected"), [((), 250e-6), (("--tx-guard-us", "1000"), 1e-3)])
def test_the_events_start_line_records_the_tx_guard(tmp_path, extra, expected):
    from ofdm_message_link.burst_events import read_events

    path = tmp_path / "events.jsonl"
    args = node_options.parse_args(_uhd_args(*extra, "--events", str(path), "--enable-rf",
                                             "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    spec = node_app.build_spec(args, setup)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    node_app.open_events(args, setup, spec, factory).stop()
    (start,) = read_events(str(path), kinds=["start"])
    assert start["tx_settle_guard_s"] == pytest.approx(expected)


def test_the_events_start_line_has_no_tx_guard_without_a_b210(tmp_path):
    from ofdm_message_link.burst_events import read_events

    path = tmp_path / "events.jsonl"
    args = node_options.parse_args(["--node-id", "1", "--headless", "--events", str(path)])
    setup = node_options.resolve_node(args)
    spec = node_app.build_spec(args, setup)
    node_app.open_events(args, setup, spec, node_app.udp_factory(args, setup)).stop()
    (start,) = read_events(str(path), kinds=["start"])
    assert "tx_settle_guard_s" in start and start["tx_settle_guard_s"] is None


# --------------------------------------------------------------------------
# --tx-lead-ms: how far past the device clock each burst is timed
# --------------------------------------------------------------------------


@pytest.fixture
def stand_in():
    """A started B210 sink on the stand-in device and radio thread (tx_stand_in)."""

    made = []

    def make(limits, pause_s=0.0):
        from types import SimpleNamespace

        from ofdm_message_link import transport

        sink = transport.UhdSampleSink(SimpleNamespace(sample_rate=5_000_000.0),
                                       rf_enable=None, limits=limits)
        device = tx_stand_in.start(sink)
        radio = tx_stand_in.Radio(sink._queue, device)
        radio.pause_s = pause_s  # before its first work() call
        radio.start()
        made.append((sink, radio))
        sink.device = device
        return sink, radio

    yield make
    for sink, radio in made:
        sink.stop()
        radio.stop()


def _timed(sink, radio, samples=1000):
    """Send one burst; (its tx_time, the device time work() handed it over at)."""

    count = len(radio.starts())
    assert sink.send(np.ones(samples, dtype=np.complex64))
    assert tx_stand_in.wait_for(lambda: len(radio.starts()) > count)
    handed = [h for h in radio.handed if h.start is not None][-1]
    return handed.start, handed.device_at


# The device clock is read at the start and estimated on the host's clock after;
# a stamp is off by at most half that read plus the stand-in's scheduling.
_SLACK = 0.003


def _slack(sink):
    """_SLACK plus half the start's clock read: a loaded host stretches the stand-in's read."""

    return _SLACK + sink._timing.clock.read.half


def test_the_tx_lead_defaults_to_the_sinks_own_50_ms(stand_in):
    from ofdm_message_link import transport

    args = node_options.parse_args(_uhd_args("--enable-rf", "--acknowledgement", ACK))
    assert args.tx_lead_ms is None
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    # None: no limits are handed over, so the sink is built exactly as before.
    assert factory.tx_lead_s is None
    assert factory.sink_limits() is None
    assert transport.UhdSinkLimits().tx_lead_seconds == 0.05
    sink, radio = stand_in(None)
    start, sent_at = _timed(sink, radio)
    assert start == pytest.approx(sent_at + 0.05, abs=_slack(sink))
    assert sink.take_on_air() == [(None, pytest.approx(start + 1250 / 5e6, abs=1e-12))]


def test_the_tx_lead_option_reaches_the_sink(monkeypatch):
    from ofdm_message_link import transport

    args = node_options.parse_args(_uhd_args("--tx-lead-ms", "2", "--enable-rf",
                                             "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert factory.tx_lead_s == 0.002
    assert factory.tx_settle_guard_s is None
    assert pickle.loads(pickle.dumps(factory)) == factory
    built = []

    class Sink:
        def __init__(self, settings, token, *, peak_amplitude, limits):
            built.append(limits)

    class Source:
        def __init__(self, settings, *, recv_frames):
            pass

    monkeypatch.setattr(transport, "UhdSampleSink", Sink)
    monkeypatch.setattr(transport, "UhdSampleSource", Source)
    factory()
    # Only the lead changes; the settle guard and the rest stay the sink's own.
    assert built == [transport.UhdSinkLimits(tx_lead_seconds=0.002)]
    assert built[0].tx_settle_guard_seconds == 250e-6


def test_the_tx_lead_and_guard_options_reach_the_sink_together(monkeypatch):
    from ofdm_message_link import transport

    args = node_options.parse_args(_uhd_args("--tx-lead-ms", "5", "--tx-guard-us", "1000",
                                             "--enable-rf", "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert factory.sink_limits() == transport.UhdSinkLimits(
        tx_lead_seconds=0.005, tx_settle_guard_seconds=1e-3)


@pytest.mark.parametrize(("lead", "guard"), [(None, None), (0.002, None), (0.002, 1e-3),
                                             (0.0005, 1e-3)])
def test_the_sink_times_each_burst_with_the_lead_it_was_given(stand_in, lead, guard):
    from ofdm_message_link import transport

    given = {}
    if lead is not None:
        given["tx_lead_seconds"] = lead
    if guard is not None:
        given["tx_settle_guard_seconds"] = guard
    limits = transport.UhdSinkLimits(keyed_runs=False, **given)
    sent_at = 10.0
    sink, radio = stand_in(limits, pause_s=0.02)  # both are queued before work() takes one
    rate = 5_000_000.0
    used_lead = 0.05 if lead is None else lead
    used_guard = 250e-6 if guard is None else guard
    for _ in range(2):
        assert sink.send(np.ones(1000, dtype=np.complex64))
    assert tx_stand_in.wait_for(lambda: len(radio.starts()) == 2)
    (first, size), (second, _) = radio.starts()
    burst = radio.handed[0].samples
    # tx_time is the device clock at the stamp plus the lead, and the guard's
    # zeros are the first samples sent from it: the preamble is on the air
    # lead + guard after the stamp, also when the lead is shorter than the guard.
    assert first == pytest.approx(radio.handed[0].device_at + used_lead, abs=_slack(sink))
    assert first >= sent_at + 0.02
    zeros = int(round(used_guard * rate))
    assert not np.any(burst[:zeros]) and burst[zeros] != 0
    # A burst queued behind another goes the 20 us gap after its end, whatever the lead.
    assert second == pytest.approx(first + size / rate + 20e-6, abs=1e-9)
    assert [t for _, t in sink.take_on_air()] == pytest.approx(
        [first + zeros / rate, second + zeros / rate], abs=1e-12)


@pytest.mark.parametrize("value", ["0", "-1", "-0", "nan", "inf", "-inf"])
def test_a_tx_lead_that_is_not_finite_and_positive_is_refused(value):
    with pytest.raises(SystemExit):
        node_options.parse_args(_uhd_args("--tx-lead-ms", value))


@pytest.mark.parametrize("value", ["1", "0.5", "0.001"])
def test_a_small_tx_lead_is_taken(value):
    # No lower bound: the sweep goes down to 1-2 ms and beyond on purpose.
    args = node_options.parse_args(_uhd_args("--tx-lead-ms", value))
    assert args.tx_lead_ms == float(value)


@pytest.mark.parametrize("lead", [0.0, -0.01, float("nan"), float("inf"), "0.05", True, None])
def test_the_sink_limits_refuse_a_lead_that_is_not_finite_and_positive(lead):
    from ofdm_message_link import transport

    with pytest.raises(ValueError):
        transport.UhdSinkLimits(tx_lead_seconds=lead)


@pytest.mark.parametrize("lead", [0.0, -1e-3, float("nan"), float("inf")])
def test_a_factory_with_a_bad_lead_fails_before_any_child(lead):
    factory = UhdDuplexFactory(serial="F1", sample_rate=5_000_000, tx_frequency=2.42e9,
                               rx_frequency=2.46e9, tx_gain_db=0.0, rx_gain_db=30.0,
                               acknowledgement=ACK, tx_lead_s=lead)
    with pytest.raises(ValueError):
        factory.settings()


def test_the_tx_lead_is_refused_on_other_transports():
    for transport in ("udp", "pluto"):
        with pytest.raises(SystemExit):
            node_options.parse_args(["--node-id", "1", "--transport", transport, "--serial",
                                     "x", "--tx-lead-ms", "5"])


@pytest.mark.parametrize(("extra", "expected"), [((), 0.05), (("--tx-lead-ms", "2"), 0.002)])
def test_the_events_start_line_records_the_tx_lead(tmp_path, extra, expected):
    from ofdm_message_link.burst_events import read_events

    path = tmp_path / "events.jsonl"
    args = node_options.parse_args(_uhd_args(*extra, "--events", str(path), "--enable-rf",
                                             "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    spec = node_app.build_spec(args, setup)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    node_app.open_events(args, setup, spec, factory).stop()
    (start,) = read_events(str(path), kinds=["start"])
    assert start["tx_lead_s"] == expected
    assert start["tx_settle_guard_s"] == pytest.approx(250e-6)


def test_the_events_start_line_has_no_tx_lead_without_a_b210(tmp_path):
    from ofdm_message_link.burst_events import read_events

    path = tmp_path / "events.jsonl"
    args = node_options.parse_args(["--node-id", "1", "--headless", "--events", str(path)])
    setup = node_options.resolve_node(args)
    spec = node_app.build_spec(args, setup)
    node_app.open_events(args, setup, spec, node_app.udp_factory(args, setup)).stop()
    (start,) = read_events(str(path), kinds=["start"])
    assert "tx_lead_s" in start and start["tx_lead_s"] is None


# --------------------------------------------------------------------------
# set_tx_lead: the lead changed while the sink runs (control socket set_tx_lead)
# --------------------------------------------------------------------------


def _running_sink(lead_s):
    from types import SimpleNamespace

    from ofdm_message_link import transport

    return transport.UhdSampleSink(
        SimpleNamespace(sample_rate=5_000_000.0), rf_enable=None,
        limits=None if lead_s is None else transport.UhdSinkLimits(tx_lead_seconds=lead_s))


def test_a_new_lead_times_the_bursts_stamped_after_it(stand_in):
    from ofdm_message_link import transport

    rate, gap = 5_000_000.0, 20e-6
    sink, radio = stand_in(transport.UhdSinkLimits(tx_lead_seconds=0.02, keyed_runs=False))
    first, sent_at = _timed(sink, radio, 50_000)  # 10 ms of air
    assert first == pytest.approx(sent_at + 0.02, abs=_slack(sink))
    assert sink.set_tx_lead(0.005) == 0.005 and sink.tx_lead_seconds == 0.005
    # The first burst is not yet on the air.  A shorter lead does not put the
    # next one before it, nor onto it: it follows the gap.
    second, _ = _timed(sink, radio)
    first_end = first + (50_000 + 1250) / rate      # guard zeros and burst
    assert second == pytest.approx(first_end + gap, abs=1e-9)
    # Once those are through, the new lead is what times a burst.
    time.sleep(0.04)
    third, sent_at = _timed(sink, radio)
    assert third == pytest.approx(sent_at + 0.005, abs=_slack(sink))
    # A longer lead leaves a gap.
    assert sink.set_tx_lead(0.05) == 0.05
    fourth, sent_at = _timed(sink, radio)
    assert fourth == pytest.approx(sent_at + 0.05, abs=_slack(sink))
    starts = radio.starts()
    ends = [start + size / rate for start, size in starts]
    # Never back in time, never overlapping, whatever the lead did.
    assert all(later >= end + gap - 1e-9 for (later, _), end in zip(starts[1:], ends[:-1],
                                                                     strict=True))


@pytest.mark.parametrize("lead", [0.0, -0.01, float("nan"), float("inf"), "0.01", True, None])
def test_a_bad_lead_changes_nothing_and_the_sink_goes_on(stand_in, lead):
    from ofdm_message_link import transport

    sink, radio = stand_in(transport.UhdSinkLimits(tx_lead_seconds=0.02))
    _timed(sink, radio)
    with pytest.raises(ValueError):
        sink.set_tx_lead(lead)
    assert sink.tx_lead_seconds == 0.02
    time.sleep(0.03)
    start, sent_at = _timed(sink, radio)
    assert start == pytest.approx(sent_at + 0.02, abs=_slack(sink))
    assert sink.snapshot()["tx_lead_s"] == 0.02


def test_the_snapshot_says_the_lead_in_use():
    sink = _running_sink(0.02)
    assert sink.snapshot()["tx_lead_s"] == 0.02
    sink.set_tx_lead(0.0075)
    assert sink.snapshot()["tx_lead_s"] == 0.0075
    assert _running_sink(None).snapshot()["tx_lead_s"] == 0.05      # nothing given: the sink's own


def test_only_a_running_b210_sink_has_a_lead_to_set():
    from ofdm_message_link import transport

    with pytest.raises(transport.TransportError, match="not running"):
        transport.set_transport_tx_lead(None, 0.01)

    class Other:
        description = "udp 127.0.0.1:1"

    with pytest.raises(transport.TransportError, match="no TX lead"):
        transport.set_transport_tx_lead(Other(), 0.01)
    sink = _running_sink(0.02)
    assert transport.set_transport_tx_lead(sink, 0.01) == (0.02, 0.01)


class _LeadWorker:
    def __init__(self):
        self.calls = []

    def set_tx_lead(self, seconds, source=""):
        self.calls.append((seconds, source))
        return 0.02, seconds


def test_the_control_socket_sets_the_lead_in_ms():
    worker = _LeadWorker()
    monitor = node_app.NodeMonitor(1, "fdd", 5e6)
    handle = node_app.control_handler(worker, monitor, log_mark=lambda text: None,
                                      request_stop=lambda: None)
    assert handle({"cmd": "set_tx_lead", "ms": 10, "source": "cmd 7"}) == {
        "ok": True, "old_ms": 20.0, "tx_lead_ms": 10.0}
    assert worker.calls == [(0.01, "cmd 7")]
    for bad in (0, -1, float("nan"), float("inf"), "10", True, None):
        answer = handle({"cmd": "set_tx_lead", "ms": bad})
        assert answer["ok"] is False and "finite positive" in answer["error"]
    assert handle({"cmd": "set_tx_lead"})["ok"] is False
    assert len(worker.calls) == 1          # a bad request never reaches the node


def test_each_lead_change_is_in_the_stats_line_and_the_events_file(tmp_path):
    from test_node_headless import _child_stats

    from ofdm_message_link.burst_events import EventLogWriter, read_events

    monitor = node_app.NodeMonitor(1, "fdd", 5e6)
    change = {"old_s": 0.02, "new_s": 0.01, "source": "cmd 7", "t": 123.5}
    monitor.on_event("stats", _child_stats())
    monitor.on_event("tx_lead", change)
    line = monitor.line()
    assert line["tx_lead_changes"] == [change]
    assert "tx_lead_changes" not in monitor.line()        # each change once
    path = tmp_path / "events.jsonl"
    writer = EventLogWriter(str(path), node_id=1, sample_rate=5e6)
    writer.on_event("tx_lead", change)
    writer.stop()
    (row,) = read_events(str(path), kinds=["tx_lead"])
    assert (row["old_s"], row["new_s"], row["source"], row["mono"]) == (0.02, 0.01, "cmd 7", 123.5)


# --------------------------------------------------------------------------
# --tx-auto-lead-ms, --tx-max-scheduled-ms, --tx-queue-max-wait-ms
# --------------------------------------------------------------------------


def test_the_auto_lead_and_scheduled_air_options_reach_the_sink():
    from ofdm_message_link import transport

    args = node_options.parse_args(_uhd_args(
        "--tx-lead-ms", "4", "--tx-auto-lead-ms", "30", "--tx-max-scheduled-ms", "20",
        "--enable-rf", "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert pickle.loads(pickle.dumps(factory)) == factory
    assert factory.sink_limits() == transport.UhdSinkLimits(
        tx_lead_seconds=0.004, tx_auto_lead=True, tx_auto_lead_max_seconds=0.03,
        max_scheduled_seconds=0.02)
    # Without them the sink keeps its own defaults: no auto lead, no cap.
    plain = transport.UhdSinkLimits()
    assert (plain.tx_auto_lead, plain.max_scheduled_seconds) == (False, None)


def test_the_new_b210_options_are_refused_on_other_transports():
    for flag in ("--tx-auto-lead-ms", "--tx-max-scheduled-ms"):
        with pytest.raises(SystemExit):
            node_options.parse_args(["--node-id", "1", "--transport", "udp", flag, "5"])


def test_the_queue_wait_cap_reaches_the_child_spec():
    args = node_options.parse_args(["--node-id", "1", "--tx-queue-max-wait-ms", "50"])
    setup = node_options.resolve_node(args)
    assert node_app.build_spec(args, setup).tx_queue_max_wait_s == 0.05
    plain = node_options.parse_args(["--node-id", "1"])
    assert node_app.build_spec(plain, node_options.resolve_node(plain)).tx_queue_max_wait_s is None


# --------------------------------------------------------------------------
# --tx-usb-tail-pad: no burst ends on a USB packet boundary
# --------------------------------------------------------------------------


def test_a_last_packet_on_a_usb_packet_boundary_gets_one_more_sample():
    from ofdm_message_link import transport

    spp = transport.b200_samples_per_packet("serial=x")
    assert spp == 2040  # UHD 4.11 B200 send_frame_size 8176, 16-byte header, sc16
    # 1020 samples: 16 + 4 * 1020 = 4096 bytes, four USB 3 packets, no short one.
    assert transport.usb_tail_pad(2040 + 1020, spp) == 1
    assert transport.usb_tail_pad(2040 + 1019, spp) == 0
    assert transport.usb_tail_pad(2040 + 1021, spp) == 0
    assert transport.usb_tail_pad(2 * 2040, spp) == 0  # 8176 bytes
    for total in range(1, 3 * spp + 1):
        padded = total + transport.usb_tail_pad(total, spp)
        tail = padded % spp or spp
        assert (16 + 4 * tail) % 512, total
    assert transport.b200_samples_per_packet("serial=x,send_frame_size=4096") == 1020


@pytest.mark.parametrize("pad", [True, False])
def test_the_sink_pads_only_a_burst_ending_on_the_boundary(stand_in, pad):
    from ofdm_message_link import transport

    sink, radio = stand_in(transport.UhdSinkLimits(usb_tail_pad=pad, keyed_runs=False))
    guard = 1250  # 250 us at 5 MS/s
    assert sink.send(np.ones(2040 + 1020 - guard, dtype=np.complex64))
    assert sink.send(np.ones(2040 + 1000 - guard, dtype=np.complex64))
    assert tx_stand_in.wait_for(lambda: len(radio.handed) == 2)
    sizes = [len(burst.samples) for burst in radio.handed]
    assert sizes == ([3061, 3040] if pad else [3060, 3040])
    assert (radio.handed[0].samples[-1] == 0) == pad
    snapshot = sink.snapshot()
    assert (snapshot["usb_tail_pad"], snapshot["bursts_usb_tail_padded"]) == (pad, int(pad))


def test_the_usb_tail_pad_option_reaches_the_sink():
    from ofdm_message_link import transport

    assert transport.UhdSinkLimits().usb_tail_pad is True
    args = node_options.parse_args(_uhd_args("--tx-usb-tail-pad", "off", "--enable-rf",
                                             "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert factory.sink_limits() == transport.UhdSinkLimits(usb_tail_pad=False)
    with pytest.raises(SystemExit):
        node_options.parse_args(["--node-id", "1", "--transport", "udp",
                                 "--tx-usb-tail-pad", "on"])


# --------------------------------------------------------------------------
# --tx-keyed-runs: consecutive bursts without switching the transmitter off
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("extra", "given", "used"), [
    ((), None, True), (("--tx-keyed-runs", "on"), True, True),
    (("--tx-keyed-runs", "off"), False, False)])
def test_the_keyed_runs_option_reaches_the_sink_and_the_events_start_line(
        tmp_path, extra, given, used):
    from ofdm_message_link import transport
    from ofdm_message_link.burst_events import read_events

    path = tmp_path / "events.jsonl"
    args = node_options.parse_args(_uhd_args(*extra, "--events", str(path), "--enable-rf",
                                             "--acknowledgement", ACK))
    setup = node_options.resolve_node(args)
    factory = node_app.uhd_factory(args, setup, serial=args.serial,
                                   tx_gain_db=args.tx_gain, rx_gain_db=args.rx_gain)
    assert factory.tx_keyed_runs is given
    assert factory.sink_limits() == (
        None if given is None else transport.UhdSinkLimits(keyed_runs=given))
    node_app.open_events(args, setup, node_app.build_spec(args, setup), factory).stop()
    (start,) = read_events(str(path), kinds=["start"])
    assert start["tx_keyed_runs"] is used


def test_keyed_runs_are_refused_on_other_transports():
    with pytest.raises(SystemExit):
        node_options.parse_args(["--node-id", "1", "--transport", "udp", "--tx-keyed-runs", "on"])


def test_the_sink_block_is_built_without_a_length_tag():
    """With one, gr-uhd ignores tx_sob and tx_eob and ends every burst itself."""

    sink = create_b210_sink(B210Settings(device_args="serial=30FE782"),
                            acknowledge_rf_transmission(ACK), uhd_api=_Uhd())
    assert sink.args[2] == ""
