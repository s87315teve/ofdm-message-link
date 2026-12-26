"""The two code segments of a block take turns on the air, and the receiver puts them back."""

from __future__ import annotations

import numpy as np
import pytest

from ofdm_link.phy.block_codec import BlockCodec, BlockCodePlan
from ofdm_link.phy.burst import BurstConfig
from ofdm_link.phy.burst_plan import burst_plan
from ofdm_link.phy.burst_v6 import decode_long_burst, encode_burst_v6
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_link.phy.segment_order import to_air_order, to_codec_order
from ofdm_link.phy.sync_long import LongSync

LONG = [20, 21, 22, 23]
CODEC = BlockCodec()


def test_the_order_is_the_one_written_down() -> None:
    """Five symbols of two bits, then four: a b | c d e -> a c b d e, and f g | h i -> f h g i."""

    plan = BlockCodePlan(943, 2, 2, (10, 8))
    air = [0, 1, 4, 5, 2, 3, 6, 7, 8, 9, 10, 11, 14, 15, 12, 13, 16, 17]
    assert to_air_order(np.arange(18), plan).tolist() == air
    assert to_codec_order(np.array(air), plan).tolist() == list(range(18))

    sixteen_qam = BlockCodePlan(943, 2, 4, (12,))  # a | b c -> a b c, already in turns
    assert to_air_order(np.arange(12), sixteen_qam).tolist() == list(range(12))
    sixteen_qam = BlockCodePlan(943, 2, 4, (16,))
    assert to_air_order(np.arange(16), sixteen_qam).tolist() == [
        0, 1, 2, 3, 8, 9, 10, 11, 4, 5, 6, 7, 12, 13, 14, 15]


@pytest.mark.parametrize("mcs", LONG)
def test_only_blocks_of_two_segments_are_moved(mcs) -> None:
    for block_bytes, moved in ((15, False), (478, False), (479, True), (951, True),
                               (952, False), (1053, False)):
        plan = burst_plan(mcs, block_bytes, 1, 32).codes
        values = np.arange(sum(plan.output_bits))
        assert (plan.segments == 2) is moved
        assert np.array_equal(to_air_order(values, plan), values) is not moved
        assert np.array_equal(to_codec_order(values, plan), values) is not moved


def _plans():
    for mcs in LONG:
        for block_bytes in (478, 479, 700, 943, 951, 952):
            for count in (1, 2, 3):
                yield burst_plan(mcs, block_bytes, count, 32).codes
    # Sent first at a low rate and again at a higher one: still base graph 2 and two segments.
    for mcs in (24, 29, 33, 36, 39, 46):
        for block_bytes in (479, 943, 951):
            for count in (1, 2, 5):
                yield burst_plan(mcs, block_bytes, count, 64, base_graph=2).codes


def test_there_and_back_is_the_same_and_no_symbol_leaves_its_block() -> None:
    odd = 0
    for plan in _plans():
        values = np.arange(sum(plan.output_bits), dtype=np.float32)
        air = to_air_order(values, plan)
        np.testing.assert_array_equal(to_codec_order(air, plan), values)
        assert air.dtype == values.dtype
        first = 0
        for bits in plan.output_bits:
            sent = air[first : first + bits]
            np.testing.assert_array_equal(np.sort(sent), values[first : first + bits])
            symbols = sent.reshape(-1, plan.bits_per_symbol)
            assert np.all(np.diff(symbols, axis=1) == 1)  # a symbol's bits stay together
            odd += plan.segments == 2 and len(symbols) % 2
            first += bits
    assert odd


@pytest.mark.parametrize("symbols", [16_000, 16_001])
def test_the_places_are_those_of_the_codecs_segments(symbols) -> None:
    """Without the symbols at one segment's places the codec has nothing of that segment."""

    plan = BlockCodePlan(943, 2, 2, (2 * symbols,))
    block = np.random.default_rng(1).bytes(943)
    air = to_air_order(CODEC.encode([block], plan), plan)
    half, size = symbols // 2, plan.soft_value_count // 2
    for segment in (0, 1):
        llrs = (4.0 - 8.0 * air).astype(np.float32).reshape(-1, 2)
        llrs[segment : 2 * half : 2] = 0.0
        if segment:
            llrs[2 * half :] = 0.0
        (result,) = CODEC.decode(to_codec_order(llrs.reshape(-1), plan), plan)
        assert not result.ok
        parts = result.llr[:size], result.llr[size:]
        assert not np.any(parts[segment]) and np.any(parts[1 - segment])


def test_a_wrong_number_of_values_is_an_error() -> None:
    plan = BlockCodePlan(943, 2, 2, (10,))
    for size in (8, 12):
        with pytest.raises(ValueError, match="5 symbols"):
            to_codec_order(np.zeros(size), plan)


@pytest.mark.parametrize(("mcs", "second_level"), [(24, 1.0), (33, 1.7), (39, 1.8)])
def test_a_retransmission_at_a_higher_rate_combines_with_the_first(mcs, second_level) -> None:
    """The burst has no SIG2 yet, so this is order and codec: two receptions that fail alone."""

    rng = np.random.default_rng(mcs)
    blocks = [rng.bytes(943), rng.bytes(943)]
    soft = []
    # The levels are the LLRs' mean: too low for either alone, enough together.
    for plan, level in ((burst_plan(20, 943, 2, 32).codes, 0.22),
                        (burst_plan(mcs, 943, 2, 64, base_graph=2).codes, second_level)):
        assert plan.segments == 2
        air = to_air_order(CODEC.encode(blocks, plan), plan)
        clean = CODEC.decode(to_codec_order(np.float32(8.0 - 16.0 * air), plan), plan)
        assert [result.data for result in clean] == blocks and all(r.ok for r in clean)
        # LLRs of a bit in Gaussian noise: their variance is twice their mean.
        noisy = level * (1.0 - 2.0 * air) + np.sqrt(2 * level) * rng.standard_normal(air.size)
        results = CODEC.decode(to_codec_order(np.float32(noisy), plan), plan)
        assert not any(result.ok for result in results)
        soft.append([result.llr for result in results])
    for block, first, second in zip(blocks, *soft, strict=True):
        result = CODEC.decode_soft(BlockCodec.combine(first, second), plan)
        assert result.ok and result.data == block


def _received(samples, snr_db: float, loud=slice(0, 0)) -> np.ndarray:
    """Preamble SNR ``snr_db``; 14 dB more noise over the ``loud`` samples of the burst."""

    rng = np.random.default_rng(3)
    x = np.concatenate((np.zeros(1200), samples, np.zeros(1800)))
    scale = np.full(x.size, np.sqrt(52 / 64 / 10 ** (snr_db / 10) / 2))
    scale[1200 + loud.start : 1200 + loud.stop] *= 10 ** (14 / 20)
    x = x * np.exp(2j * np.pi * 0.147 / 64 * np.arange(x.size))
    return (0.05 * (x + scale * (rng.normal(size=(x.size, 2)) @ (1, 1j)))).astype(np.complex64)


def _decoded(values):
    sync = LongSync()
    (candidate,) = sync.feed(values) + sync.flush()
    return decode_long_burst(values, candidate, BurstConfig()).blocks


@pytest.mark.parametrize(("mcs", "count", "block_bytes"),
                         [(20, 1, 479), (21, 1, 951), (22, 2, 943), (23, 3, 700)])
def test_bursts_come_back(mcs, count, block_bytes) -> None:
    rng = np.random.default_rng(mcs)
    blocks = tuple(rng.bytes(block_bytes) for _ in range(count))
    burst = encode_burst_v6(blocks, mcs_entry(mcs), scrambler_seed=77, burst_id=9)
    assert burst.plan.codes.segments == 2
    assert _decoded(_received(burst.samples, 3.0)) == blocks


def test_a_millisecond_of_noise_is_shared_by_both_segments() -> None:
    """Over most of the first or the last half of the burst it used to lose the block."""

    blocks = (np.random.default_rng(4).bytes(943),)
    burst = encode_burst_v6(blocks, mcs_entry(23), scrambler_seed=77, burst_id=9)
    start = burst.plan.opening_samples
    for begin in (start + 1000, burst.sample_count - 11_000):
        values = _received(burst.samples, 6.0, slice(begin, begin + 10_000))
        assert _decoded(values) == blocks


def test_the_waveform_is_fixed() -> None:
    """As in test_burst_v6: a change here means a new air format."""

    for (mcs, count), (sample_count, expected) in FIXED.items():
        rng = np.random.default_rng(1)
        blocks = [rng.bytes(943) for _ in range(count)]
        burst = encode_burst_v6(blocks, mcs_entry(mcs), scrambler_seed=77, burst_id=9)
        assert burst.sample_count == sample_count
        signs = np.random.default_rng(1234).integers(0, 2, (4, sample_count)) * 2 - 1
        got = signs @ np.asarray(burst.samples, dtype=np.complex128)
        np.testing.assert_allclose(got, expected, atol=1e-2, err_msg=f"MCS {mcs}")


FIXED = {
    (20, 1): (52528, [66.906-2.711j, -21.305+305.691j, -49.099-38.675j, -31.277+225.779j]),
    (22, 2): (64768, [-230.377-45.234j, 65.362+237.253j, -135.458-86.347j, -2.157-74.623j]),
}
