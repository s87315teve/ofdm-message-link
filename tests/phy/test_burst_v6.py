"""The new air format through the existing streaming receiver."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from ofdm_link.phy import burst_v6
from ofdm_link.phy.burst import BurstConfig, BurstDecodeError
from ofdm_link.phy.burst_v5 import encode_burst_v5
from ofdm_link.phy.burst_v6 import (
    DecodedBlocksBurst,
    encode_burst_v6,
    plan_received,
    read_v6_header,
)
from ofdm_link.phy.header_v6 import V6Header
from ofdm_link.phy.mcs_table import mcs_entry, v6_entries
from ofdm_link.phy.streaming import StreamingBurstDecoder, decode_burst_segment

SHORT = [entry.index for entry in v6_entries() if entry.opening == "short"]
OCCUPIED = 104 / 128


def _burst(mcs: int, count: int = 3, block_bytes: int = 400, *, seed: int = 1, burst_id: int = 9):
    rng = np.random.default_rng(seed)
    blocks = [rng.bytes(block_bytes) for _ in range(count)]
    encoded = encode_burst_v6(blocks, mcs_entry(mcs), scrambler_seed=77, burst_id=burst_id)
    return tuple(blocks), encoded


def _channel(samples, snr_db: float, *, seed: int = 0, cfo: float = 0.05) -> np.ndarray:
    """AWGN at this in-band SNR and a carrier offset, in 64-point subcarriers."""

    rng = np.random.default_rng(seed)
    scale = np.sqrt(10.0 ** (-snr_db / 10.0) / OCCUPIED / 2.0) * np.sqrt(
        np.mean(np.abs(samples[np.abs(samples) > 0]) ** 2)
    )
    noise = rng.normal(scale=scale, size=(samples.size, 2))
    turned = samples * np.exp(2j * np.pi * cfo / 64 * np.arange(samples.size))
    return (turned + noise[:, 0] + 1j * noise[:, 1]).astype(np.complex64)


def _padded(*bursts, gap: int = 400) -> np.ndarray:
    pieces = [np.zeros(gap, dtype=np.complex64)]
    for burst in bursts:
        pieces += [np.asarray(burst.samples), np.zeros(gap, dtype=np.complex64)]
    return np.concatenate(pieces)


@pytest.mark.parametrize("mcs", SHORT)
def test_every_rate_comes_back_in_one_chunk_in_small_chunks_and_from_a_segment(mcs) -> None:
    blocks, burst = _burst(mcs)
    stream = _channel(_padded(burst), 28.0, seed=mcs)
    whole = StreamingBurstDecoder()
    (received,) = whole.feed(stream)
    assert isinstance(received, DecodedBlocksBurst)
    assert received.blocks == blocks and received.fcs_ok and received.mcs_index == mcs
    assert received.header == burst.header
    assert received.burst_end - received.burst_start == burst.plan.sample_count
    assert received.diagnostics.sinr_data_db == pytest.approx(28.0, abs=2.0)
    assert whole.snapshot().bursts_v6 == 1 and whole.snapshot().v6_blocks_ok == 3

    chunked = StreamingBurstDecoder()
    out = [b for i in range(0, stream.size, 777) for b in chunked.feed(stream[i : i + 777])]
    assert [b.blocks for b in out] == [blocks]

    (segment,) = StreamingBurstDecoder().feed_segments(stream)
    assert decode_burst_segment(segment, BurstConfig()).blocks == blocks


def test_old_and_new_bursts_interleave() -> None:
    rng = np.random.default_rng(3)
    bodies, bursts = [], []
    for i, mcs in enumerate((12, 33, 8, 24, 17, 46, 33, 12)):
        if mcs < 20:
            body = rng.bytes(500)
            bodies.append(body)
            bursts.append(encode_burst_v5(body, mcs_entry(mcs), scrambler_seed=5))
        else:
            blocks, burst = _burst(mcs, seed=i, burst_id=i)
            bodies.append(blocks)
            bursts.append(burst)
    decoder = StreamingBurstDecoder()
    out = decoder.feed(_channel(_padded(*bursts, gap=250), 30.0))
    assert [getattr(b, "blocks", None) or b.body for b in out] == bodies
    snapshot = decoder.snapshot()
    assert (snapshot.bursts_v5, snapshot.bursts_v6) == (4, 4)


def test_only_the_hit_block_is_lost() -> None:
    blocks, burst = _burst(36, count=6, block_bytes=943)
    stream = _channel(_padded(burst), 28.0)
    layout = burst.plan.layout
    # An interferer over the middle of the third block, for a third of it: 1000 samples
    # are not enough, the symbols they hit count for little (payload_ofdm, hit symbols).
    middle = 400 + burst.plan.opening_samples + int(layout.sample_count * 2.5 / 6)
    rng = np.random.default_rng(5)
    stream[middle - 800 : middle + 800] += 3 * (rng.normal(size=1600) + 1j * rng.normal(size=1600))
    decoder = StreamingBurstDecoder()
    (received,) = decoder.feed(stream)
    assert received.blocks[2] is None
    assert [i for i in range(6) if received.blocks[i] == blocks[i]] == [0, 1, 3, 4, 5]
    assert not received.fcs_ok and received.blocks_ok == 5
    snapshot = decoder.snapshot()
    assert (snapshot.v6_blocks_ok, snapshot.v6_blocks_failed) == (5, 1)
    assert snapshot.crc_failures == snapshot.psdu_fcs_failures == 1
    assert snapshot.valid_decoded_bursts == 0


@pytest.mark.parametrize("count", [1, 6])
def test_a_phase_jump_in_the_long_training_symbols_costs_nothing(count: int, monkeypatch) -> None:
    """This node's own signal going on or off there makes the frequency offset 0.05 subcarriers wrong."""

    blocks, burst = _burst(46, count=count, block_bytes=943)
    stream = _channel(_padded(burst), 26.0)
    stream[400 + 256 : 400 + 356] *= np.exp(0.4j)  # from the middle of the pair on
    (received,) = StreamingBurstDecoder().feed(stream)
    assert received.blocks == blocks
    assert received.diagnostics.acquisition.normalized_cfo == pytest.approx(0.05, abs=0.002)
    # Without the second reception every block is lost: the test does hit what it means to hit.
    monkeypatch.setattr("ofdm_link.phy.burst_v6._CFO_SHARE", np.inf)
    (received,) = StreamingBurstDecoder().feed(stream)
    assert received.blocks == (None,) * count
    assert received.diagnostics.acquisition.normalized_cfo > 0.09


@pytest.mark.parametrize(("mcs", "count"), [(42, 2), (44, 1), (46, 1), (46, 8)])
def test_a_transmitter_that_is_still_reaching_its_level_costs_nothing(mcs, count, monkeypatch) -> None:
    """A B210 that starts to transmit: 40 % too low at first, settling with 110 us (2026-12-27)."""

    blocks, burst = _burst(mcs, count=count, block_bytes=900)
    stream = _padded(burst)
    stream[400 : 400 + burst.sample_count] *= 1 - 0.4 * np.exp(-np.arange(burst.sample_count) / 1100)
    stream = _channel(stream, 24.0)
    (received,) = StreamingBurstDecoder().feed(stream)
    assert received.blocks == blocks
    assert received.diagnostics.sinr_data_db > 18.0
    # Without the common gain the first block is lost: the rise is as strong as it has to be.
    monkeypatch.setattr(
        "ofdm_link.phy.payload_channel._common_gain", lambda energy, *_: (np.ones(energy.size), 0.0)
    )
    (received,) = StreamingBurstDecoder().feed(stream)
    assert None in received.blocks


def test_the_better_of_the_two_receptions_is_kept(monkeypatch) -> None:
    """The first one is right, but its pilots are made to report an offset that is not there."""

    receive_payload = burst_v6._receive_payload
    seen = []

    def misled(*args):
        payload = receive_payload(*args)
        seen.append(payload.sinr_data_db)
        return replace(payload, residual_cfo=0.05 / 64) if len(seen) == 1 else payload

    monkeypatch.setattr(burst_v6, "_receive_payload", misled)
    blocks, burst = _burst(46, count=6, block_bytes=943)
    (received,) = StreamingBurstDecoder().feed(_channel(_padded(burst), 26.0))
    assert len(seen) == 2 and seen[1] < seen[0] - 5.0
    assert received.blocks == blocks
    assert received.diagnostics.acquisition.normalized_cfo == pytest.approx(0.05, abs=0.002)


@pytest.mark.parametrize(("mcs", "snr_db"), [(24, 6.0), (36, 14.0), (46, 26.0)])
def test_a_burst_that_was_not_hit_is_received_once(mcs: int, snr_db: float, monkeypatch) -> None:
    def never(*_args):
        raise AssertionError("received again")

    monkeypatch.setattr("ofdm_link.phy.burst_v6._receive_again", never)
    for count in (1, 4):
        blocks, burst = _burst(mcs, count=count, block_bytes=907)
        (received,) = StreamingBurstDecoder().feed(_channel(_padded(burst), snr_db, seed=count))
        assert received.blocks == blocks


def test_noise_weak_bursts_and_cut_ones_never_raise() -> None:
    rng = np.random.default_rng(8)
    decoder = StreamingBurstDecoder()
    noise = (rng.normal(size=200_000) + 1j * rng.normal(size=200_000)).astype(np.complex64)
    assert decoder.feed(0.05 * noise) == ()
    for snr_db in (-3.0, 0.0, 2.0, 4.0, 6.0):  # around and under MCS 42's need
        _, burst = _burst(42, seed=int(snr_db + 9))
        for received in decoder.feed(_channel(_padded(burst), snr_db, seed=3)):
            assert all(block is None for block in received.blocks) or received.blocks_ok
    blocks, burst = _burst(24)
    cut = burst.samples[: burst.samples.size // 2]
    after = _padded(burst, gap=burst.samples.size)  # the cut one is waited for to its end
    out = decoder.feed(_channel(np.concatenate((cut, after)), 25.0))
    assert out and out[-1].blocks == blocks


def test_a_receiver_says_what_it_does_not_support() -> None:
    fields = dict(block_count=1, block_bytes=300, scrambler_seed=1, burst_id=0)
    for header, message in (
        (V6Header(33, has_sig2=True, **fields), "SIG2"),
        (V6Header(21, **fields), "mcs_index 21"),
        (V6Header(25, **fields), "mcs_index 25"),
        (V6Header(24, 32, 1053, 1, 0), "exceeds"),
    ):
        with pytest.raises(BurstDecodeError, match=message):
            plan_received(read_v6_header(header.to_body()))


def test_a_burst_brings_a_sample_of_its_constellation() -> None:
    _, burst = _burst(33, count=6)
    (received,) = StreamingBurstDecoder().feed(_channel(_padded(burst), 30.0))
    symbols = received.payload_symbols
    assert 256 < symbols.size <= 512
    levels = np.array([-3, -1, 1, 3]) / np.sqrt(10.0)
    for part in (symbols.real, symbols.imag):
        assert np.max(np.min(np.abs(part[:, None] - levels), axis=1)) < 0.2


def test_the_opening_is_the_old_one() -> None:
    """Same STF and LTF samples as a v5 burst, so one detector serves both formats."""

    _, new = _burst(33)
    old = encode_burst_v5(bytes(300), mcs_entry(12), scrambler_seed=5)
    np.testing.assert_array_equal(new.samples[:320], old.samples[:320])


def test_the_waveform_is_fixed() -> None:
    """A change here means two versions of the program no longer understand each other.

    The waveform's products with four fixed random sign sequences: every sample
    counts, and the last bits of a float do not.
    """

    for mcs, (sample_count, expected) in FIXED.items():
        _, burst = _burst(mcs)
        assert burst.sample_count == sample_count
        signs = np.random.default_rng(1234).integers(0, 2, (4, sample_count)) * 2 - 1
        got = signs @ np.asarray(burst.samples, dtype=np.complex128)
        np.testing.assert_allclose(got, expected, atol=1e-2, err_msg=f"MCS {mcs}")


FIXED = {
    24: (25040, [15.640-22.728j, 201.531+157.104j, 1.776+108.996j, -103.850+121.575j]),
    33: (8192, [71.027-23.379j, 24.572-23.100j, 31.443+38.697j, 75.621-7.545j]),
    46: (3440, [-12.164+39.701j, 13.809-63.594j, 33.403+31.720j, -30.482-2.091j]),
}
