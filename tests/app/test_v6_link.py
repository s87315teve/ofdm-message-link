"""The new air format through the message link: packing, sending, receiving, reporting."""

from __future__ import annotations

import json

import numpy as np
import pytest
from stream_fixtures import MEASUREMENT, deliver, profile, v5_stream

from ofdm_link.phy.ampdu import pack_blocks, subframe_length, unpack_blocks
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_message_link.aggregation import AggregationLimits, block_layouts, plan_blocks
from ofdm_message_link.burst_events import (
    BURST_FIELDS,
    V6_FIELDS,
    BurstEventRecorder,
    EventLogWriter,
    read_events,
)
from ofdm_message_link.link import (
    FRAME_OVERHEAD_BYTES,
    MessageReceiver,
    MessageTransmitter,
)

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
            assert unpack_blocks(blocks).mpdus == tuple(mpdus)
            # A lost block costs exactly its own packets.
            first = layout.counts[0]
            assert unpack_blocks((None, *blocks[1:])).mpdus == tuple(mpdus[first:])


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


def test_the_slow_rates_say_they_are_not_supported_yet(v6) -> None:
    transmitter = MessageTransmitter(v6)
    for mcs in (20, 21, 22, 23):
        with pytest.raises(ValueError, match="long-range opening, which is not supported yet"):
            transmitter.select_mcs_entry(mcs_entry(mcs))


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
    samples[middle - 150 : middle + 150] = 0.9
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
