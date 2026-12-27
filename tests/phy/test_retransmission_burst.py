"""A burst with a SIG2: from blocks to samples and back, with either opening."""

from __future__ import annotations

import numpy as np
import pytest

from ofdm_link.phy.burst import BurstConfig, BurstDecodeError, V6Config
from ofdm_link.phy.burst_v6 import decode_long_burst, encode_burst_v6
from ofdm_link.phy.header_v6 import V6Sig2
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_link.phy.streaming import StreamingBurstDecoder, decode_burst_segment
from ofdm_link.phy.sync_long import LongCandidate
from ofdm_message_link.transport import scale_to_peak

CONFIG = BurstConfig()


def _blocks(count: int, size: int, seed: int = 3) -> tuple[bytes, ...]:
    rng = np.random.default_rng(seed)
    return tuple(rng.bytes(size) for _ in range(count))


def _noisy(samples, snr_db: float, seed: int = 0, cfo: float = 0.11):
    rng = np.random.default_rng(seed)
    x = np.concatenate((np.zeros(900), samples, np.zeros(900))).astype(np.complex128)
    x *= np.exp(2j * np.pi * cfo / 64 * np.arange(x.size))
    noise = rng.standard_normal(x.size) + 1j * rng.standard_normal(x.size)
    level = np.sqrt(np.mean(np.abs(samples) ** 2) / 2) * 10 ** (-snr_db / 20)
    return (0.2 * (x + level * noise)).astype(np.complex64)


def _receive(stream, chunk: int, *, segments: bool):
    decoder = StreamingBurstDecoder(CONFIG)
    found = []
    try:
        for start in range(0, stream.size, chunk):
            piece = stream[start : start + chunk]
            if segments:
                found += [decode_burst_segment(s, CONFIG) for s in decoder.feed_segments(piece)]
            else:
                found += decoder.feed(piece)
        return found, decoder.snapshot()
    finally:
        decoder.close()


@pytest.mark.parametrize("segments", [False, True])
@pytest.mark.parametrize("chunk", [61, 400, 5000, 100_000])
def test_a_retransmission_is_read_however_the_stream_is_cut(chunk: int, segments: bool) -> None:
    blocks = _blocks(3, 200)
    sig2 = V6Sig2(1001, (0, 4, 31), rv=0, retransmission=2, base_graph=1)
    # Of 200 bytes at this rate a first transmission would use the other base graph.
    first = encode_burst_v6(blocks, mcs_entry(33), CONFIG, scrambler_seed=9, burst_id=5)
    again = encode_burst_v6(
        blocks, mcs_entry(33), CONFIG, scrambler_seed=10, burst_id=6, sig2=sig2
    )
    assert first.plan.codes.base_graph == 2
    assert again.sample_count - first.sample_count >= 240
    stream = _noisy(np.concatenate((first.samples, np.zeros(60), again.samples,
                                    np.zeros(60), first.samples)), 20.0)
    found, counters = _receive(stream, chunk, segments=segments)
    assert [(b.blocks, b.sig2, b.header.burst_id) for b in found] == [
        (blocks, None, 5), (blocks, sig2, 6), (blocks, None, 5)
    ]
    assert counters.header_decode_success == 3 and counters.header_decode_failure == 0


def test_a_retransmission_whose_preamble_got_the_offset_wrong_is_received_again() -> None:
    blocks = _blocks(3, 943)
    sig2 = V6Sig2(1001, (0, 4, 31), rv=0, retransmission=2, base_graph=1)
    burst = encode_burst_v6(
        blocks, mcs_entry(46), CONFIG, scrambler_seed=10, burst_id=6, sig2=sig2
    )
    stream = _noisy(burst.samples, 26.0, cfo=0.05)
    stream[900 + 256 : 900 + 356] *= np.exp(0.4j)  # from the middle of the long pair on
    (received,), _ = _receive(stream, 100_000, segments=False)
    assert (received.blocks, received.sig2) == (blocks, sig2)
    assert received.diagnostics.acquisition.normalized_cfo == pytest.approx(0.05, abs=0.002)


@pytest.mark.parametrize("mcs", [20, 24, 33, 44])
def test_a_retransmission_goes_out_as_strong_as_the_first_transmission(mcs: int) -> None:
    """The transports scale a burst by its peak: a high one in the SIG2 weakens all of it."""

    entry, stronger = mcs_entry(mcs), []
    for burst_id in range(0, 1024, 7):
        blocks = _blocks(1, 500, seed=burst_id)
        first = encode_burst_v6(
            blocks, entry, CONFIG, scrambler_seed=1 + burst_id % 63, burst_id=burst_id
        )
        sig2 = V6Sig2(burst_id, (0,), rv=0, retransmission=1 + burst_id // 7 % 2,
                      base_graph=first.plan.codes.base_graph)
        again = encode_burst_v6(
            blocks, entry, CONFIG, scrambler_seed=1 + (burst_id + 9) % 63,
            burst_id=(burst_id + 9) % 1024, sig2=sig2,
        )
        powers = [np.mean(np.abs(scale_to_peak(b.samples, 0.7)) ** 2) for b in (first, again)]
        stronger.append(10 * np.log10(powers[1] / powers[0]))
    # With the fields sent as they are the mean is -0.8 dB (MCS 20) to -1.6 dB (MCS 44).
    assert abs(np.mean(stronger)) < 0.35


def test_a_second_header_that_fails_is_a_failed_header() -> None:
    sig2 = V6Sig2(1, (0,), rv=0, retransmission=1, base_graph=2)
    burst = encode_burst_v6(
        _blocks(1, 100), mcs_entry(27), CONFIG, scrambler_seed=1, burst_id=2, sig2=sig2
    )
    samples = np.array(burst.samples)
    samples[600:820] = np.roll(samples[600:820], 7)  # in the SIG2
    results = [
        _receive(_noisy(samples, 25.0), chunk, segments=segments)
        for chunk in (200, 100_000) for segments in (False, True)
    ]
    for found, counters in results:
        assert not found
        # The same preamble may be found again a sample later.
        assert counters.header_decode_success == 0 < counters.header_decode_failure


def test_the_long_opening_has_a_long_second_header() -> None:
    blocks = _blocks(1, 700)
    sig2 = V6Sig2(77, (12,), rv=0, retransmission=1, base_graph=1)
    burst = encode_burst_v6(
        blocks, mcs_entry(20), CONFIG, scrambler_seed=3, burst_id=9, sig2=sig2
    )
    assert burst.plan.opening_samples == 832 + 2 * 1440
    lost = 0
    for seed in range(5):
        stream = _noisy(burst.samples, 1.0, seed)
        result = decode_long_burst(stream, LongCandidate(900, 0.11, 1.0), CONFIG)
        assert result.sig2 == sig2 and result.header.burst_id == 9
        lost += result.blocks != blocks
    assert lost == 0
    with pytest.raises(BurstDecodeError) as caught:
        decode_long_burst(stream[: 900 + 3000], LongCandidate(900, 0.11, 1.0), CONFIG)
    assert caught.value.required_sample_count == 900 + 832 + 2 * 1440


@pytest.mark.parametrize("chunk", [700, 50_000])
def test_a_long_retransmission_comes_out_of_a_stream(chunk: int) -> None:
    blocks = _blocks(1, 300)
    sig2 = V6Sig2(77, (0,), rv=0, retransmission=1, base_graph=2)
    burst = encode_burst_v6(
        blocks, mcs_entry(21), CONFIG, scrambler_seed=3, burst_id=9, sig2=sig2
    )
    decoder = StreamingBurstDecoder(BurstConfig(v6=V6Config(long_rx=True)))
    found = []
    stream = _noisy(np.concatenate((burst.samples, np.zeros(9000))), 6.0)
    try:
        for start in range(0, stream.size, chunk):
            found += decoder.feed(stream[start : start + chunk])
        assert decoder.wait_long(20.0)
        found += decoder.feed(np.zeros(0, dtype=np.complex64))
    finally:
        decoder.close()
    assert [(b.blocks, b.sig2) for b in found] == [(blocks, sig2)]
