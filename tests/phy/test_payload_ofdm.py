"""Payload section of the new air format: layout, waveform, soft bits, channel tracking."""

from __future__ import annotations

import numpy as np
import pytest

from ofdm_link.phy import native_backend
from ofdm_link.phy.codec import MCS, map_symbols
from ofdm_link.phy.ofdm import modulate_ofdm
from ofdm_link.phy.payload_channel import OPENING_CARRIERS, _common_gain, track_channel
from ofdm_link.phy.payload_layout import (
    ACTIVE_CARRIERS,
    DATA_COLUMNS,
    FFT_SIZE,
    MIDAMBLE_GOLD_INIT,
    PILOT_COLUMNS,
    SYMBOL_SAMPLES,
    data_positions,
    gold_sequence,
    midamble,
    pilot_values,
)
from ofdm_link.phy.payload_ofdm import (
    InitialChannel,
    KnownCells,
    PayloadLayout,
    _windowed_noise,
    demap,
    demodulate,
    modulate,
    spectra,
)
from ofdm_link.phy.soft import soft_demap_symbols
from ofdm_link.radio.simulation import SimulationChannelConfig, apply_simulation_channel

# The midamble's 208 bits, carrier -52 first, I before Q: fixed, part of the air format.
MIDAMBLE_BITS = "2b3a5fa508521c9f4ca171a5dee2e3f3c890dff32f5dd9e6d4d6"
BACKOFF = 3  # samples every FFT window starts early, as in the v5 receiver
TAPS = np.array([0.82 + 0.13j, 0, 0.21 - 0.17j, 0, 0.08j])
TAPS = TAPS / np.linalg.norm(TAPS)


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.delenv(native_backend.GLOBAL_ENV, raising=False)

    def use(choice):
        monkeypatch.setenv(native_backend.env_name("tx"), choice)
        native_backend.reset()

    yield use
    native_backend.reset()


def random_bits(layout, seed=1):
    return np.random.default_rng(seed).integers(0, 2, layout.coded_bits, dtype=np.uint8)


def initial_channel(taps, noise_variance, centre_sample=-192.0):
    """What a perfect opening reports for ``taps``, its windows ``BACKOFF`` samples early."""

    delays = np.arange(len(taps)) + BACKOFF
    response = np.exp(-2j * np.pi / 64 * np.outer(OPENING_CARRIERS, delays)) @ np.asarray(taps)
    return InitialChannel(response, noise_variance, 5, centre_sample)


def through(samples, taps, noise_variance=0.0, seed=2, noise_scale=None):
    """The payload after ``taps`` and noise, cut ``BACKOFF`` samples early."""

    rng = np.random.default_rng(seed)
    received = np.concatenate((np.zeros(BACKOFF), np.convolve(samples, taps)))[: samples.size]
    noise = rng.standard_normal(samples.size) + 1j * rng.standard_normal(samples.size)
    return received + noise * np.sqrt(noise_variance / 2) * (1.0 if noise_scale is None else noise_scale)


def errors(llrs, bits):
    return int(np.count_nonzero((llrs < 0) != bits))


@pytest.mark.parametrize(
    ("data_symbols", "interval", "expected"),
    [
        (1, 32, []), (32, 32, []), (33, 32, [32]), (64, 64, []), (65, 64, [64]), (128, 64, [64]),
        (129, 64, [64, 129]), (97, 32, [32, 65, 98]), (300, 128, [128, 257]), (300, 0, []),
    ],
)
def test_midambles_follow_every_interval_that_has_data_after_it(data_symbols, interval, expected):
    layout = PayloadLayout(data_symbols, interval, 3, 2)
    assert layout.midamble_positions.tolist() == expected
    assert layout.midamble_count == len(expected)
    assert layout.symbol_count == data_symbols + len(expected)
    assert layout.sample_count == layout.symbol_count * 144
    assert layout.coded_bits == data_symbols * 96 * 2
    assert layout.symbol_count - 1 not in expected


def test_known_values():
    """The midamble against TS 38.211 5.2.1 written out, and the pilots of the first symbols."""

    x1, x2 = np.zeros((2, 1600 + 208 + 31), dtype=int)
    x1[0] = 1
    x2[:31] = [MIDAMBLE_GOLD_INIT >> i & 1 for i in range(31)]
    for n in range(1600 + 208):
        x1[n + 31] = (x1[n + 3] + x1[n]) % 2
        x2[n + 31] = (x2[n + 3] + x2[n + 2] + x2[n + 1] + x2[n]) % 2
    expected = (x1 + x2)[1600 : 1600 + 208] % 2
    assert np.array_equal(gold_sequence(MIDAMBLE_GOLD_INIT, 208), expected)
    assert np.packbits(expected).tobytes().hex() == MIDAMBLE_BITS
    assert np.allclose(midamble().real * np.sqrt(2), 1 - 2 * expected[0::2])
    assert np.allclose(midamble().imag * np.sqrt(2), 1 - 2 * expected[1::2])
    base = np.array([1, 1, 1, -1, -1, 1, 1, 1])
    rows = pilot_values(PayloadLayout(3, 0, 3, 2))  # polarity indices 3, 4, 5: -1, -1, +1
    assert np.array_equal(rows, [-base, -base, base])


@pytest.mark.parametrize("bits_per_symbol", [2, 4, 6])
@pytest.mark.parametrize(("data_symbols", "interval"), [(1, 64), (65, 64), (100, 32)])
def test_native_waveform_matches_python(backend, bits_per_symbol, data_symbols, interval):
    pytest.importorskip("ofdm_link.phy._tx_native")
    layout = PayloadLayout(data_symbols, interval, 18, bits_per_symbol)
    waveforms = []
    for choice in ("python", "native"):
        backend(choice)
        waveforms.append(modulate(random_bits(layout), layout))
    assert all(w.dtype == np.complex64 and w.size == layout.sample_count for w in waveforms)
    assert np.max(np.abs(waveforms[0] - waveforms[1])) <= 1e-6


def test_every_carrier_has_the_power_of_a_header_carrier():
    layout = PayloadLayout(200, 64, 3, 6)
    samples = modulate(random_bits(layout), layout)
    carriers = spectra(samples, layout)
    assert np.allclose(np.abs(carriers[layout.midamble_positions]), 1.0, atol=1e-5)
    assert np.allclose(np.mean(np.abs(carriers) ** 2), 1.0, atol=0.02)
    assert np.allclose(np.mean(np.abs(carriers) ** 2, axis=0), 1.0, atol=0.25)
    blocks = samples.reshape(-1, SYMBOL_SAMPLES)[:, 16:]
    unused = np.setdiff1d(np.arange(FFT_SIZE), ACTIVE_CARRIERS % FFT_SIZE)
    assert np.max(np.abs(np.fft.fft(blocks, axis=1, norm="ortho")[:, unused])) < 1e-5

    header = modulate_ofdm(np.ones(144, np.complex64)).samples.reshape(-1, 80)[:, 16:]
    assert np.isclose(np.mean(np.abs(blocks) ** 2), np.mean(np.abs(header) ** 2), rtol=0.02)


@pytest.mark.parametrize("bits_per_symbol", [2, 4, 6])
def test_demap_equals_the_reference_demapper(bits_per_symbol):
    rng = np.random.default_rng(bits_per_symbol)
    shape = (40, 96)
    response = rng.standard_normal(shape) + 1j * rng.standard_normal(shape)
    symbols = 0.8 * (rng.standard_normal(shape) + 1j * rng.standard_normal(shape))
    noise = rng.uniform(0.05, 2.0, shape[0])
    got = demap((response * symbols).astype(np.complex64), response.astype(np.complex64),
                noise, bits_per_symbol)
    mcs = {2: MCS.QPSK, 4: MCS.QAM16, 6: MCS.QAM64}[bits_per_symbol]
    variance = noise[:, None] / np.abs(response) ** 2
    expected = soft_demap_symbols(symbols.reshape(-1), mcs, variance.reshape(-1), llr_clip=1e9).llrs
    assert np.allclose(got, expected, rtol=1e-3, atol=1e-3)


@pytest.mark.parametrize("bits_per_symbol", [2, 4, 6])
@pytest.mark.parametrize(("data_symbols", "interval"), [(1, 64), (5, 64), (64, 64), (65, 64), (200, 32)])
def test_noiseless_round_trip(bits_per_symbol, data_symbols, interval):
    layout = PayloadLayout(data_symbols, interval, 3, bits_per_symbol)
    bits = random_bits(layout)
    received = demodulate(through(modulate(bits, layout), TAPS), initial_channel(TAPS, 0.0), layout)
    assert received.llrs.dtype == np.float32 and np.all(np.isfinite(received.llrs))
    assert errors(received.llrs, bits) == 0
    assert received.sinr_data_db > 40.0
    assert received.noise_variance.size == data_symbols
    assert received.symbols is None


def test_bits_are_in_mapper_order():
    layout = PayloadLayout(2, 0, 3, 4)
    bits = random_bits(layout)
    carriers = spectra(modulate(bits, layout), layout)[:, DATA_COLUMNS]
    assert np.allclose(carriers.reshape(-1), map_symbols(bits, MCS.QAM16), atol=1e-5)


@pytest.mark.parametrize("snr", [0.3, 4.0])
def test_qpsk_llrs_are_on_the_true_scale(snr):
    """A true LLR of QPSK in Gaussian noise has mean 2 Es/N0 towards the sent bit and twice that variance."""

    layout = PayloadLayout(256, 64, 3, 2)
    bits = random_bits(layout)
    taps = [1.0]
    received = demodulate(
        through(modulate(bits, layout), taps, 1 / snr), initial_channel(taps, 1 / snr), layout)
    towards = received.llrs * (1.0 - 2.0 * bits)
    assert np.mean(towards) == pytest.approx(2 * snr, rel=0.08)
    # The channel estimate has noise of its own, which adds to the spread at low SNR.
    assert np.var(towards) == pytest.approx(2 * np.mean(towards), rel=0.2)
    assert np.mean(received.noise_variance) == pytest.approx(1 / snr, rel=0.08)
    assert received.sinr_data_db == pytest.approx(10 * np.log10(snr * 52 / 64), abs=0.4)


def test_noise_that_rises_within_a_segment_weakens_the_symbols_it_hits():
    """14 dB more noise from data symbol 80 up to 140; the only midamble near is before symbol 128."""

    layout = PayloadLayout(256, 64, 3, 2)
    bits = random_bits(layout)
    rows = data_positions(layout)
    scale = np.ones(layout.symbol_count)
    scale[rows[80] : rows[140]] = 5.0
    samples = through(modulate(bits, layout), TAPS, 0.05, noise_scale=np.repeat(scale, SYMBOL_SAMPLES))
    received = demodulate(samples, initial_channel(TAPS, 0.05), layout)
    noise = received.noise_variance
    # Clear of the edges by the 8 symbols of the window (one more for the change itself).
    clean = np.concatenate((noise[:71], noise[149:]))
    assert np.mean(clean) == pytest.approx(0.05, rel=0.1)
    assert np.mean(noise[89:131]) == pytest.approx(1.25, rel=0.15)
    size = np.mean(np.abs(received.llrs).reshape(256, -1), axis=1)
    assert min(np.mean(size[:71]), np.mean(size[149:])) > 15 * np.mean(size[89:131])


def test_a_symbol_whose_phase_jumps_gets_its_own_phase_and_noise():
    """This node's own signal coming on turns what it receives by 0.3 rad for 10 us (B210)."""

    layout = PayloadLayout(200, 64, 3, 6)
    bits = random_bits(layout)
    received = through(modulate(bits, layout), TAPS, 10**-2.6)
    row = 100
    start = data_positions(layout)[row] * SYMBOL_SAMPLES
    calm = demodulate(received, initial_channel(TAPS, 10**-2.6), layout)
    turned = received.copy()
    turned[start + 30 : start + 130] *= np.exp(0.4j)
    hit = demodulate(turned, initial_channel(TAPS, 10**-2.6), layout)

    ratio = hit.noise_variance / calm.noise_variance
    assert ratio[row] > 4.0
    np.testing.assert_allclose(np.delete(ratio, row), 1.0, atol=0.15)
    # Where the hit symbol's bits come out wrong, they are not sure of it.
    llrs = (hit.llrs * (1.0 - 2.0 * bits)).reshape(200, -1)
    assert np.min(llrs[row]) > -12.0
    assert np.min(np.delete(llrs, row, axis=0)) > -12.0


def rising(size, share, samples, opening=560):
    """Amplitude of a transmitter that starts ``share`` too low, from the burst's first payload sample on."""

    return 1.0 - share * np.exp(-(opening + np.arange(size)) / samples)


@pytest.mark.parametrize("data_symbols", [1, 6, 16, 40, 200])
@pytest.mark.parametrize(("share", "samples"), [(0.4, 1100), (0.52, 400), (0.52, 2500)])
def test_an_amplitude_that_settles_during_the_burst_is_followed(data_symbols, share, samples):
    """A B210 takes about 100 us to its level (2026-12-27): the opening sees less than the payload gets."""

    layout = PayloadLayout(data_symbols, 64, 3, 6)
    bits = random_bits(layout)
    sent = modulate(bits, layout)
    amplitude = rising(sent.size, share, samples)
    # The opening's estimate is what it was around its middle, 192 samples before the payload.
    seen = 1.0 - share * np.exp(-(560 - 192) / samples)
    received = through(sent * amplitude, TAPS, 10**-2.4)
    channel = initial_channel(TAPS, 10**-2.4)
    channel = InitialChannel(channel.coefficients * seen, 10**-2.4, 5, -192.0)
    result = demodulate(received, channel, layout)
    # Someone who knows the amplitude exactly divides it out.
    known = demodulate(received / amplitude, initial_channel(TAPS, 10**-2.4), layout)
    assert result.sinr_data_db > known.sinr_data_db - 1.0
    assert errors(result.llrs, bits) <= 1.2 * errors(known.llrs, bits) + 5
    # The soft bits are on the right scale: a wrong one is not sure of itself.
    assert np.min(result.llrs * (1.0 - 2.0 * bits)) > -12.0


def common_gain(pilots):
    """The gain found for pilots (modulation and phase removed) that should all be 1."""

    return _common_gain(np.full(len(pilots), 8.0), np.sum(pilots, axis=1).real,
                        np.sum(np.abs(pilots) ** 2, axis=1))


@pytest.mark.parametrize("snr_db", [-5.0, 5.0, 20.0])
@pytest.mark.parametrize("symbols", [2, 16, 200])
def test_a_steady_amplitude_is_left_alone(snr_db, symbols):
    """What the noise makes the gain do stays far under the noise itself: 0.05 dB, at any SNR."""

    rng = np.random.default_rng(symbols)
    noise = 10 ** (-snr_db / 10)
    extra = []
    for _ in range(400):
        pilots = 1.0 + np.sqrt(noise / 2) * (rng.standard_normal((symbols, 8, 2)) @ (1, 1j))
        gain, absorbed = common_gain(pilots)
        assert 0.0 <= absorbed <= 0.5
        extra.append(np.mean((gain - 1.0) ** 2))
    assert np.mean(extra) / noise < (0.04 if symbols == 2 else 0.012)


def test_a_steep_start_is_followed_from_the_first_symbol_on():
    """52 % too low, settling with 40 us: every symbol's gain is right to 34 dB, noise at 24 dB."""

    rng = np.random.default_rng(4)
    amplitude = rising(40 * SYMBOL_SAMPLES, 0.52, 400)[::SYMBOL_SAMPLES] / (1 - 0.52 * np.exp(-0.92))
    off = []
    for _ in range(300):
        noise = np.sqrt(10**-2.4 / 2) * (rng.standard_normal((40, 8, 2)) @ (1, 1j))
        gain, _ = common_gain(amplitude[:, None] + noise)
        off.append((gain / amplitude - 1.0) ** 2)
    assert np.max(np.mean(off, axis=0)) < 10**-3.4


@pytest.mark.parametrize("turn", [0.0, 0.9])
def test_the_gain_is_taken_along_the_common_phase(turn):
    """A payload turned against its opening is not a weaker one; and what the gain used up is told."""

    layout = PayloadLayout(16, 0, 3, 6)
    samples = through(modulate(random_bits(layout), layout), [1.0], 10**-2.4)
    pilots = pilot_values(layout).astype(np.complex64)
    none = np.empty(0, int)
    amplitude = rising(samples.size, 0.4, 1100)
    risen, steady = (
        track_channel(spectra(values * np.exp(1j * turn), layout), pilots, none, midamble(),
                      initial_channel([1.0], 10**-2.4))
        for values in (samples * amplitude, samples)
    )
    size = np.mean(np.abs(risen.response), axis=1)
    np.testing.assert_allclose(size, amplitude.reshape(16, -1).mean(axis=1), rtol=0.05)
    np.testing.assert_allclose(np.abs(steady.response), 1.0, atol=0.03)
    assert steady.pilot_freedom - 0.3 < risen.pilot_freedom < steady.pilot_freedom - 0.03


def test_a_hit_symbol_does_not_pull_the_amplitude_of_its_neighbours():
    rng = np.random.default_rng(3)
    amplitude = rising(60 * SYMBOL_SAMPLES, 0.4, 1100)[::SYMBOL_SAMPLES]
    pilots = amplitude[:, None] + 0.045 * (rng.standard_normal((60, 8, 2)) @ (1, 1j))
    calm, _ = common_gain(pilots)
    pilots[30] *= np.exp(0.6j)
    hit, _ = common_gain(pilots)
    np.testing.assert_allclose(calm, amplitude, atol=0.03)
    np.testing.assert_allclose(hit, calm, atol=0.006)


def test_the_noise_window_is_cut_at_the_ends_and_filled_up_in_short_payloads():
    error = np.arange(1.0, 31.0)
    noise = _windowed_noise(error, 8.0, 1e6)
    # Drawn a little towards the mean, a few percent for a ramp this steep.
    assert noise[0] == pytest.approx(np.mean(error[:9]) / 8, rel=0.1)
    assert noise[15] == pytest.approx(np.mean(error[7:24]) / 8, rel=0.01)
    assert noise[-1] == pytest.approx(np.mean(error[-9:]) / 8, rel=0.05)
    # Two symbols are 16 of the 64 carriers wanted: the opening's noise stands for the other 48.
    assert _windowed_noise(np.array([8.0, 8.0]), 8.0, 2.0) == pytest.approx([1.75, 1.75])


def test_steady_noise_is_averaged_over_the_payload():
    error = 0.5 * np.random.default_rng(5).chisquare(16, 350)  # 8 pilots, variance 1
    alone = np.convolve(error, np.ones(17), "valid") / (17 * 8)
    noise = _windowed_noise(error, 8.0, 1e6)
    assert np.std(noise) < 0.5 * np.std(alone)
    assert np.mean(noise) == pytest.approx(1.0, rel=0.05)
    assert not np.any(_windowed_noise(np.zeros(20), 8.0, 0.0))


def test_known_cells_add_up_across_parts_of_a_burst():
    """Signal and error energy on the pilots and midambles, against their definition."""

    layout = PayloadLayout(256, 64, 3, 4)
    samples = through(modulate(random_bits(layout), layout), [1.0], 0.1)
    known = demodulate(samples, initial_channel([1.0], 0.1), layout).known
    assert known.count == 256 * PILOT_COLUMNS.size + 3 * ACTIVE_CARRIERS.size
    assert known.signal == pytest.approx(known.count, rel=0.05)
    assert known.error == pytest.approx(0.1 * known.count, rel=0.08)
    assert KnownCells(52.0, 5.2, 52).sinr_db == pytest.approx(10 - 0.902, abs=0.001)
    assert np.isfinite(KnownCells(1.0, 0.0, 1).sinr_db)


def test_equalized_symbols_on_request():
    layout = PayloadLayout(70, 64, 3, 6)
    bits = random_bits(layout)
    samples = through(modulate(bits, layout), TAPS)
    plain = demodulate(samples, initial_channel(TAPS, 0.0), layout)
    result = demodulate(samples, initial_channel(TAPS, 0.0), layout, with_symbols=True)
    assert plain.symbols is None and np.array_equal(plain.llrs, result.llrs)
    assert np.allclose(result.symbols, map_symbols(bits, MCS.QAM64), atol=0.02)


def test_residual_frequency_offset_and_clock_drift_are_tracked():
    """500 Hz left over and 8 ppm of clock drift through 3.7 ms of 64QAM."""

    layout = PayloadLayout(256, 64, 3, 6)
    bits = random_bits(layout)
    samples = np.concatenate((np.zeros(64), modulate(bits, layout), np.zeros(64)))
    config = SimulationChannelConfig(
        taps=tuple(complex(t) for t in TAPS), sample_rate_offset_ppm=8.0,
        cfo_subcarriers=500 / 156250, snr_db=32.0, seed=5)
    received, _ = apply_simulation_channel(samples, config)
    start = 64 - BACKOFF
    result = demodulate(received[start : start + layout.sample_count],
                        initial_channel(TAPS, 10**-3.2), layout)
    assert errors(result.llrs, bits) == 0
    assert result.sinr_data_db > 27.0


def rician(doppler_hz, seed, snr_db, bits_per_symbol=4):
    """(received payload, opening's channel, layout, bits) on a two-tap channel, K = 6 dB."""

    layout = PayloadLayout(256, 64, 3, bits_per_symbol)
    bits = random_bits(layout, seed)
    opening = 400
    # A known opening lets the test read the channel the payload starts from.
    known = modulate_ofdm(np.ones(5 * 48, np.complex64)).samples
    samples = np.concatenate((np.zeros(64), known, modulate(bits, layout), np.zeros(64)))
    fading = dict(fading_doppler_cycles_per_sample=doppler_hz / 10e6, fading_rician_k_db=6.0)
    config = SimulationChannelConfig(taps=(0.95 + 0j, 0j, 0.31 + 0j), snr_db=snr_db, seed=seed,
                                     **(fading if doppler_hz else {}))
    received, diagnostics = apply_simulation_channel(samples, config)
    start = 64 - BACKOFF
    sent = np.fft.fft(known.reshape(5, 80)[:, 16:], axis=1, norm="ortho")
    seen = np.fft.fft(received[start : start + opening].reshape(5, 80)[:, 16:], axis=1, norm="ortho")
    channel = InitialChannel(np.mean(seen / np.where(sent == 0, 1, sent), axis=0)[OPENING_CARRIERS % 64],
                             diagnostics.noise_power, 5, -192.0)
    start += opening
    return received[start : start + layout.sample_count], channel, layout, bits


def test_a_channel_that_stands_still_takes_the_slow_model():
    chosen = []
    for seed in range(8):
        samples, channel, layout, bits = rician(0.0, seed, 20.0)
        result = demodulate(samples, channel, layout)
        assert errors(result.llrs, bits) <= 0.001 * bits.size
        chosen.append(result.assumed_speed_kmh)
    assert chosen.count(2.0) >= 6


def test_a_moving_channel_is_followed():
    """40 km/h at 5.8 GHz (215 Hz), 16QAM: the opening's estimate alone would not last the burst."""

    chosen, wrong, total = [], 0, 0
    for seed in range(8):
        samples, channel, layout, bits = rician(215.0, seed, 20.0)
        result = demodulate(samples, channel, layout)
        chosen.append(result.assumed_speed_kmh)
        wrong += errors(result.llrs, bits)
        total += bits.size
    assert chosen.count(2.0) == 0
    assert wrong <= 0.02 * total
