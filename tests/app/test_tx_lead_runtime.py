"""set_tx_lead and set_gain through a real node engine child, without a radio.

The child runs ``_node_main`` exactly as node_app runs it.  Its sink is the
real :class:`~ofdm_message_link.transport.UhdSampleSink` (``send``, the
hand-over queue and ``set_tx_lead`` unchanged) on the stand-ins of
``tx_stand_in``: a device clock that is the host's monotonic clock and a radio
thread that keeps each burst's ``tx_time``.  The idle
node's own control bursts are what it sends.
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
import tx_stand_in

from ofdm_message_link import node_options
from ofdm_message_link.link import build_phy_profile
from ofdm_message_link.node_engine import (
    DuplexEndpoint,
    NodeSpec,
    ProcessNodeWorker,
    UdpDuplexFactory,
)
from ofdm_message_link.options import load_link_config
from ofdm_message_link.transport import (
    TransportError,
    UdpSampleSource,
    UhdSampleSink,
    UhdSinkLimits,
)

RATE = 5_000_000.0
GAP_S = 20e-6


class StandInUhdSink(UhdSampleSink):
    """The B210 sink on the stand-in device and radio thread (tx_stand_in); the
    device clock is the host's monotonic clock.  Its snapshot adds each handed-over
    burst as (device time just after the hand-over, tx_time, end)."""

    def start(self):
        device = tx_stand_in.Device(at=time.monotonic())
        tx_stand_in.start(self, device)
        self._radio = tx_stand_in.Radio(self._queue, device)
        self._radio.start()

    def stop(self):
        super().stop()
        self._radio.stop()

    def snapshot(self):
        snapshot = super().snapshot()
        snapshot["timed"] = [(h.device_at, h.start, h.start + h.count / RATE)
                             for h in list(self._radio.handed) if h.start is not None]
        return snapshot


@dataclass(frozen=True)
class StandInUhdFactory:
    rx_port: int
    lead_s: float

    def __call__(self):
        settings = SimpleNamespace(sample_rate=RATE, device_args="stand-in",
                                   center_frequency=2.42e9, tx_gain=0.0)
        sink = StandInUhdSink(settings, None, limits=UhdSinkLimits(tx_lead_seconds=self.lead_s))
        return DuplexEndpoint(sink, UdpSampleSource(bind_host="127.0.0.1", port=self.rx_port),
                              description="stand-in uhd")


def _free_ports(count):
    probes = []
    for _ in range(count):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        probes.append(probe)
    ports = [probe.getsockname()[1] for probe in probes]
    for probe in probes:
        probe.close()
    return ports


class _Seen:
    def __init__(self):
        self.events = []
        self.gains = []
        self.stats = None

    def __call__(self, kind, value):
        if kind == "stats":
            self.stats = value
        elif kind == "tx_lead":
            self.events.append(dict(value))
        elif kind == "gain":
            self.gains.append(dict(value))

    def timed(self):
        transport = (self.stats or {}).get("tx", {}).get("transport") or {}
        return [tuple(row) for row in transport.get("timed", [])]

    def wait_for(self, condition, timeout_s=10.0):
        until = time.monotonic() + timeout_s
        while time.monotonic() < until:
            if condition():
                return
            time.sleep(0.05)
        raise AssertionError("timed out")


def _worker(seen):
    config = load_link_config("configs/default.yaml", [node_options.DEFAULT_NODE_OVERLAY])
    profile = build_phy_profile(config)
    ingress, egress = _free_ports(2)
    spec = NodeSpec(node_id=1, peer_id=node_options.peer_id(1), mcs_index=8,
                    control_mcs_index=8, seed_range=node_options.SEED_RANGES[1],
                    ingress_port=ingress, egress=("127.0.0.1", egress))
    return ProcessNodeWorker(profile, spec, seen, decode_workers=1)


def _lead_of(row):
    now, start, _ = row
    return start - now


def test_the_child_times_the_bursts_after_a_change_with_the_new_lead():
    seen = _Seen()
    worker = _worker(seen)
    worker.start()
    try:
        worker.attach_from(StandInUhdFactory(_free_ports(1)[0], 0.02))
        seen.wait_for(lambda: len(seen.timed()) >= 3)
        asked_at = time.monotonic()
        assert worker.set_tx_lead(0.005, "test") == (0.02, 0.005)
        seen.wait_for(lambda: seen.events)
        (event,) = seen.events
        assert (event["old_s"], event["new_s"], event["source"]) == (0.02, 0.005, "test")
        changed_at = event["t"]
        assert asked_at <= changed_at
        # Refused, and nothing changes: the link goes on with the lead it has.
        for bad in (0.0, -0.001, float("nan"), float("inf")):
            with pytest.raises(TransportError, match="ValueError"):
                worker.set_tx_lead(bad)
        after_bad = time.monotonic()
        seen.wait_for(lambda: sum(1 for row in seen.timed() if row[0] > after_bad) >= 3)
        assert seen.stats["tx"]["transport"]["tx_lead_s"] == 0.005
        assert len(seen.events) == 1
        timed = seen.timed()
    finally:
        try:
            worker.detach()
        finally:
            worker.stop()
    before = [row for row in timed if row[0] < asked_at]
    after = [row for row in timed if row[0] > changed_at]
    assert before and after
    for rows, lead in ((before, 0.02), (after, 0.005)):
        for previous, row in zip([None, *rows[:-1]], rows, strict=True):
            # timed with this lead, unless it waits behind the burst before it
            behind = previous is not None and row[1] == pytest.approx(previous[2] + GAP_S)
            # (row[0] is read just after the hand-over: up to a few ms late)
            assert behind or _lead_of(row) == pytest.approx(lead, abs=0.003)
    starts = [row[1] for row in timed]
    pairs = zip(timed[:-1], timed[1:], strict=True)
    assert all(row[1] >= previous[2] + GAP_S - 1e-9 for previous, row in pairs)
    assert starts == sorted(starts)


def test_a_gain_change_comes_out_of_the_child_with_its_old_value_and_reason():
    seen = _Seen()
    worker = _worker(seen)
    worker.start()
    try:
        worker.attach_from(StandInUhdFactory(_free_ports(1)[0], 0.02))
        assert worker.set_gain("tx", 10.0, "operator cmd_id=3") == 10.0
        assert worker.set_gain("tx", 5.0) == 5.0
        seen.wait_for(lambda: len(seen.gains) == 2)
    finally:
        try:
            worker.detach()
        finally:
            worker.stop()
    assert all(event.pop("t") > 0 for event in seen.gains)
    # the udp source has no stream position to tell
    common = {"dir": "tx", "off_before": None, "off_after": None}
    assert seen.gains == [
        {**common, "db": 10.0, "readback": 10.0, "old_db": 0.0, "source": "operator cmd_id=3"},
        {**common, "db": 5.0, "readback": 5.0, "old_db": 10.0, "source": ""},
    ]


def test_a_node_without_a_b210_says_so_and_goes_on():
    seen = _Seen()
    worker = _worker(seen)
    worker.start()
    try:
        tx_port, rx_port = _free_ports(2)
        worker.attach_from(UdpDuplexFactory(host="127.0.0.1", tx_port=tx_port, rx_port=rx_port))
        seen.wait_for(lambda: (seen.stats or {}).get("tx", {}).get("bursts", 0) >= 1)
        with pytest.raises(TransportError, match="no TX lead"):
            worker.set_tx_lead(0.01)
        bursts = seen.stats["tx"]["bursts"]
        seen.wait_for(lambda: seen.stats["tx"]["bursts"] > bursts + 1)
        assert seen.events == []
    finally:
        try:
            worker.detach()
        finally:
            worker.stop()


def test_without_a_radio_there_is_nothing_to_change():
    seen = _Seen()
    worker = _worker(seen)
    worker.start()
    try:
        with pytest.raises(TransportError, match="not running"):
            worker.set_tx_lead(0.01)
    finally:
        worker.stop()
