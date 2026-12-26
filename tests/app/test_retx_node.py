"""``link.retx`` wired into a node: the bursts, the receiver, and two nodes back to back."""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import numpy as np
import pytest
from la_fakes import report as link_report
from stream_fixtures import MEASUREMENT, profile
from test_rx_observer import _Bridge as _RxBridge
from test_rx_observer import _run, _Source

from ofdm_link.config import ConfigError, RetxConfig, validate_config
from ofdm_link.phy.ampdu import pack_blocks, subframe_length, unpack_block
from ofdm_link.phy.codec import CURRENT_PROTOCOL_VERSION, Frame, FrameKind, serialize_frame
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_message_link import link, retx
from ofdm_message_link.aggregation import AggregationLimits, block_layouts
from ofdm_message_link.burst_events import BurstEventRecorder
from ofdm_message_link.control import (
    decode_lcp,
    decode_status_lcp,
    feedback_lcp,
    is_status,
    status_lcp,
)
from ofdm_message_link.la.api import LaContext, ReporterContext
from ofdm_message_link.la.control_mode import ControlModeSelector, ControlModeSettings
from ofdm_message_link.la.controller import LinkController
from ofdm_message_link.la.fixed import FixedMcs
from ofdm_message_link.la.reporter import DefaultReporter
from ofdm_message_link.link import (
    ControlContext,
    MessageReceiver,
    MessageTransmitter,
    load_link_config,
    sequence_runs,
)
from ofdm_message_link.retx_node import RetxNode, retx_settings
from ofdm_message_link.rx_app import ReceiveWorker
from ofdm_message_link.tx_app import TransmitWorker

NEW_FORMAT = "configs/profiles/new_format_tx.yaml"
LIMITS = AggregationLimits(max_burst_airtime_s=4e-3)
SETTINGS = retx_settings(RetxConfig(mode="arq"), 4e-3)
SEEDS = {1: (1, 63), 2: (64, 127)}


@pytest.fixture(scope="module")
def v6():
    return profile(MEASUREMENT, NEW_FORMAT)


def _status(*missing: int, latest: int = 9) -> tuple[retx.Status, bytes]:
    status = retx.Status(latest, tuple(retx.StatusEntry(number, 0) for number in missing))
    return status, status_lcp(status, 1, 2)


def _pieces(transmitter, *payloads: bytes):
    return [transmitter.fragment_message(payload)[0] for payload in payloads]


def _feed(receiver, *bursts) -> list:
    """Each burst alone, with silence around it."""

    out = []
    for burst in bursts:
        out += receiver.feed(np.concatenate((burst.samples, np.zeros(400, np.complex64))))
    return out


def _mpdu(burst, index: int) -> bytes:
    """The frame of the burst's datagram ``index``."""

    entry = mcs_entry(burst.mcs_index)
    return serialize_frame(Frame(
        protocol_version=CURRENT_PROTOCOL_VERSION, kind=FrameKind.DATA, mcs=entry.modulation,
        sequence=burst.sequences[index], payload=burst.datagrams[index].encode()))


def _control_mpdu(payload: bytes) -> bytes:
    return serialize_frame(Frame(
        protocol_version=CURRENT_PROTOCOL_VERSION, kind=FrameKind.CONTROL,
        mcs=mcs_entry(33).modulation, sequence=0, payload=payload))


def _payloads(messages) -> list[bytes]:
    return [message.message.payload for message in messages]


# -- configuration ----------------------------------------------------------


def test_the_section_is_optional_off_and_checked() -> None:
    raw = load_link_config("configs/default.yaml")
    assert raw.retx == RetxConfig() and raw.retx.mode == "off"
    import yaml

    base = yaml.safe_load(open("configs/default.yaml", encoding="utf-8"))
    without = {key: value for key, value in base.items() if key != "link"}
    assert validate_config(without) == raw
    base["phy"]["v6"] = {"enabled_tx": True}
    base["link"] = {"retx": {"mode": "arq", "rto_ms": 80, "max_retx": 1}}
    settings = retx_settings(validate_config(base).retx, 4e-3)
    assert (settings.rto_s, settings.max_retx, settings.lifetime_s) == (0.08, 1, 0.2)
    for bad in ({"mode": "harq"}, {"mode": "arq", "max_retx": 4}, {"lifetime_ms": 0}, {"x": 1}):
        base["link"] = {"retx": bad}
        with pytest.raises(ConfigError):
            validate_config(base)
    base["phy"]["v6"] = {"enabled_tx": False}
    base["link"] = {"retx": {"mode": "arq"}}
    with pytest.raises(ConfigError, match="enabled_tx"):
        validate_config(base)


# -- blocks and bursts ------------------------------------------------------


def test_the_class_mark_travels_and_damage_is_noticed() -> None:
    mpdus = [bytes([i]) * 50 for i in range(3)]
    (layout, *_) = [x for x in block_layouts((50, 50, 50)) if x.counts == (3,)]
    (block,) = pack_blocks(mpdus, layout.block_bytes + 40, layout.counts, {1, 2})
    content = unpack_block(block)
    assert content.mpdus == tuple(mpdus)
    assert content.reliable == (False, True, True) and content.complete
    torn = bytearray(block)
    torn[56 + 2] ^= 1  # the CRC-8 of the second delimiter
    assert unpack_block(bytes(torn)).mpdus == (mpdus[0],)
    assert not unpack_block(bytes(torn)).complete
    assert not unpack_block(pack_blocks([mpdus[0]], 100, (1,))[0][56:]).complete  # fill only


def test_the_classes_never_share_a_block_and_number_apart(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    pieces = _pieces(transmitter, *(bytes([i]) * 100 for i in range(6)))
    burst = transmitter.encode_datagrams(pieces, control_payloads=(b"c" * 8,), reliable={2, 3, 5})
    assert burst.sequences == (0, 1, 0, 1, 2, 2) and burst.reliable == (2, 3, 5)
    assert transmitter.next_sequence == 3
    # Only the blocks with reliable packets can be sent again, and those hold no others.
    contents = [unpack_block(b) for b in burst.carried.blocks.values()]
    assert [mpdu for content in contents for mpdu in content.mpdus] == [
        _mpdu(burst, index) for index in (2, 3, 5)]
    assert all(all(content.reliable) for content in contents)
    assert len(contents) < burst.block_count
    # The plan knows of the extra blocks.
    limits = replace(LIMITS, max_psdu_bytes=burst.psdu_bytes)
    assert transmitter.plan_burst(pieces, limits, extra_mpdu_lengths=(19,),
                                  reliable={2, 3, 5}) == 6
    assert transmitter.plan_burst(
        pieces, replace(limits, max_psdu_bytes=burst.psdu_bytes - 1),
        extra_mpdu_lengths=(19,), reliable={2, 3, 5}) == 5


def test_an_old_format_burst_carries_reliable_packets_like_any_other(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(12))
    twin = MessageTransmitter(v6, mcs_entry=mcs_entry(12))
    pieces = _pieces(transmitter, b"a" * 50, b"b" * 60)
    burst = transmitter.encode_datagrams(pieces, reliable={0, 1}, status=_status(1))
    assert (burst.sequences, burst.reliable, burst.carried, burst.status) == (
        (0, 1), (), None, None)
    assert np.array_equal(burst.samples, twin.encode_datagrams(pieces).samples)


def test_a_status_rides_in_the_fill_or_waits_and_always_goes_alone(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    status = _status(3)
    small, large = _pieces(transmitter, b"s" * 60, b"l" * 600)
    room = (large, large, small)  # a block each
    without = MessageTransmitter(v6, mcs_entry=mcs_entry(33)).encode_datagrams(room)
    riding = transmitter.encode_datagrams(room, status=status)
    assert riding.status == status[0] and riding.psdu_bytes == without.psdu_bytes
    full = transmitter.encode_datagrams((small, large), status=status)
    assert full.status is None and not full.control_sequences
    alone = transmitter.encode_datagrams((), status=status)
    assert alone.status == status[0] and alone.control_only
    heard = []

    class Handler:
        def on_control(self, payload, context):
            heard.append(decode_status_lcp(decode_lcp(payload)))

    receiver = MessageReceiver(v6, control_handler=Handler())
    assert _payloads(_feed(receiver, riding, full, alone)) == [
        b"l" * 600, b"l" * 600, b"s" * 60, b"s" * 60, b"l" * 600]
    assert heard == [status[0], status[0]]


@pytest.mark.parametrize("first,again", [(33, 33), (42, 27), (24, 21)])
def test_a_retransmission_brings_the_same_packets_and_counts_for_nothing(
    v6, first, again
) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(first))
    node = RetxNode(SETTINGS, transmitter, node_id=1, peer_id=2)
    payloads = [bytes([i]) * 200 for i in range(4)]
    burst = transmitter.encode_datagrams(
        _pieces(transmitter, *payloads), control_payloads=(b"x" * 9,), reliable={2, 3})
    resend = retx.Retransmission(
        burst.burst_id, 2, mcs_entry(again), burst.carried.base_graph,
        burst.carried.block_bytes, burst.carried.blocks, 0.0)
    copy = transmitter.encode_retransmission(resend)
    assert copy.sample_count == round(v6.sample_rate * transmitter.retransmission_airtime_s(
        resend.entry, resend.block_bytes, len(resend.blocks), resend.base_graph))
    assert copy.burst_id == 1 and copy.sequence is None and not copy.control_only

    receiver = MessageReceiver(v6, retx=node)
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    try:
        got = _feed(receiver, copy)
        got += receiver.flush(20.0) + receiver.feed(np.zeros(12_288, np.complex64))
        got += receiver.flush(20.0)
    finally:
        receiver.close()
    assert _payloads(got) == payloads[2:] and {m.attempt for m in got} == {3}
    stats = receiver.stats
    assert (stats.bursts_decoded, stats.missing_bursts, stats.control_frames) == (0, 0, 0)
    assert not receiver.drain_burst_reports()
    (event,) = [e for e in recorder.drain()[0] if e.kind is not None]
    assert event.kind == "retx"
    assert (event.v6["try"], event.v6["orig_bid"], event.v6["rel"]) == (3, 0, [[0, 2]])


def test_without_retx_reliable_packets_come_through_once(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    burst = transmitter.encode_datagrams(_pieces(transmitter, b"a" * 90), reliable={0})
    copy = transmitter.encode_retransmission(retx.Retransmission(
        0, 1, mcs_entry(33), burst.carried.base_graph, burst.carried.block_bytes,
        burst.carried.blocks, 0.0))
    receiver = MessageReceiver(v6)
    assert _payloads(_feed(receiver, burst, copy)) == [b"a" * 90]
    assert receiver.stats.bursts_decoded == 1


def test_a_block_with_a_bad_packet_is_not_received(v6, monkeypatch) -> None:
    """The block passes its CRC, a packet in it does not: the peer has to hear 'missing'."""

    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    node = RetxNode(SETTINGS, transmitter, node_id=1, peer_id=2)
    receiver = MessageReceiver(v6, retx=node)
    before = transmitter.encode_datagrams(_pieces(transmitter, b"0"), reliable={0})
    assert _payloads(_feed(receiver, before)) == [b"0"]
    pack = link.pack_blocks

    def damage(mpdus, *arguments):
        bad = bytearray(mpdus[1])
        bad[-1] ^= 1
        return pack([mpdus[0], bytes(bad), *mpdus[2:]], *arguments)

    monkeypatch.setattr(link, "pack_blocks", damage)
    burst = transmitter.encode_datagrams(
        _pieces(transmitter, b"a" * 700, b"b" * 20), reliable={0, 1})
    assert burst.block_count == 1
    assert _feed(receiver, burst) == []  # nothing of it: the whole block comes again
    status, _ = node.status(time.monotonic(), control_only=True)
    assert status.entries == (retx.StatusEntry(1, retx.BurstState.BLOCKS_FAILED),)


def test_loss_and_reports_are_of_first_transmissions(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    node = RetxNode(SETTINGS, transmitter, node_id=1, peer_id=2)
    receiver = MessageReceiver(v6, retx=node)
    bursts = [
        transmitter.encode_datagrams(
            _pieces(transmitter, bytes([i]) * 300, bytes([i]) * 40), reliable={0})
        for i in range(4)
    ]
    copy = transmitter.encode_retransmission(retx.Retransmission(
        1, 1, mcs_entry(33), bursts[1].carried.base_graph, bursts[1].carried.block_bytes,
        bursts[1].carried.blocks, 0.0))
    got = _feed(receiver, bursts[0], *bursts[2:], copy)
    # The ordinary ones did not wait, the reliable ones are in order, burst 1 too.
    assert [p[0] for p in _payloads(got) if len(p) == 40] == [0, 2, 3]
    assert [p[0] for p in _payloads(got) if len(p) == 300] == [0, 1, 2, 3]
    assert [m.attempt for m in got if len(m.message.payload) == 300] == [1, 2, 1, 1]
    stats = receiver.stats
    assert (stats.bursts_decoded, stats.missing_bursts) == (6, 2)
    reports = receiver.drain_burst_reports()
    assert [(r.subframes_ok, r.subframes_lost) for r in reports] == [(2, 0), (2, 2), (2, 0)]


class _Heard:
    """In place of a RetxNode at the receiver: what it is told."""

    def __init__(self):
        self.bursts = []

    def on_burst(self, burst, now):
        self.bursts.append(burst)
        return ()

    def release(self, now):
        return ()


def test_what_the_receiver_says_of_a_burst(v6, monkeypatch) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    controls = []

    class Handler:
        def on_control(self, payload, context):
            controls.append(payload)

    heard = _Heard()
    receiver = MessageReceiver(v6, control_handler=Handler(), retx=heard)
    status, other = _status(3), b"no LCP"
    pieces = _pieces(transmitter, b"a" * 700, b"b" * 20)
    alone = transmitter.encode_datagrams((), status=status)
    joined = transmitter.encode_datagrams((), control_payloads=(other,), status=status)
    data = transmitter.encode_datagrams(pieces, control_payloads=(other,), reliable={0})
    _feed(receiver, alone, joined, data)
    # Only the first may go unanswered: a STATUS about a STATUS would never end.
    assert [burst.status_only for burst in heard.bursts] == [True, False, False]
    assert [burst.burst_id for burst in heard.bursts] == [0, 1, 2]
    assert not any(burst.late for burst in heard.bursts)

    # All of a burst again, a CONTROL frame and an ordinary packet with it: only the
    # reliable packet counts, however the peer came to send the rest.
    controls.clear()
    everything = pack_blocks([_control_mpdu(other), *(_mpdu(data, i) for i in (0, 1))],
                             1000, (3,), {1})
    copy = transmitter.encode_retransmission(
        retx.Retransmission(2, 1, mcs_entry(33), 1, 1000, dict(enumerate(everything)), 0.0))
    assert _feed(receiver, copy) == [] and controls == []
    (outcome,) = heard.bursts[-1].blocks
    assert [packet.sequence for packet in outcome.packets] == [0] and outcome.received
    assert (heard.bursts[-1].original_burst_id, heard.bursts[-1].block_numbers) == (2, (0,))

    # A block whose second delimiter is damaged: decoded, but not all of it is there.
    pack = link.pack_blocks

    def tear(mpdus, *arguments):
        (block,) = pack(mpdus, *arguments)
        torn = bytearray(block)
        torn[subframe_length(len(mpdus[0])) + 2] ^= 1
        return (bytes(torn),)

    with monkeypatch.context() as patch:
        patch.setattr(link, "pack_blocks", tear)
        torn = transmitter.encode_datagrams(pieces, reliable={0, 1})
    _feed(receiver, torn)
    (outcome,) = heard.bursts[-1].blocks
    assert outcome.decoded and not outcome.received

    # One that started before the one just heard, as with the long opening.
    monkeypatch.setattr(receiver, "_latest_start", 1 << 60)
    _feed(receiver, transmitter.encode_datagrams(pieces, reliable={0}))
    assert heard.bursts[-1].late


def test_a_packet_that_waits_goes_up_without_another_burst(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    receiver = MessageReceiver(
        v6, retx=RetxNode(SETTINGS, transmitter, node_id=1, peer_id=2))
    now = [100.0]
    receiver._clock = lambda: now[0]
    bursts = [transmitter.encode_datagrams(_pieces(transmitter, b"%d" % i), reliable={0})
              for i in range(6)]
    silence = np.zeros(1000, np.complex64)
    assert _payloads(_feed(receiver, bursts[0], bursts[2])) == [b"0"]
    now[0] += 0.149
    assert receiver.feed(silence) == () == receiver.release_held()
    now[0] += 0.002
    assert _payloads(receiver.feed(silence)) == [b"2"]
    assert _payloads(_feed(receiver, bursts[4])) == []
    now[0] += 0.151
    assert _payloads(receiver.release_held()) == [b"4"]  # what the worker calls without samples


def test_the_receive_worker_hands_it_up_when_samples_stop_coming(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    receiver = MessageReceiver(
        v6, retx=RetxNode(SETTINGS, transmitter, node_id=1, peer_id=2))
    first, _, last = (
        transmitter.encode_datagrams(_pieces(transmitter, b"%d" % i), reliable={0})
        for i in range(3))
    stream = np.concatenate((first.samples, last.samples, np.zeros(1000, np.complex64)))
    bridge = _RxBridge()
    _run(ReceiveWorker(receiver, bridge), _Source([stream]),
         lambda: len(bridge.message.values) == 2)
    assert _payloads(bridge.message.values) == [b"0", b"2"]


def test_a_retransmission_teaches_the_controller_nothing(v6) -> None:
    node = _Node(1, v6, control_mode="normal")
    told = []
    node.controller._la.on_sent = lambda *arguments: told.append(arguments)
    first = node.transmitter.encode_datagrams(_pieces(node.transmitter, b"a"), reliable={0})
    before = node.controller.snapshot()
    node.controller.on_sent(node.transmitter.encode_retransmission(retx.Retransmission(
        0, 1, mcs_entry(24), first.carried.base_graph, first.carried.block_bytes,
        first.carried.blocks, 0.0)), 1.0)
    assert told == [] and node.controller.snapshot() == before
    node.controller.on_sent(first, 1.1)
    assert len(told) == 1
    node.receiver.close()


@pytest.mark.parametrize("workers", [1, 2])
def test_loss_of_both_classes_is_the_same_in_stats_reports_and_events(v6, workers) -> None:
    """Long bursts, which are late, among short ones; four of them are not sent."""

    rates = (20, 20, 24, 24, 23, 23, 33, 33) * 4
    unsent = (9, 14, 20, 26)
    transmitter = MessageTransmitter(v6)
    parts = [np.zeros(500)]
    for number, mcs in enumerate(rates):
        samples = transmitter.encode_datagrams(
            _pieces(transmitter, bytes([number]) * 100), entry=mcs_entry(mcs),
            reliable={0} if number % 3 else ()).samples
        parts += [np.zeros(20 + samples.size) if number in unsent else samples, np.zeros(20)]
    stream = (0.1 * np.concatenate((*parts, np.zeros(30_000)))).astype(np.complex64)
    receiver = MessageReceiver(v6, max_sequence_gap=1024, decode_workers=workers)
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    reports = []
    for start in range(0, stream.size, 8192):
        receiver.feed(stream[start : start + 8192])
        reports += receiver.drain_burst_reports()
        assert sum(r.subframes_lost for r in reports) == receiver.stats.missing_bursts
    receiver.flush(60.0)
    receiver.close()
    reports += receiver.drain_burst_reports()
    events = recorder.drain()[0]
    assert len(reports) == len(events) == len(rates) - len(unsent)
    assert receiver.stats.missing_bursts == receiver.stats.sequence_gaps == len(unsent)
    assert sum(report.subframes_lost for report in reports) == len(unsent)
    assert sum(event.lost for event in events) == len(unsent)


def test_runs_of_sequences() -> None:
    assert sequence_runs([]) == []
    assert sequence_runs([5, 6, 9, 10, 11]) == [[5, 2], [9, 3]]
    assert sequence_runs([65535, 0, 1]) == [[65535, 3]]


def test_the_nodes_own_burst_brings_no_packets_of_the_one_before(v6) -> None:
    """On the bench a node hears itself; over UDP it does not."""

    peer = MessageTransmitter(v6, mcs_entry=mcs_entry(33), seed_range=SEEDS[2])
    own = MessageTransmitter(v6, mcs_entry=mcs_entry(33), seed_range=SEEDS[1])
    receiver = MessageReceiver(
        v6, retx=RetxNode(SETTINGS, own, node_id=1, peer_id=2), own_seed_range=SEEDS[1])
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    try:
        _feed(receiver,
              peer.encode_datagrams(_pieces(peer, b"a" * 200, b"b" * 200), reliable={0, 1}),
              own.encode_datagrams(_pieces(own, b"c" * 200), reliable={0}))
        receiver.flush(20.0)
    finally:
        receiver.close()
    events = [event for event in recorder.drain()[0] if event.kind is not None]
    assert [(event.kind, event.v6.get("rel")) for event in events] == [
        ("data", [[0, 2]]), ("own", None)]


# -- a late burst (retx.py) -------------------------------------------------


def _received(burst_id, *sequences, late=False, original=None):
    packets = tuple(retx.Packet(s, s) for s in sequences)
    return retx.ReceivedBurst(
        burst_id, (retx.BlockOutcome(True, True, packets),), original_burst_id=original,
        block_numbers=() if original is None else (0,), late=late)


def test_a_burst_that_comes_late_is_no_restart() -> None:
    receiver = retx.RetxReceiver(retx.RetxSettings())
    assert [p.sequence for p in receiver.on_burst(_received(0, 0), 0.0)] == [0]
    assert receiver.on_burst(_received(3, 2), 0.01) == ()
    # Burst 1 had the long opening; 2 did too, and sends 3's block again by mistake.
    out = receiver.on_burst(_received(1, 1, late=True), 0.012)
    assert [p.sequence for p in out] == [1, 2]
    assert receiver.on_burst(_received(2, 2, late=True, original=3), 0.013) == ()
    counts = receiver.snapshot()
    assert counts.get("restarts", 0) == 0 and counts["duplicate_blocks"] == 1
    assert receiver.pending_status(0.02).entries == ()
    assert receiver.pending_status(0.02).latest_burst_id == 3


# -- two nodes back to back, real threads -----------------------------------


class _Bridge:
    class _Signal:
        def __init__(self):
            self.values = []

        def emit(self, value):
            self.values.append(value)

    def __init__(self):
        self.sent, self.failed = self._Signal(), self._Signal()


class _Node:
    """A node whose transmit thread also runs the peer's receiver, burst by burst."""

    retry_failed_send = False

    def __init__(self, node_id, prof, mcs=33, control_mode=None, retransmit=True):
        self.lost = lambda burst: False
        self.encoded = None  # the burst in the sink's hands
        self.got: list[tuple[float, object]] = []
        self.accepted = []
        seeds = SEEDS[node_id]
        self.transmitter = MessageTransmitter(prof, mcs_entry=mcs_entry(mcs), seed_range=seeds)
        for name in ("encode_datagrams", "encode_retransmission"):
            setattr(self.transmitter, name, self._kept(getattr(self.transmitter, name)))
        self.retx = RetxNode(
            SETTINGS, self.transmitter, node_id=node_id, peer_id=3 - node_id
        ) if retransmit else None
        entries = (mcs_entry(24), mcs_entry(mcs))
        self.controller = LinkController(
            node_id=node_id, peer_id=3 - node_id,
            la=FixedMcs(LaContext(entries, {}, mcs, float(prof.sample_rate), node_id,
                                  v6_tx=True)),
            # Reports are rare, so that nothing but a wake gets the thread going.
            reporter=DefaultReporter(ReporterContext(node_id, 3 - node_id), 5_000.0, 5_000.0),
            ladder=entries, control_entry=mcs_entry(24), sample_rate=float(prof.sample_rate),
            own_seed_range=seeds, robust_mcs=24, v6_tx=True,
            control_mode=ControlModeSelector(ControlModeSettings(mode=control_mode))
            if control_mode else None,
            long_control_entry=mcs_entry(20) if control_mode else None, retx=self.retx)
        self.receiver = MessageReceiver(
            prof, control_handler=self.controller, own_seed_range=seeds, retx=self.retx)
        self.bridge = _Bridge()
        self.worker = TransmitWorker(
            self.transmitter, self.bridge, aggregation=LIMITS, policy=self.controller,
            events=lambda kind, value: None, retx=self.retx)
        self.peer = None
        self.reported = []
        if self.retx is not None:
            on_sent = self.retx.on_sent
            self.retx.on_sent = lambda burst, now: (self.reported.append(burst),
                                                    on_sent(burst, now))

    def _kept(self, encode):
        def call(*arguments, **options):
            self.encoded = encode(*arguments, **options)
            return self.encoded

        return call

    def start(self):
        pass

    def stop(self):
        pass

    def send(self, samples):
        """The worker's sink: the air to the peer."""

        number = len(self.accepted)
        self.accepted.append(samples.size)
        if not self.lost(number):
            receiver = self.peer.receiver
            messages = receiver.feed(np.concatenate((samples, np.zeros(400, np.complex64))))
            now = time.monotonic()
            self.peer.got += [(now, message) for message in messages]
        return True


@pytest.fixture
def pair(v6):
    made = []

    def make(**options):
        nodes = [_Node(node_id, v6, **options) for node_id in (1, 2)]
        made.extend(nodes)
        nodes[0].peer, nodes[1].peer = nodes[1], nodes[0]
        for node in nodes:
            node.worker.start()
            node.worker.attach(node)
        return nodes

    yield make
    for node in made:
        node.worker.stop()
    for node in made:
        node.receiver.close()
        assert node.bridge.failed.values == []


def _wait_for(condition, timeout_s=4.0):
    deadline = time.monotonic() + timeout_s
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.002)
    return condition()


def _ordinary(payload_and_time) -> bytes:
    return payload_and_time[1].message.payload


def test_a_status_wakes_both_sleeping_transmit_threads(pair) -> None:
    """Receiver -> its transmit thread -> STATUS -> the sender's transmit thread."""

    one, two = pair()
    assert one.worker.submit("t", b"0", reliable=True)  # the first says where counting starts
    assert _wait_for(lambda: len(two.got) == 1)
    took = []
    for trial in range(5):
        time.sleep(0.12 + 0.017 * trial)  # both threads asleep, at some point of their 0.1 s
        lost = len(one.accepted)
        one.lost = lambda number, lost=lost: number == lost
        before = len(two.got)
        started = time.monotonic()
        assert one.worker.submit("t", b"first %d" % trial, reliable=True)
        assert _wait_for(lambda lost=lost: len(one.accepted) > lost)
        assert one.worker.submit("t", b"second %d" % trial, reliable=True)
        assert _wait_for(lambda before=before: len(two.got) == before + 2)
        took.append(two.got[-1][0] - started)
        assert [_ordinary(item) for item in two.got[before:]] == [
            b"first %d" % trial, b"second %d" % trial]
        assert [item[1].attempt for item in two.got[before:]] == [2, 1]
    # 2 ms for the STATUS to find a burst, and a few to encode and decode: not the
    # sleeping threads' 0.1 s, nor the 70 ms timeout.
    assert sorted(took)[2] < 0.040, took


def test_nobody_answers_and_nothing_hangs(pair) -> None:
    one, two = pair()
    one.retx.set_tx_lead(0.005)  # timeouts after 40 and 80 ms: both repeats fit
    two.lost = lambda number: True
    one.lost = lambda number: number < 2  # the burst with all three, and its first repeat
    for value in range(3):
        assert one.worker.submit("t", b"%d" % value, reliable=True)
    assert _wait_for(lambda: len(two.got) == 3), two.got
    assert [_ordinary(item) for item in two.got] == [b"0", b"1", b"2"]
    time.sleep(0.4)
    counts = one.retx.snapshot()["tx"]
    assert (counts["buffered_blocks"], counts["in_flight"]) == (0, 0)
    assert counts["retransmitted_bursts"] == counts["timeouts"] == 2
    sent = len(one.accepted)
    time.sleep(0.2)
    assert len(one.accepted) == sent  # quiet again


def test_a_peer_without_retransmission_soon_gets_no_repeats(v6) -> None:
    one = _Node(1, v6)
    one.peer = _Node(2, v6, retransmit=False)
    report = feedback_lcp(link_report(1, 0.0), 2, 1)
    one.worker.start()
    one.worker.attach(one)
    for value in range(16):
        one.worker.submit("t", b"%d" % value, reliable=True)
        time.sleep(0.1)
        one.controller.on_control(report, ControlContext(0.0, 24, None, 0))
    time.sleep(0.3)
    one.worker.stop()
    assert [_ordinary(item) for item in one.peer.got] == [b"%d" % v for v in range(16)]
    again = [n for n, burst in enumerate(one.reported) if burst.is_retransmission]
    counts = one.retx.snapshot()["tx"]
    assert counts["peer_silent"] == 1 and counts["buffered_bursts"] == 0
    assert 8 <= len(again) <= 14 and again[-1] < len(one.reported) - 3
    for node in (one, one.peer):
        node.receiver.close()


@pytest.mark.parametrize("control_mode", ["normal", "long"])
def test_every_burst_is_reported_whatever_it_carries(pair, control_mode) -> None:
    one, two = pair(control_mode=control_mode)
    firsts = []

    def every_other_first(number: int) -> bool:
        if isinstance(one.encoded.carried, retx.FirstTransmission):
            firsts.append(number)
            return len(firsts) % 2 == 0
        return False

    one.lost = every_other_first
    for value in range(12):
        for node in (one, two):
            node.worker.submit("t", bytes([value]) * 300, reliable=value % 2 == 0)
        time.sleep(0.01)
    time.sleep(0.35)
    for node in (one, two):
        records = node.bridge.sent.values
        assert len(node.reported) == len(node.accepted) == len(records)
        numbers = [burst.burst_id for burst in node.reported]
        assert numbers == list(range(len(numbers)))
        assert [record.retx["bid"] for record in records] == numbers
        snapshot = node.retx.snapshot()["tx"]
        assert snapshot["buffered_bursts"] == 0
    kinds = {(burst.control_only, burst.is_retransmission) for burst in one.reported}
    assert kinds == {(False, False), (True, False), (False, True)}
    control = {burst.mcs_index for burst in two.reported if burst.control_only}
    assert control == {20 if control_mode == "long" else 24}
    for node in (one, two):
        assert node.retx._sender.long_range == (control_mode == "long")
        assert node.retx._receiver.long_range == (control_mode == "long")
    if control_mode == "normal":
        # Only the reliable half was sent again, and none came twice.
        got = [_ordinary(item)[0] for item in two.got]
        assert [value for value in got if value % 2 == 0] == [0, 2, 4, 6, 8, 10]
        assert len(got) == len(set(got)) < 12
        for burst in one.reported:
            if burst.is_retransmission:
                assert all(any(unpack_block(b).reliable) for b in burst.carried.blocks.values())


def test_a_node_whose_answers_come_late_sends_few_status_for_a_second(v6) -> None:
    """The verdict lapses by itself: nothing may come any more that takes it back."""

    node = _Node(1, v6)
    for step in range(10):
        burst = node.transmitter.encode_datagrams(
            _pieces(node.transmitter, b"x"), reliable={0})
        node.retx.on_sent(burst, 0.3 * step)
        node.retx.on_status(retx.Status(burst.burst_id), 0.3 * step + 0.3)
    assert node.retx.snapshot()["tx"]["timeout_ms"] == 200.0

    def status_goes_after(now: float, number: int) -> float:
        node.retx.on_burst(_received(number, number), now)
        wait = node.retx.wait_s(now, mcs_entry(33))
        burst = node.transmitter.encode_datagrams(
            (), control_payloads=(), status=node.retx.status(now + wait, control_only=True))
        node.retx.on_sent(burst, now + wait)
        return wait

    waits = [status_goes_after(at, number) for number, at in enumerate(
        (3.01, 3.02, 3.43, 4.05, 4.07, 4.09))]
    # At once after a pause; then 0.4 s after the one before; from 4.0 s on as usual.
    assert waits == pytest.approx([0.002, 0.392, 0.382, 0.002, 0.002, 0.002], abs=1e-3)
    node.receiver.close()


def test_a_status_only_burst_starts_no_exchange(pair) -> None:
    one, two = pair()
    one.worker.submit("t", b"x", reliable=True)
    assert _wait_for(lambda: len(two.got) == 1)
    time.sleep(0.3)
    assert len(one.accepted) == 1 and len(two.accepted) == 1
    assert two.reported[0].status is not None and two.reported[0].control_only


def test_off_the_worker_asks_nothing_and_ignores_the_class(v6) -> None:
    """The same bursts whether or not the traffic is called reliable."""

    sent = []
    for reliable in (False, True):
        node = _Node(1, v6, retransmit=False)
        node.peer = _Node(2, v6, retransmit=False)
        samples = []
        node.send = lambda x, samples=samples: samples.append(np.array(x)) or True
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("ofdm_message_link.datagram.time.monotonic_ns", lambda: 1)
            for value in range(3):
                node.worker.submit("t", bytes([value]) * 500, reliable=reliable)
            node.worker.start()
            node.worker.attach(node)
            assert _wait_for(lambda samples=samples: len(samples) >= 1)
            time.sleep(0.05)
            node.worker.stop()
        records = node.bridge.sent.values
        assert all(record.retx is None for record in records)
        sent.append(samples)
    assert len(sent[0]) == len(sent[1])
    assert all(np.array_equal(a, b) for a, b in zip(*sent, strict=True))


def test_the_wake_is_not_lost_between_two_waits(v6) -> None:
    node = _Node(1, v6)
    node.worker.wake()
    started = time.monotonic()
    assert node.worker._take(5.0) is None and time.monotonic() - started < 1.0
    threading.Timer(0.05, node.worker.wake).start()
    assert node.worker._take(5.0) is None and time.monotonic() - started < 1.0
    node.worker.submit("t", b"a")
    assert node.worker._take(5.0).payload == b"a"
    assert node.worker._take(0.01) is None


def test_is_status_reads_only_a_status() -> None:
    assert is_status(_status(1)[1])
    assert not is_status(b"") and not is_status(_status(1)[1][:-1])
