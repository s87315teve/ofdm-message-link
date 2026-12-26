"""LDPC block codec against stored vectors of OCUDU and Sionna, and its soft-value contract.

The vectors come from experiments/ldpc_block_codec/vectors.py, which needs those two;
this file does not.
"""

from __future__ import annotations

import csv
import hashlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest

from ofdm_link.phy.block_codec import (
    LIFTING_SIZES,
    SOFT_VALUE_LIMIT,
    SOFT_VALUE_STEP,
    BlockCodec,
    BlockCodecError,
    BlockCodePlan,
    select_base_graph,
)
from ofdm_link.phy.codec import MCS, map_symbols
from ofdm_link.phy.label_order import mapper_to_nr, nr_to_mapper

VECTORS = Path(__file__).with_name("ldpc_vectors.csv")
CODEC = BlockCodec()


def vector_rows() -> Iterator[tuple[dict[str, str], BlockCodePlan, bytes]]:
    with VECTORS.open(newline="") as file:
        for row in csv.DictReader(file):
            size, graph, qm, output_bits, rv = (
                int(row[name])
                for name in ("block_bytes", "base_graph", "bits_per_symbol", "output_bits", "rv")
            )
            name = f"{size} {graph} {qm} {output_bits} {rv}"
            block = hashlib.shake_256(name.encode()).digest(size)
            yield row, BlockCodePlan(size, graph, qm, (output_bits,)), block


def random_blocks(plan: BlockCodePlan, seed: int = 0) -> list[bytes]:
    rng = np.random.default_rng(seed)
    return [rng.bytes(plan.block_bytes) for _ in plan.output_bits]


def awgn_llrs(bits: np.ndarray, snr_db: float, seed: int) -> np.ndarray:
    """LLRs of BPSK-like bits at ``snr_db`` per bit; exact, natural log."""

    sigma = 10 ** (-snr_db / 20)
    received = 1.0 - 2.0 * bits + np.random.default_rng(seed).normal(0.0, sigma, bits.size)
    return (2.0 * received / sigma**2).astype(np.float32)


@pytest.mark.parametrize("reference", ["ocudu", "sionna"])
def test_encoder_matches_the_reference_vectors(reference: str) -> None:
    compared = 0
    for row, plan, block in vector_rows():
        if row[reference]:
            bits = CODEC.encode([block], plan, int(row["rv"]))
            assert hashlib.sha256(bits.tobytes()).hexdigest()[:16] == row[reference], row
            compared += 1
    if not compared:
        pytest.skip(f"the vectors of {reference} are not generated yet")


def test_clean_vectors_decode_at_every_size_rate_and_rv() -> None:
    for row, plan, block in vector_rows():
        rv = int(row["rv"])
        bits = CODEC.encode([block], plan, rv)
        (result,) = CODEC.decode(8.0 - 16.0 * bits, plan, rv)
        # rv 1 and 2 at high rates miss too many systematic bits to decode alone, in any receiver.
        if rv in (0, 3) or result.ok:
            assert (result.ok, result.data, result.llr) == (True, block, None), row


@pytest.mark.parametrize(
    ("block_bytes", "rate", "graph"),
    [
        (36, 873, 2),  # 288 bits
        (37, 873, 1),  # 296
        (37, 679, 2),
        (478, 679, 2),  # 3824 bits, 679/1024 = 0.663
        (478, 772, 1),
        (479, 308, 1),
        (479, 120, 1),  # NR: graph 2 in two code blocks
    ],
)
def test_base_graph_follows_the_specification(block_bytes: int, rate: int, graph: int) -> None:
    assert select_base_graph(block_bytes, rate / 1024) == graph


def test_crc_and_lifting_size_follow_the_specification() -> None:
    assert len(LIFTING_SIZES) == 51
    plan = BlockCodePlan.for_rate(900, 308 / 1024, 2, (24_000,))
    assert (plan.crc_bits, plan.base_graph, plan.lifting_size) == (24, 1, 352)
    assert BlockCodePlan(478, 2, 2, (2,)).crc_bits == 16
    assert BlockCodePlan(1053, 1, 2, (2,)).lifting_size == 384


def test_blocks_of_a_burst_are_independent() -> None:
    plan = BlockCodePlan.for_rate(300, 526 / 1024, 4, (4720, 4724, 4728))
    blocks = random_blocks(plan)
    llrs = 8.0 - 16.0 * CODEC.encode(blocks, plan)
    llrs[4720 : 4720 + 4724] = 0.0

    results = CODEC.decode(llrs, plan)

    assert [result.ok for result in results] == [True, False, True]
    assert (results[0].data, results[2].data) == (blocks[0], blocks[2])
    assert results[1].llr is not None and not results[1].llr.any()


def test_a_wrong_block_is_a_result_not_an_error() -> None:
    plan = BlockCodePlan.for_rate(100, 526 / 1024, 2, (1600,))
    noise = np.random.default_rng(3).normal(0.0, 2.0, 1600)

    (result,) = CODEC.decode(noise, plan)

    assert not result.ok and len(result.data) == 100
    assert result.iterations == CODEC.max_iterations
    assert result.llr is not None and result.llr.shape == (plan.soft_value_count,)


def test_soft_values_are_llrs_in_fixed_steps_whatever_the_burst_level() -> None:
    # A weak burst stays weak: a soft value is the LLR of its bit in steps, not rescaled.
    plan = BlockCodePlan(100, 2, 2, (1000,))
    bits = CODEC.encode(random_blocks(plan), plan)
    for level in (0.4, 2.0, 100.0):
        flipped = np.where(np.arange(bits.size) % 2, bits, 1 - bits)  # undecodable
        (result,) = CODEC.decode(level * (1.0 - 2.0 * flipped), plan)
        assert result.llr is not None
        received = np.abs(result.llr[result.llr != 0].astype(int))
        expected = min(round(level / SOFT_VALUE_STEP), SOFT_VALUE_LIMIT)
        assert received.size == bits.size and set(received) == {expected}


def test_repeated_bits_add_up() -> None:
    plan = BlockCodePlan(20, 2, 2, (4000,))  # several times round the circular buffer
    bits = CODEC.encode(random_blocks(plan), plan)
    assert plan.output_bits[0] > 2 * plan.soft_value_count
    flipped = np.where(np.arange(bits.size) < 2000, bits, 1 - bits)  # undecodable
    (result,) = CODEC.decode(0.4 * (1.0 - 2.0 * flipped), plan)
    assert result.llr is not None
    assert np.abs(result.llr).max() > round(0.4 / SOFT_VALUE_STEP)


@pytest.mark.parametrize("second_rv", [0, 2])
def test_two_receptions_that_fail_alone_decode_together(second_rv: int) -> None:
    plan = BlockCodePlan.for_rate(900, 526 / 1024, 2, (14_064,))
    (block,) = blocks = random_blocks(plan)
    # The 1 % threshold of this rate is near 1.5 dB per symbol, -1.5 dB per bit.
    (first,) = CODEC.decode(awgn_llrs(CODEC.encode(blocks, plan), -3.5, seed=1), plan)
    second_bits = CODEC.encode(blocks, plan, second_rv)
    (second,) = CODEC.decode(awgn_llrs(second_bits, -3.5, seed=2), plan, second_rv)
    assert not first.ok and not second.ok

    together = CODEC.decode_soft(CODEC.combine(first.llr, second.llr), plan)

    assert (together.ok, together.data) == (True, block)


def test_receptions_at_another_rate_and_modulation_combine() -> None:
    first_plan = BlockCodePlan.for_rate(300, 658 / 1024, 4, (3760,))
    graph = first_plan.base_graph
    second_plan = BlockCodePlan.for_rate(300, 308 / 1024, 2, (8000,), base_graph=graph)
    blocks = random_blocks(first_plan)
    (first,) = CODEC.decode(awgn_llrs(CODEC.encode(blocks, first_plan), -3.0, seed=1), first_plan)
    llrs = awgn_llrs(CODEC.encode(blocks, second_plan), -6.5, seed=2)
    (second,) = CODEC.decode(llrs, second_plan)
    assert not first.ok and not second.ok

    together = CODEC.decode_soft(CODEC.combine(first.llr, second.llr), second_plan)

    assert (together.ok, together.data) == (True, blocks[0])


def test_combining_saturates() -> None:
    high = np.full(4, SOFT_VALUE_LIMIT, np.int8)
    np.testing.assert_array_equal(BlockCodec.combine(high, high), high)
    np.testing.assert_array_equal(BlockCodec.combine(high, -high), np.zeros(4, np.int8))


def test_one_codec_is_safe_in_several_threads() -> None:
    sizes = (30, 200, 478, 900)
    plans = [BlockCodePlan.for_rate(size, 526 / 1024, 2, (18 * size,) * 3) for size in sizes]

    def round_trip(job: int) -> bool:
        plan = plans[job % len(plans)]
        blocks = random_blocks(plan, job)
        results = CODEC.decode(awgn_llrs(CODEC.encode(blocks, plan), 3.0, job), plan)
        return [result.data for result in results] == blocks

    with ThreadPoolExecutor(4) as pool:
        assert all(pool.map(round_trip, range(80)))


def test_what_cannot_be_encoded_is_an_error() -> None:
    plan = BlockCodePlan(10, 2, 2, (200,))
    with pytest.raises(BlockCodecError):
        BlockCodePlan(1054, 1, 2, (200,))
    with pytest.raises(BlockCodecError):
        BlockCodePlan(479, 2, 2, (200,))
    with pytest.raises(BlockCodecError):
        BlockCodePlan(10, 2, 4, (202,))
    with pytest.raises(BlockCodecError):
        CODEC.encode([bytes(11)], plan)
    with pytest.raises(ValueError, match="rv"):
        CODEC.encode([bytes(10)], plan, 4)
    with pytest.raises(ValueError, match="LLRs"):
        CODEC.decode(np.zeros(198), plan)


@pytest.mark.parametrize("mode", [MCS.QPSK, MCS.QAM16, MCS.QAM64])
def test_label_order_puts_nr_bits_on_the_same_axis_and_reliability(mode: MCS) -> None:
    qm = mode.bits_per_symbol
    labels = (np.arange(2**qm)[:, None] >> np.arange(qm - 1, -1, -1) & 1).astype(np.uint8)
    # TS 38.211 5.1.3-5.1.5, with every bit of a 16QAM or 64QAM label inverted.
    signs = 1.0 - 2.0 * (labels if mode is MCS.QPSK else 1 - labels)
    axis = signs[:, -2:]
    for level, column in enumerate(range(qm - 4, -1, -2), start=1):
        axis = signs[:, column : column + 2] * (2**level - axis)
    expected = axis @ (1, 1j) / np.sqrt({2: 2, 4: 10, 6: 42}[qm])

    reordered = nr_to_mapper(labels.ravel(), qm)
    np.testing.assert_allclose(map_symbols(reordered, mode), expected, atol=1e-6)
    np.testing.assert_array_equal(mapper_to_nr(reordered, qm), labels.ravel())
