"""BurstPlan against the waveform it describes, and the numbers of the format's tables."""

from __future__ import annotations

import math

import numpy as np
import pytest

from ofdm_link.phy.burst import BurstConfig, V6Config
from ofdm_link.phy.burst_plan import (
    MAX_BURST_SAMPLES,
    block_output_bits,
    burst_plan,
    plan_for_header,
)
from ofdm_link.phy.burst_v6 import encode_burst_v6
from ofdm_link.phy.header_v6 import V6Header, V6Sig2
from ofdm_link.phy.mcs_table import mcs_entry, v6_entries
from ofdm_link.phy.opening import UnsupportedOpeningError, opening_for

LONG = [20, 21, 22, 23]
SHORT = [entry.index for entry in v6_entries() if entry.index not in LONG]


@pytest.mark.parametrize("mcs", SHORT)
def test_the_plan_is_the_waveform(mcs: int) -> None:
    """Every rate, short / middle / long blocks, one and several, with and without midambles."""

    entry = mcs_entry(mcs)
    rng = np.random.default_rng(mcs)
    for block_bytes in (15, 60, 300, 943, 1053):
        for block_count in (1, 2, 7):
            for interval in (0, 32, 64, 128):
                config = BurstConfig(v6=V6Config(midamble_symbols=interval))
                plan = burst_plan(mcs, block_bytes, block_count, interval)
                if plan.sample_count > MAX_BURST_SAMPLES:
                    assert block_count == 7 and mcs < 29
                    continue
                burst = encode_burst_v6(
                    [rng.bytes(block_bytes)] * block_count, entry, config,
                    scrambler_seed=1, burst_id=0,
                )
                assert burst.plan == plan
                assert burst.samples.size == plan.sample_count
                symbols = (plan.sample_count - plan.opening_samples) / 144
                assert symbols == plan.layout.symbol_count
                assert plan.opening_samples == 160 + 160 + 3 * 80
                # The nominal rate, rounded up to whole symbols and never above it.
                bits = block_count * plan.codes.total_info_bits
                needed = bits / (float(entry.rate) * entry.bits_per_symbol * 96)
                assert plan.layout.data_symbols == math.ceil(needed - 1e-9)
                assert sum(plan.codes.output_bits) == plan.layout.coded_bits
                assert max(plan.codes.output_bits) - min(plan.codes.output_bits) in (
                    0, entry.bits_per_symbol)
                if interval == 0:
                    assert plan.layout.midamble_count == 0


def test_a_retransmission_has_a_sig2_and_keeps_its_base_graph() -> None:
    first = burst_plan(33, 943, 4, 64)
    header = V6Header(33, 2, 943, 5, 8, has_sig2=True)
    for graph in (1, 2):
        plan = plan_for_header(header, V6Sig2(7, (1, 3), 0, 1, graph))
        assert plan.has_sig2 and plan.codes.base_graph == graph
        assert plan.opening_samples == first.opening_samples + 3 * 80
        assert sum(plan.codes.output_bits) == plan.layout.coded_bits
    with pytest.raises(ValueError):
        plan_for_header(header)


@pytest.mark.parametrize(("mcs", "milliseconds"), zip(LONG, (5.26, 4.08, 3.36, 2.64), strict=True))
def test_the_slow_rates_have_the_long_opening(mcs: int, milliseconds: float) -> None:
    """The times of a 900-byte packet in SPEC v6.1 3.1, with midambles every 32 symbols."""

    entry = mcs_entry(mcs)
    assert entry.opening == "long"
    plan = burst_plan(mcs, 943, 1, 32)
    assert plan.opening == "long" and plan.opening_samples == 832 + 18 * 80
    assert plan.layout.first_pilot_index == 18
    assert sum(plan.codes.output_bits) == plan.layout.coded_bits
    assert plan.sample_count / 10e6 * 1e3 == pytest.approx(milliseconds, abs=0.03)


def test_an_opening_that_does_not_exist_is_named() -> None:
    with pytest.raises(UnsupportedOpeningError, match="'wide'"):
        opening_for("wide")


def test_the_symbols_are_shared_out_with_the_longer_blocks_last() -> None:
    assert block_output_bits(10, 7, 6) == (137 * 6,) * 6 + (138 * 6,)
    assert block_output_bits(1, 1, 2) == (192,)


def test_a_900_byte_packet_at_the_slowest_short_rate() -> None:
    """About 2 ms at 10 MS/s, the number the format was chosen with."""

    assert burst_plan(24, 943, 1, 64).sample_count / 10e6 == pytest.approx(2.0e-3, rel=0.05)
