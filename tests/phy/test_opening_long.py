"""Long-range opening and MCS 20-23 bursts, sent and received without the stream receiver."""

from __future__ import annotations

import numpy as np
import pytest
from long_reference import long_opening

from ofdm_link.phy.burst import BurstConfig, BurstDecodeError, V6Config
from ofdm_link.phy.burst_v6 import (
    decode_long_burst,
    encode_burst_v6,
    probe_long_burst,
    read_v6_header,
)
from ofdm_link.phy.header_v6 import V6Header
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_link.phy.ofdm import OfdmNumerology
from ofdm_link.phy.opening import opening_for
from ofdm_link.phy.opening_long import LONG_OPENING, measure_long_preamble, receive_long_sig
from ofdm_link.phy.streaming import link_snr_db
from ofdm_link.phy.sync_long import LongCandidate, LongSync

LONG = [20, 21, 22, 23]
SETTINGS = BurstConfig()
OCCUPIED = 52 / 64
CFO_23K = 23e3 / 156.25e3
LEAD = 1200
# Six echoes over 0.9 us, the strongest first; unit power.
MULTIPATH = np.array([0.8, 0.0, 0.4j, -0.3, 0.0, 0.2, 0.0, 0.0, 0.1j, 0.05])
MULTIPATH = MULTIPATH / np.linalg.norm(MULTIPATH)


def _blocks(count: int, size: int, seed: int = 1) -> tuple[bytes, ...]:
    rng = np.random.default_rng(seed)
    return tuple(rng.bytes(size) for _ in range(count))


def _burst(mcs: int, blocks, burst_id: int = 9):
    return encode_burst_v6(blocks, mcs_entry(mcs), scrambler_seed=77, burst_id=burst_id)


def _received(samples, snr_db: float, *, cfo=CFO_23K, taps=(1.0,), seed=0) -> np.ndarray:
    """``samples`` after LEAD samples of noise; ``snr_db`` is defined as the preamble SNR."""

    rng = np.random.default_rng(seed)
    x = np.concatenate((np.zeros(LEAD), np.convolve(samples, taps), np.zeros(1800)))
    x = x * np.exp(2j * np.pi * (cfo / 64 * np.arange(x.size) + rng.random()))
    scale = np.sqrt(OCCUPIED / 10 ** (snr_db / 10) / 2)
    noise = scale * (rng.standard_normal(x.size) + 1j * rng.standard_normal(x.size))
    return (0.05 * (x + noise)).astype(np.complex64)


def _detected(values) -> LongCandidate:
    sync = LongSync()
    (candidate,) = sync.feed(values) + sync.flush()
    return candidate


def test_the_samples_are_the_simulated_ones() -> None:
    for header in (V6Header(20, 1, 943, 1, 1023, 32), V6Header(23, 3, 15, 127, 5)):
        body = header.to_body()
        sent = LONG_OPENING.transmit((body,), SETTINGS)
        np.testing.assert_allclose(sent, long_opening(body), atol=1e-5)
        assert sent.size == LONG_OPENING.sample_count(False) == 832 + 1440
        assert np.mean(np.abs(sent) ** 2) == pytest.approx(OCCUPIED, rel=0.05)
    both = LONG_OPENING.transmit((body, 0x123456789ABC), SETTINGS)
    np.testing.assert_array_equal(both[:2272], sent)
    assert both.size == LONG_OPENING.sample_count(True) == 832 + 2 * 1440
    assert (LONG_OPENING.header_symbols(False), LONG_OPENING.header_symbols(True)) == (18, 36)
    assert opening_for("long") is LONG_OPENING


@pytest.mark.parametrize("mcs", LONG)
@pytest.mark.parametrize(("snr_db", "taps"), [(1.0, (1.0,)), (6.0, MULTIPATH)],
                         ids=["noise", "multipath"])
def test_every_rate_comes_back(mcs, snr_db, taps) -> None:
    blocks = _blocks(2, 150, seed=mcs)
    burst = _burst(mcs, blocks)
    values = _received(burst.samples, snr_db, taps=taps, seed=mcs)
    candidate = _detected(values)
    assert candidate.start == pytest.approx(LEAD, abs=1)
    received = decode_long_burst(values, candidate, SETTINGS)
    assert received.blocks == blocks and received.fcs_ok
    assert received.header == burst.header and received.header.midamble_interval == 32
    assert received.burst_end - received.burst_start == burst.plan.sample_count
    assert probe_long_burst(values, candidate, SETTINGS) == received.burst_end
    assert received.diagnostics.sinr_data_db == pytest.approx(snr_db, abs=1.0)
    assert received.diagnostics.acquisition.normalized_cfo == pytest.approx(CFO_23K, abs=2e-3)


def test_the_slowest_rate_works_below_the_short_opening() -> None:
    """At -5 dB, where the short opening is lost; the simulation reached 1 % loss at -6.4 dB."""

    blocks = _blocks(1, 943)
    burst = _burst(20, blocks)
    for seed in range(5):
        for cfo in (CFO_23K, -CFO_23K):
            values = _received(burst.samples, -5.0, cfo=cfo, seed=seed)
            assert decode_long_burst(values, _detected(values), SETTINGS).blocks == blocks


def test_the_header_holds_where_the_payload_is_already_lost() -> None:
    body = V6Header(20, 1, 943, 1, 77, 32).to_body()
    opening = LONG_OPENING.transmit((body,), SETTINGS)
    good = 0
    for seed in range(40):
        values = _received(opening, -7.0, seed=seed)
        try:
            good += receive_long_sig(values, _detected(values), SETTINGS).body == body
        except (BurstDecodeError, ValueError):
            pass
    assert good >= 39  # 0.13 % lost in the simulation


@pytest.mark.parametrize("snr_db", [-6.0, 0.0, 12.0, 25.0])
def test_the_preamble_snr_is_the_one_the_short_preamble_reports(snr_db) -> None:
    body = V6Header(21, 1, 300, 1, 0, 32).to_body()
    opening = LONG_OPENING.transmit((body,), SETTINGS)
    measured, over_header = [], []
    for seed in range(30):
        values = _received(opening, snr_db, taps=MULTIPATH if seed % 2 else (1.0,), seed=seed)
        # The true start and offset, so a missed detection does not select the good draws.
        candidate = LongCandidate(LEAD, CFO_23K, 1.0)
        snr = link_snr_db(measure_long_preamble(values, candidate), OfdmNumerology())
        measured.append(10 ** (snr / 10))
        cells = LONG_OPENING.receive(values, candidate, SETTINGS).header_cells
        over_header.append(cells.signal / cells.error * OCCUPIED)
    assert 10 * np.log10(np.mean(measured)) == pytest.approx(snr_db, abs=0.5)
    assert 10 * np.log10(np.mean(over_header)) == pytest.approx(snr_db, abs=0.5)


def test_the_header_refines_the_frequency_offset() -> None:
    body = V6Header(20, 1, 943, 1, 0, 32).to_body()
    opening = LONG_OPENING.transmit((body,), SETTINGS)
    errors = []
    for seed in range(20):
        values = _received(opening, -3.0, seed=seed)
        start = LongCandidate(LEAD, CFO_23K + 0.004, 1.0)  # 600 Hz off
        found = LONG_OPENING.receive(values, start, SETTINGS)
        errors.append(found.acquisition.cfo - CFO_23K)
        assert found.kind == "long" and found.payload_start == LEAD + 2272
        assert found.channel.training_symbols == 31
    assert np.sqrt(np.mean(np.square(errors))) < 0.0013  # 200 Hz


def test_too_few_samples_say_how_many_are_needed() -> None:
    blocks = _blocks(1, 300)
    burst = _burst(22, blocks)
    values = _received(burst.samples, 10.0)
    candidate = _detected(values)
    with pytest.raises(BurstDecodeError) as header:
        probe_long_burst(values[: LEAD + 2000], candidate, SETTINGS)
    assert header.value.required_sample_count == candidate.start + 2272
    end = candidate.start + burst.sample_count
    assert probe_long_burst(values[: LEAD + 3000], candidate, SETTINGS) == end
    with pytest.raises(BurstDecodeError) as payload:
        decode_long_burst(values[: end - 1], candidate, SETTINGS)
    assert payload.value.required_sample_count == end


def test_what_is_no_long_burst_is_refused() -> None:
    rng = np.random.default_rng(2)
    noise = (rng.standard_normal(4000) + 1j * rng.standard_normal(4000)).astype(np.complex64)
    for values in (noise, np.zeros(4000, np.complex64)):
        with pytest.raises(BurstDecodeError, match="^fixed signaling header decode failed:"):
            probe_long_burst(values, LongCandidate(100, 0.0, 0.05), SETTINGS)
    # A rate with the short opening after a long preamble, and the other way round.
    wrong = LONG_OPENING.transmit((V6Header(24, 1, 300, 1, 0).to_body(),), SETTINGS)
    with pytest.raises(BurstDecodeError, match="mcs_index 24 .* long opening"):
        probe_long_burst(_received(wrong, 20.0), LongCandidate(LEAD, CFO_23K, 1.0), SETTINGS)
    with pytest.raises(BurstDecodeError, match="mcs_index 20 .* short opening"):
        read_v6_header(V6Header(20, 1, 300, 1, 0).to_body())


def test_the_midamble_interval_of_the_slow_rates_has_its_own_setting() -> None:
    blocks = _blocks(1, 943)
    settings = BurstConfig(v6=V6Config(midamble_symbols=128, midamble_symbols_long=0))
    for mcs, interval in ((20, 0), (24, 128)):
        burst = encode_burst_v6(blocks, mcs_entry(mcs), settings, scrambler_seed=1, burst_id=0)
        assert burst.header.midamble_interval == interval
