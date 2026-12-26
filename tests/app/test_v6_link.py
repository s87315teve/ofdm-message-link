"""The new air format through the message link: packing, sending, receiving, reporting."""

from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest
from stream_fixtures import MEASUREMENT, deliver, profile, v5_stream
from test_v5_link import _Bridge, _RecordingSink, _wait_for

from ofdm_link.phy.ampdu import pack_blocks, subframe_length, unpack_block
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_message_link.aggregation import AggregationLimits, block_layouts, plan_blocks
from ofdm_message_link.burst_events import (
    BURST_FIELDS,
    V6_FIELDS,
    BurstEventRecorder,
    EventLogWriter,
    read_events,
)
from ofdm_message_link.la.api import LaContext, ReporterContext
from ofdm_message_link.la.controller import LinkController
from ofdm_message_link.la.fixed import FixedMcs
from ofdm_message_link.la.reporter import DefaultReporter
from ofdm_message_link.link import (
    FRAME_OVERHEAD_BYTES,
    MessageReceiver,
    MessageTransmitter,
)
from ofdm_message_link.tx_app import TransmitWorker

NEW_FORMAT = "configs/profiles/new_format_tx.yaml"
LIMITS = AggregationLimits(max_burst_airtime_s=4e-3)


@pytest.fixture(scope="module")
def v6():
    return profile(MEASUREMENT, NEW_FORMAT)


# -- packing ----------------------------------------------------------------


@pytest.mark.parametrize("seed", range(5))
def test_blocks_hold_whole_packets_and_give_them_back(seed) -> None:
    rng = np.random.default_rng(seed)
    for _ in range(40):
        sizes = [int(rng.integers(14, 1000)) for _ in range(int(rng.integers(1, 20)))]
        mpdus = [rng.bytes(size) for size in sizes]
        for layout in block_layouts(tuple(sizes)):
            blocks = pack_blocks(mpdus, layout.block_bytes, layout.counts)
            assert {len(block) for block in blocks} == {layout.block_bytes}
            contents = [unpack_block(block) for block in blocks]
            # So a lost block costs exactly its own packets.
            assert [len(content.mpdus) for content in contents] == list(layout.counts)
            assert [mpdu for content in contents for mpdu in content.mpdus] == mpdus
            assert all(content.complete for content in contents)


def test_a_short_control_frame_does_not_take_a_block_of_its_own() -> None:
    lengths = (40, 943 - 4, 943 - 4)

    def samples(block_bytes, count):
        return block_bytes * count

    layout = plan_blocks(lengths, samples, 1e6, AggregationLimits(enabled=False), minimum=3)
    assert layout.counts == (2, 1)
    assert layout.block_bytes == subframe_length(40) + 943


def test_a_packet_longer_than_a_block_is_refused_with_the_limit() -> None:
    with pytest.raises(ValueError, match="1053"):
        block_layouts((1050,))


def test_the_plan_keeps_to_the_caps_and_the_encoder_to_the_plan(v6) -> None:
    rng = np.random.default_rng(1)
    for mcs in (24, 33, 46):
        transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(mcs))
        pieces = [
            transmitter.encode_message(rng.bytes(int(size)))[0].datagrams[0]
            for size in rng.integers(100, 800, 40)
        ]
        control = (rng.bytes(60),)
        extras = [len(control[0]) + FRAME_OVERHEAD_BYTES]
        count = transmitter.plan_burst(pieces, LIMITS, extra_mpdu_lengths=extras)
        assert 1 <= count <= 32
        burst = transmitter.encode_datagrams(pieces[:count], control_payloads=control)
        airtime = burst.sample_count / v6.sample_rate
        assert airtime <= LIMITS.max_burst_airtime_s or count == 1
        assert burst.psdu_bytes <= LIMITS.max_psdu_bytes
        if count < 32:
            more = transmitter.encode_datagrams(pieces[: count + 1], control_payloads=control)
            assert (more.sample_count / v6.sample_rate > LIMITS.max_burst_airtime_s
                    or more.psdu_bytes > LIMITS.max_psdu_bytes)


# -- sending ----------------------------------------------------------------


def test_new_entries_need_the_configuration_and_say_so() -> None:
    plain = profile()
    with pytest.raises(ValueError, match="phy.v6.enabled_tx"):
        MessageTransmitter(plain, mcs_entry=mcs_entry(33))
    transmitter = MessageTransmitter(plain)
    with pytest.raises(ValueError, match="phy.v6.enabled_tx"):
        transmitter.select_mcs_entry(mcs_entry(33))
    with pytest.raises(ValueError, match="legacy"):
        transmitter.select_mcs_entry(mcs_entry(3))


@pytest.mark.parametrize("mcs", [20, 23])
def test_the_airtime_plan_knows_the_midambles_of_the_long_range_rates(v6, mcs) -> None:
    """32 symbols apart, not 64: the most packets that keep to the cap, not one more."""

    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(mcs))
    pieces = [transmitter.encode_message(bytes(60))[0].datagrams[0] for _ in range(14)]
    sizes = [transmitter.encode_datagrams(pieces[:n]).sample_count for n in range(1, 15)]
    for cap in {*sizes[1:-1], *(size - 1 for size in sizes[1:])}:
        limits = AggregationLimits(max_burst_airtime_s=(cap + 0.5) / v6.sample_rate)
        count = transmitter.plan_burst(pieces, limits)
        assert sizes[count - 1] <= cap < sizes[count]


def test_an_enabled_transmitter_sends_old_entries_exactly_as_before(v6) -> None:
    before, _ = v5_stream(profile(MEASUREMENT), bursts=6)
    after, _ = v5_stream(v6, bursts=6)
    np.testing.assert_array_equal(before, after)


def test_burst_numbers_count_new_bursts_and_every_one_is_scrambled(v6) -> None:
    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(33))
    bursts = [transmitter.encode_message(b"m")[0] for _ in range(3)]
    transmitter.select_mcs_entry(mcs_entry(12))
    assert transmitter.encode_message(b"old")[0].burst_id is None
    transmitter.select_mcs_entry(mcs_entry(46))
    bursts.append(transmitter.encode_message(b"m")[0])
    assert [burst.burst_id for burst in bursts] == [0, 1, 2, 3]
    assert all(1 <= burst.scrambler_seed <= 127 for burst in bursts)


# -- receiving --------------------------------------------------------------


LONG_MIX = (20, 12, 33, 23, 12, 21, 24, 20)


def _with_tail(stream):
    """Noise after the last burst: a preamble at the very end is not decided."""

    noise = np.random.default_rng(1).normal(scale=0.01, size=(12_000, 2)) @ [1, 1j]
    return np.concatenate((stream, noise)).astype(np.complex64)


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("chunk", [1500, 8192])
def test_long_range_and_other_bursts_are_all_delivered(v6, workers, chunk) -> None:
    """Also when nothing else is said about them: nothing missing, nothing out of place."""

    stream, payloads = v5_stream(v6, seed=12, bursts=24, mcs_indices=LONG_MIX, snr_db=27.0,
                                 payload_bytes=70)
    stream = _with_tail(stream)
    receiver = MessageReceiver(v6, decode_workers=workers)
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    received = [message for start in range(0, stream.size, chunk)
                for message in receiver.feed(stream[start : start + chunk])]
    received += receiver.flush(60.0)
    receiver.close()
    assert sorted(m.message.payload for m in received) == sorted(payloads)
    short = [m.message.payload for m in received if m.mcs_index not in range(20, 24)]
    assert short == [p for i, p in enumerate(payloads) if LONG_MIX[i % 8] not in range(20, 24)]
    assert receiver.decoder_snapshot().detected_long_candidates == 12
    assert len(receiver.drain_peer_snr_db()) == 24

    events, _ = recorder.drain()
    assert recorder.unmatched_links == 0
    assert [event.mcs for event in events] == [LONG_MIX[i % 8] for i in range(24)]
    assert all(event.hdr == event.pl == "ok" for event in events)
    assert [event.v6["pre"] for event in events if event.v6] == [
        "long" if mcs < 24 else "short" for mcs in LONG_MIX * 3 if mcs >= 20]


def test_a_burst_that_comes_late_is_not_counted_as_lost(v6, monkeypatch) -> None:
    """The long-range detector is held up: its bursts come after all the others."""

    from ofdm_link.phy import sync_long

    release, scan = threading.Event(), sync_long.scan

    def stuck(samples, config):
        assert release.wait(60.0)
        return scan(samples, config)

    monkeypatch.setattr(sync_long, "scan", stuck)
    sender = MessageTransmitter(v6)
    parts, sent = [np.zeros(500)], []
    for mcs in (12, 20, 20, 33, 20, 12):
        sender.select_mcs_entry(mcs_entry(mcs))
        sent.append(bytes([mcs]) * 60)
        parts += [sender.encode_message(sent[-1])[0].samples, np.zeros(300)]
    stream = _with_tail(0.1 * np.concatenate(parts))
    receiver = MessageReceiver(v6, max_sequence_gap=1024)
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    first = receiver.feed(stream)
    assert [m.mcs_index for m in first] == [12, 33, 12]
    # What follows a gap waits: the skipped ones may still come.
    assert receiver.stats.missing_bursts == 0
    assert [report.mcs_index for report in receiver.drain_burst_reports()] == [12]
    before, _ = recorder.drain()
    assert [event.mcs for event in before] == [12]
    release.set()
    late = receiver.flush(60.0)
    receiver.close()
    assert [m.message.payload for m in late] == [sent[1], sent[2], sent[4]]
    stats = receiver.stats
    assert (stats.missing_bursts, stats.sequence_gaps, stats.sequence_resyncs) == (0, 0, 0)
    reports = receiver.drain_burst_reports()
    assert sorted(report.mcs_index for report in reports) == [12, 20, 20, 20, 33]
    assert sum(report.subframes_lost for report in reports) == 0
    # The last header of the peer is the newest one, and the clocks are the feed's.
    after, locks = recorder.drain()
    assert [event.mcs for event in after] == [20, 20, 33, 20, 12]
    assert sum(event.lost for event in after) == 0
    assert recorder._last_peer_off == after[-1].off and locks == []
    assert {event.mono for event in after} == {before[0].mono}


@pytest.mark.parametrize("workers", [1, 2])
def test_loss_is_told_at_once_while_the_long_range_is_not_heard(v6, workers, monkeypatch) -> None:
    """The detector fails, is paused, and hears again: a long burst is lost, or it is late."""

    from ofdm_link.phy import long_stream, sync_long

    now, scan, broken = [100.0], sync_long.scan, [True]

    def sometimes(samples, config):
        if broken[0]:
            raise RuntimeError("scan failed")
        return scan(samples, config)

    monkeypatch.setattr(long_stream, "monotonic", lambda: now[0])
    monkeypatch.setattr(sync_long, "scan", sometimes)
    sender = MessageTransmitter(v6)
    receiver = MessageReceiver(v6, max_sequence_gap=1024, decode_workers=workers)

    def lost_after(*rates):
        parts = [np.zeros(500)]
        for mcs in rates:
            sender.select_mcs_entry(mcs_entry(mcs))
            parts += [sender.encode_message(bytes(60))[0].samples, np.zeros(300)]
        receiver.feed(_with_tail(0.1 * np.concatenate(parts)))
        # Until the workers are done, without the flush that completes every report.
        deadline = time.monotonic() + 30.0
        reports = []
        while len(reports) < sum(not 20 <= mcs < 24 for mcs in rates):
            assert time.monotonic() < deadline
            receiver.collect()
            reports += receiver.drain_burst_reports()
        return [report.subframes_lost for report in reports]

    assert lost_after(24) == [0]
    for _ in range(long_stream.MAX_FAILURES_IN_A_ROW):
        receiver._decoder.wait_long(60.0)
        receiver.feed(np.zeros(12_000, np.complex64))
    assert receiver.decoder_snapshot().long_rx == "failed"
    assert lost_after(20, 24, 21, 24) == [1, 1]
    broken[0] = False
    now[0] += long_stream.RETRY_S
    sender.select_mcs_entry(mcs_entry(20))
    late = _with_tail(0.1 * sender.encode_message(b"late")[0].samples)
    sender.select_mcs_entry(mcs_entry(24))
    after = _with_tail(0.1 * sender.encode_message(b"after")[0].samples)
    got = [*receiver.feed(np.concatenate((late, after))), *receiver.flush(60.0)]
    assert sorted(m.message.payload for m in got) == [b"after", b"late"]
    assert [report.subframes_lost for report in receiver.drain_burst_reports()] == [0, 0]
    assert receiver.stats.missing_bursts == 2
    receiver.close()


def test_a_flush_completes_the_reports_even_if_the_detector_is_stuck(v6, monkeypatch) -> None:
    from ofdm_link.phy import sync_long

    release = threading.Event()
    monkeypatch.setattr(sync_long, "scan", lambda *_: release.wait(60.0) and [])
    sender = MessageTransmitter(v6, mcs_entry=mcs_entry(24))
    bursts = [sender.encode_message(bytes([n]) * 60)[0].samples for n in range(3)]
    receiver = MessageReceiver(v6, max_sequence_gap=1024)
    receiver.feed(_with_tail(0.1 * np.concatenate((bursts[0], np.zeros(300), bursts[2]))))
    assert [report.subframes_lost for report in receiver.drain_burst_reports()] == [0]
    receiver.flush(0.05)
    assert [report.subframes_lost for report in receiver.drain_burst_reports()] == [1]
    assert receiver.stats.missing_bursts == 1
    release.set()
    receiver.close()


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("chunk", [1024, 8192, 20_000])
def test_loss_is_the_same_in_the_stats_the_reports_and_the_events(v6, workers, chunk) -> None:
    """Long bursts right before short ones, three of them (two long, one short) not sent."""

    rates = (20, 20, 24, 24, 23, 23, 33, 33) * 4
    unsent = (9, 20, 26)
    sender = MessageTransmitter(v6)
    parts = [np.zeros(500)]
    for number, mcs in enumerate(rates):
        sender.select_mcs_entry(mcs_entry(mcs))
        samples = sender.encode_message(bytes([number]) * 100)[0].samples
        parts += [np.zeros(20 + samples.size) if number in unsent else samples, np.zeros(20)]
    stream = _with_tail(0.1 * np.concatenate(parts))
    receiver = MessageReceiver(v6, max_sequence_gap=1024, decode_workers=workers)
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    received, reports, events = 0, [], []
    for start in range(0, stream.size, chunk):
        received += len(receiver.feed(stream[start : start + chunk]))
        reports += receiver.drain_burst_reports()
        events += recorder.drain()[0]
        assert sum(r.subframes_lost for r in reports) == receiver.stats.missing_bursts
    received += len(receiver.flush(60.0))
    receiver.close()
    reports += receiver.drain_burst_reports()
    events += recorder.drain()[0]
    assert received == len(reports) == len(events) == len(rates) - len(unsent)
    assert receiver.stats.missing_bursts == receiver.stats.sequence_gaps == len(unsent)
    assert sum(report.subframes_lost for report in reports) == len(unsent)
    assert sum(event.lost for event in events) == len(unsent)
    # Counted at the burst that opened the gap: for 20 that may be 22, which overtakes 21.
    after_gap = {event.seq for event in events if event.lost}
    assert after_gap in ({10, 21, 27}, {10, 22, 27})


def test_reports_do_not_wait_for_long_range_bursts_of_a_peer_without_the_new_format(v6) -> None:
    sender = MessageTransmitter(v6, mcs_entry=mcs_entry(12))
    bursts = [sender.encode_message(bytes([n]) * 60)[0].samples for n in range(3)]
    receiver = MessageReceiver(v6, max_sequence_gap=1024)
    gap = np.zeros(300)
    receiver.feed((0.1 * np.concatenate((gap, bursts[0], gap, bursts[2], gap))).astype(
        np.complex64))
    assert [report.subframes_lost for report in receiver.drain_burst_reports()] == [0, 1]
    receiver.close()


def test_a_long_header_that_fails_is_an_event_of_its_own(v6) -> None:
    sender = MessageTransmitter(v6, mcs_entry=mcs_entry(20))
    burst = sender.encode_message(bytes(60))[0].samples.copy()
    burst[16 + 832 : 16 + 2272] = 0.0
    receiver = MessageReceiver(v6)
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    receiver.feed(_with_tail(0.1 * np.concatenate((np.zeros(500), burst))))
    receiver.flush(60.0)
    receiver.close()
    (event,), _ = recorder.drain()
    assert (event.hdr, event.pl, event.kind, event.mcs) == ("fail", None, None, None)
    assert event.v6 == {"fmt": "v6", "pre": "long"} and event.snr_db > 10.0


@pytest.fixture(scope="module")
def mixed(v6):
    return v5_stream(v6, seed=11, bursts=18, mcs_indices=(12, 33, 8, 24, 17, 46), snr_db=27.0)


@pytest.mark.parametrize("workers", [1, 2])
def test_old_and_new_bursts_are_all_delivered(v6, mixed, workers) -> None:
    stream, payloads = mixed
    assert deliver(v6, stream, workers=workers) == payloads


def test_receiving_does_not_need_the_switch(mixed) -> None:
    stream, payloads = mixed
    assert deliver(profile(MEASUREMENT), stream, chunk=9001) == payloads


def _damaged_burst(v6):
    """Four 600-byte packets in four blocks, the second block hit."""

    transmitter = MessageTransmitter(v6, mcs_entry=mcs_entry(36))
    rng = np.random.default_rng(2)
    pieces = [transmitter.encode_message(rng.bytes(600))[0].datagrams[0] for _ in range(4)]
    burst = transmitter.encode_datagrams(pieces)
    assert burst.block_count == 4
    samples = np.concatenate((np.zeros(500), burst.samples, np.zeros(2000))).astype(np.complex64)
    samples += (0.003 * (rng.normal(size=(samples.size, 2)) @ [1, 1j])).astype(np.complex64)
    middle = 500 + 560 + int((burst.sample_count - 560) * 0.375)
    samples[middle - 450 : middle + 450] = 0.9
    return 0.15 * samples, burst  # below the clipping level


def test_a_bad_block_costs_its_own_packets_only(v6) -> None:
    samples, burst = _damaged_burst(v6)
    receiver = MessageReceiver(v6)
    received = [*receiver.feed(samples), *receiver.flush(10.0)]
    receiver.close()
    first = burst.sequences[0]
    assert [message.sequence - first for message in received] == [0, 2, 3]
    (report,) = receiver.drain_burst_reports()
    assert (report.subframes_ok, report.fcs_ok) == (3, False)
    assert report.sinr_data_db is not None and report.clipped is False


def test_events_describe_new_bursts_and_leave_old_lines_alone(v6, tmp_path) -> None:
    stream, _ = v5_stream(v6, bursts=4, mcs_indices=(12, 33), snr_db=27.0)
    receiver = MessageReceiver(v6)
    recorder = BurstEventRecorder(v6.sample_rate)
    receiver.enable_burst_events(recorder)
    receiver.feed(stream)
    receiver.flush(10.0)
    receiver.close()
    events, _ = recorder.drain()
    path = tmp_path / "events.jsonl"
    writer = EventLogWriter(str(path), node_id=1, sample_rate=v6.sample_rate)
    writer.start({})
    writer.on_event("bursts", {"seq": 0, "events": [tuple(event) for event in events]})
    writer.stop()
    assert writer.write_errors == 0
    rows = list(read_events(str(path)))
    assert rows[0]["burst_fields"] == list(BURST_FIELDS)
    assert rows[0]["v6_fields"] == list(V6_FIELDS)
    old, new, *_ = [row for row in rows if row["k"] == "burst"]
    assert old["mcs"] == 12 and not set(V6_FIELDS) & set(old)
    assert new["mcs"] == 33
    assert {key: new[key] for key in V6_FIELDS[:-1]} == {
        "fmt": "v6", "pre": "short", "bid": 0, "try": 1, "orig_bid": None,
        "blk_n": 1, "blk_ok": 1, "blk_comb": 0, "mid": 64,
    }
    assert new["sinr_db"] == pytest.approx(new["snr_db"], abs=3.0)
    json.dumps(new)


def test_a_node_switches_formats_while_packets_keep_coming(v6) -> None:
    """The transmit worker with a node's controller as in node_engine, in this process."""

    sender = MessageTransmitter(v6, mcs_entry=mcs_entry(12), seed_range=(1, 63))
    context = LaContext((mcs_entry(12), mcs_entry(33)), {12: 14.0, 33: 13.0}, 12,
                        float(v6.sample_rate), 1, v6_tx=True)
    controller = LinkController(
        node_id=1, peer_id=2, la=FixedMcs(context),
        reporter=DefaultReporter(ReporterContext(1, 2)), ladder=context.ladder,
        control_entry=mcs_entry(24), sample_rate=float(v6.sample_rate),
        robust_mcs=24, v6_tx=True,
    )
    bridge, sink = _Bridge(), _RecordingSink()
    worker = TransmitWorker(sender, bridge, aggregation=LIMITS, policy=controller)
    rng = np.random.default_rng(4)
    messages = [number.to_bytes(4, "big") + rng.bytes(int(rng.integers(0, 1500)))
                for number in range(240)]
    worker.start()
    try:
        worker.attach(sink)
        for number, message in enumerate(messages):
            if number % 30 == 0:
                controller.set_fixed(mcs_entry((12, 33)[number // 30 % 2]))
            assert worker.submit("test", message)
            time.sleep(0.001)
        assert _wait_for(
            lambda: sum(r.message_count for r in bridge.sent.values) == len(messages)
        ), bridge.failed.values
    finally:
        worker.stop()
    assert bridge.failed.values == [] and worker.policy_errors == 0
    assert {record.mcs_index for record in bridge.sent.values if not record.control_only} == {
        12, 33}
    quiet = np.zeros(300, dtype=np.complex64)
    stream = np.concatenate([part for burst in sink.bursts for part in (quiet, burst)] + [quiet])
    scale = 0.7 / float(np.max(np.abs(stream)))
    noise = rng.normal(scale=0.003, size=(stream.size, 2)) @ [1.0, 1j]
    receiver = MessageReceiver(v6)
    received = [*receiver.feed((scale * stream + noise).astype(np.complex64)),
                *receiver.flush(20.0)]
    receiver.close()
    assert [item.message.payload for item in received] == messages
    stats = receiver.stats
    assert stats.sequence_gaps == 0 and stats.psdus_fcs_failed == 0
