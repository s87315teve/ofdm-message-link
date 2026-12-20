from __future__ import annotations

from dataclasses import FrozenInstanceError

import numpy as np
import pytest

from ofdm_link.phy.channel import (
    ChannelEstimate,
    ChannelEstimationError,
    conjugate_rotation,
    equalize_with_pilots,
    estimate_channel,
    generate_training_symbol,
    normalized_evm,
)
from ofdm_link.phy.codec import MCS, demap_symbols, map_symbols
from ofdm_link.phy.ofdm import OfdmNumerology, modulate_ofdm

_KNOWN_TRAINING = np.array(
    [
        1,
        1,
        -1,
        -1,
        1,
        1,
        -1,
        1,
        -1,
        1,
        1,
        1,
        1,
        1,
        1,
        -1,
        -1,
        1,
        1,
        -1,
        1,
        -1,
        1,
        1,
        1,
        1,
        1,
        -1,
        -1,
        1,
        1,
        -1,
        1,
        -1,
        1,
        -1,
        -1,
        -1,
        -1,
        -1,
        1,
        1,
        -1,
        -1,
        1,
        -1,
        1,
        -1,
        1,
        1,
        1,
        1,
    ],
    dtype=np.complex64,
)


def test_training_symbol_is_an_exact_reproducible_known_vector() -> None:
    numerology = OfdmNumerology()

    first = generate_training_symbol(numerology)
    second = generate_training_symbol(numerology)

    np.testing.assert_array_equal(first.active_symbols, _KNOWN_TRAINING)
    np.testing.assert_array_equal(first.samples, second.samples)
    np.testing.assert_array_equal(first.samples[:16], first.samples[-16:])
    np.testing.assert_allclose(
        first.samples[:4],
        np.array(
            [
                0.5 + 0.5j,
                0.9539126158 + 0.0327647328j,
                -0.1798656285 - 1.2852586508j,
                0.4693501592 + 0.1195119619j,
            ],
            dtype=np.complex64,
        ),
        rtol=1e-7,
        atol=1e-7,
    )
    assert first.samples.shape == (80,)
    assert np.all(np.abs(first.active_symbols) == 1)
    assert not first.samples.flags.writeable
    assert not first.active_symbols.flags.writeable
    with pytest.raises(FrozenInstanceError):
        first.samples = np.zeros(80, dtype=np.complex64)  # type: ignore[misc]


def test_flat_complex_gain_channel_estimate() -> None:
    training = generate_training_symbol()
    gain = np.complex64(0.73 * np.exp(0.61j))

    estimate = estimate_channel(training.samples * gain)

    np.testing.assert_allclose(estimate.coefficients, gain, rtol=2e-6, atol=2e-6)
    assert estimate.active_carriers == OfdmNumerology().active_carriers
    assert not estimate.coefficients.flags.writeable
    with pytest.raises(FrozenInstanceError):
        estimate.active_carriers = ()  # type: ignore[misc]


def test_three_tap_channel_within_cp_is_estimated_per_active_carrier() -> None:
    numerology = OfdmNumerology()
    training = generate_training_symbol(numerology)
    taps = np.array([0.82 + 0.13j, 0, 0.21 - 0.17j], dtype=np.complex64)
    received = np.convolve(training.samples, taps)[: training.samples.size]

    estimate = estimate_channel(received, numerology)

    expected = np.fft.fft(taps, n=numerology.fft_size)[
        np.asarray(numerology.active_carriers) % numerology.fft_size
    ]
    np.testing.assert_allclose(estimate.coefficients, expected, rtol=2e-6, atol=2e-6)


def test_equalizer_recovers_cpe_and_linear_phase_slope_for_each_symbol() -> None:
    numerology = OfdmNumerology()
    payload = np.exp(1j * np.arange(3 * 48, dtype=np.float32) / 7).astype(np.complex64)
    waveform = modulate_ofdm(payload, numerology, first_symbol_index=4)
    channel = (
        np.linspace(0.65, 1.31, 52, dtype=np.float32)
        * np.exp(1j * np.linspace(-0.4, 0.7, 52, dtype=np.float32))
    ).astype(np.complex64)
    cpe = np.array([-0.72, 0.23, 1.08], dtype=np.float64)
    slope = np.array([0.014, -0.019, 0.027], dtype=np.float64)
    received = _apply_frequency_response_and_phase(
        waveform.samples,
        numerology,
        channel,
        cpe,
        slope,
    )

    result = equalize_with_pilots(
        received,
        ChannelEstimate(channel, numerology.active_carriers),
        numerology,
        first_symbol_index=4,
    )

    np.testing.assert_allclose(result.common_phase_rad, cpe, rtol=1e-5, atol=1e-6)
    np.testing.assert_allclose(
        result.phase_slope_rad_per_carrier, slope, rtol=1e-5, atol=1e-6
    )
    np.testing.assert_allclose(result.data_symbols.reshape(-1), payload, rtol=2e-5, atol=2e-5)
    assert result.data_symbols.shape == (3, 48)
    assert not result.data_symbols.flags.writeable


def test_post_equalization_noise_variance_includes_channel_gain() -> None:
    numerology = OfdmNumerology()
    payload = np.ones(2 * 48, dtype=np.complex64)
    waveform = modulate_ofdm(payload, numerology, first_symbol_index=2)
    channel = np.full(52, 0.5 + 0.0j, dtype=np.complex64)
    received = _apply_frequency_response_and_phase(
        waveform.samples,
        numerology,
        channel,
        np.zeros(2),
        np.zeros(2),
    )

    result = equalize_with_pilots(
        received,
        ChannelEstimate(channel, numerology.active_carriers),
        numerology,
        first_symbol_index=2,
    )

    np.testing.assert_allclose(result.noise_enhancement, 4.0)
    np.testing.assert_allclose(result.post_equalization_noise_variance(0.025), 0.1)
    assert not result.noise_enhancement.flags.writeable


@pytest.mark.parametrize("variance", [0.0, -1.0, np.nan, np.inf, True])
def test_post_equalization_noise_variance_rejects_invalid_input(variance: object) -> None:
    waveform = modulate_ofdm(np.ones(48, dtype=np.complex64))
    result = equalize_with_pilots(
        waveform.samples,
        ChannelEstimate(np.ones(52, dtype=np.complex64), OfdmNumerology().active_carriers),
    )

    with pytest.raises(ChannelEstimationError, match="noise variance"):
        result.post_equalization_noise_variance(variance)  # type: ignore[arg-type]


@pytest.mark.parametrize("mcs", list(MCS))
def test_equalized_qpsk_and_qam16_symbols_recover_payload_bits(mcs: MCS) -> None:
    numerology = OfdmNumerology()
    bit_count = 3 * 48 * mcs.bits_per_symbol
    bits = np.random.default_rng(9841).integers(0, 2, bit_count, dtype=np.uint8)
    payload = map_symbols(bits, mcs)
    waveform = modulate_ofdm(payload, numerology, first_symbol_index=7)
    channel = (
        np.linspace(0.77, 1.18, 52, dtype=np.float32)
        * np.exp(1j * np.linspace(-0.3, 0.45, 52, dtype=np.float32))
    ).astype(np.complex64)
    cpe = np.array([0.4, -0.35, 0.82])
    slope = np.array([0.011, -0.006, 0.018])
    received = _apply_frequency_response_and_phase(
        waveform.samples,
        numerology,
        channel,
        cpe,
        slope,
    )

    result = equalize_with_pilots(
        received,
        ChannelEstimate(channel, numerology.active_carriers),
        numerology,
        first_symbol_index=7,
    )

    recovered_bits = demap_symbols(result.data_symbols.reshape(-1), mcs)
    np.testing.assert_array_equal(recovered_bits, bits)


def test_payload_equalizer_corrects_bounded_quadratic_pilot_magnitude_droop() -> None:
    numerology = OfdmNumerology()
    payload = map_symbols(
        np.random.default_rng(8421).integers(0, 2, 3 * 48 * 4, dtype=np.uint8),
        MCS.QAM16,
    )
    waveform = modulate_ofdm(payload, numerology, first_symbol_index=3)
    blocks = waveform.samples.reshape(3, numerology.fft_size + numerology.cp_length)
    grid = np.fft.fft(blocks[:, numerology.cp_length :], axis=1, norm="ortho")
    active_carriers = np.asarray(numerology.active_carriers)
    active_bins = active_carriers % numerology.fft_size
    symbol_scale = np.array([0.2, 0.35, 0.5])[:, np.newaxis]
    log_magnitude = -symbol_scale * (active_carriers[np.newaxis, :] / 26.0) ** 2
    grid[:, active_bins] *= np.exp(log_magnitude)
    useful = np.fft.ifft(grid, axis=1, norm="ortho")
    received = np.concatenate(
        (useful[:, -numerology.cp_length :], useful), axis=1
    ).reshape(-1)

    result = equalize_with_pilots(
        received,
        ChannelEstimate(np.ones(52, dtype=np.complex64), numerology.active_carriers),
        numerology,
        first_symbol_index=3,
        correct_pilot_magnitude=True,
    )

    np.testing.assert_allclose(result.data_symbols.reshape(-1), payload, rtol=2e-5, atol=2e-5)
    assert result.magnitude_diagnostics.enabled
    assert result.magnitude_diagnostics.correction_gain_max < 2.0
    assert result.magnitude_diagnostics.clamp_count == 0
    assert result.magnitude_diagnostics.fallback_count == 0


@pytest.mark.parametrize(
    "reference",
    [
        np.ones(51, dtype=np.complex64),
        np.r_[np.zeros(1, dtype=np.complex64), np.ones(51, dtype=np.complex64)],
        np.r_[np.array([complex(np.nan, 0)]), np.ones(51)],
    ],
)
def test_channel_estimator_rejects_malformed_or_low_reference(
    reference: np.ndarray,
) -> None:
    training = generate_training_symbol()

    with pytest.raises(ChannelEstimationError, match="reference_active_symbols"):
        estimate_channel(training.samples, reference_active_symbols=reference)


def test_channel_estimator_and_equalizer_reject_unusable_inputs() -> None:
    training = generate_training_symbol()
    with pytest.raises(ChannelEstimationError, match="80 samples"):
        estimate_channel(training.samples[:-1])
    with pytest.raises(ChannelEstimationError, match="finite"):
        estimate_channel(np.r_[training.samples[:-1], complex(np.inf, 0)])
    with pytest.raises(ChannelEstimationError, match="near-zero"):
        ChannelEstimate(np.r_[np.zeros(1), np.ones(51)], OfdmNumerology().active_carriers)

    estimate = estimate_channel(training.samples)
    payload_waveform = modulate_ofdm(np.ones(48, dtype=np.complex64))
    silent_pilots = _zero_pilots(payload_waveform.samples, OfdmNumerology())
    with pytest.raises(ChannelEstimationError, match="pilot"):
        equalize_with_pilots(silent_pilots, estimate)
    with pytest.raises(ChannelEstimationError, match="positive multiple of 80"):
        equalize_with_pilots(payload_waveform.samples[:-1], estimate)


def _apply_frequency_response_and_phase(
    samples: np.ndarray,
    numerology: OfdmNumerology,
    channel: np.ndarray,
    common_phase: np.ndarray,
    phase_slope: np.ndarray,
) -> np.ndarray:
    block_length = numerology.fft_size + numerology.cp_length
    blocks = samples.reshape(-1, block_length)
    grid = np.fft.fft(blocks[:, numerology.cp_length :], axis=1, norm="ortho")
    active_carriers = np.asarray(numerology.active_carriers)
    active_bins = active_carriers % numerology.fft_size
    phase = common_phase[:, np.newaxis] + phase_slope[:, np.newaxis] * active_carriers
    grid[:, active_bins] *= channel[np.newaxis, :] * np.exp(1j * phase)
    useful = np.fft.ifft(grid, axis=1, norm="ortho")
    return np.concatenate(
        (useful[:, -numerology.cp_length :], useful), axis=1
    ).reshape(-1)


def _zero_pilots(samples: np.ndarray, numerology: OfdmNumerology) -> np.ndarray:
    block = samples.reshape(1, numerology.fft_size + numerology.cp_length)
    grid = np.fft.fft(block[:, numerology.cp_length :], axis=1, norm="ortho")
    grid[:, np.asarray(numerology.pilot_carriers) % numerology.fft_size] = 0
    useful = np.fft.ifft(grid, axis=1, norm="ortho")
    return np.concatenate((useful[:, -numerology.cp_length :], useful), axis=1).reshape(-1)


def test_conjugate_rotation_matches_the_complex_exponential_it_replaces() -> None:
    phase = np.linspace(-np.pi, np.pi, 4096)

    rotation = conjugate_rotation(phase)

    assert rotation.dtype == np.complex64
    assert rotation.shape == phase.shape
    assert np.allclose(rotation, np.exp(-1j * phase), atol=2e-6, rtol=0.0)
    assert np.allclose(np.abs(rotation), 1.0, atol=2e-6, rtol=0.0)


def test_conjugate_rotation_keeps_the_two_dimensional_shape_of_a_phase_model() -> None:
    phase = np.linspace(-3.0, 3.0, 260 * 52).reshape(260, 52)

    rotation = conjugate_rotation(phase)

    assert rotation.shape == (260, 52)
    assert np.max(np.abs(rotation - np.exp(-1j * phase))) < 2e-6


def _equalizable_batch(
    symbols: int = 4,
) -> tuple[np.ndarray, ChannelEstimate, OfdmNumerology]:
    numerology = OfdmNumerology()
    rng = np.random.default_rng(20260919)
    grid = np.zeros((symbols, numerology.fft_size), dtype=np.complex64)
    active = np.asarray(numerology.active_carriers) % numerology.fft_size
    grid[:, active] = (
        rng.choice([-1 - 1j, -1 + 1j, 1 - 1j, 1 + 1j], size=(symbols, active.size))
        / np.sqrt(2)
    ).astype(np.complex64)
    from ofdm_link.phy.ofdm import pilot_symbols

    pilots = np.asarray(numerology.pilot_carriers) % numerology.fft_size
    grid[:, pilots] = pilot_symbols(symbols, first_symbol_index=0)
    useful = np.fft.ifft(grid, axis=1, norm="ortho")
    blocks = np.concatenate(
        (useful[:, -numerology.cp_length :], useful), axis=1
    ).astype(np.complex64)
    coefficients = np.full(
        len(numerology.active_carriers), 0.8 + 0.1j, dtype=np.complex64
    )
    estimate = ChannelEstimate(coefficients, numerology.active_carriers)
    return blocks.reshape(-1), estimate, numerology


def test_disabled_magnitude_correction_reports_unit_gain_and_zero_fit_residual() -> None:
    """The skipped branch must publish the same diagnostics it used to compute."""

    samples, estimate, numerology = _equalizable_batch()

    batch = equalize_with_pilots(
        samples,
        estimate,
        numerology,
        correct_pilot_magnitude=False,
    )

    diagnostics = batch.magnitude_diagnostics
    assert diagnostics.enabled is False
    assert diagnostics.correction_gain_min == 1.0
    assert diagnostics.correction_gain_max == 1.0
    assert diagnostics.log_magnitude_fit_rmse_p95 == 0.0
    assert diagnostics.log_magnitude_fit_rmse_max == 0.0
    assert diagnostics.clamp_count == 0
    assert diagnostics.fallback_count == 0


def test_disabled_magnitude_correction_gives_noise_enhancement_of_one_over_h_squared() -> None:
    samples, estimate, numerology = _equalizable_batch()

    batch = equalize_with_pilots(
        samples,
        estimate,
        numerology,
        correct_pilot_magnitude=False,
    )

    data_indices = np.searchsorted(
        np.asarray(numerology.active_carriers),
        np.asarray(numerology.data_carriers),
    )
    expected = 1.0 / np.abs(estimate.coefficients[data_indices]) ** 2
    assert batch.noise_enhancement.shape == batch.data_symbols.shape
    assert np.allclose(batch.noise_enhancement, expected[np.newaxis, :])
    # The broadcast result must still be an independent, frozen copy.
    assert not batch.noise_enhancement.flags.writeable


def test_repeated_equalize_calls_do_not_corrupt_the_shared_numerology_cache() -> None:
    samples, estimate, numerology = _equalizable_batch()

    first = equalize_with_pilots(samples, estimate, numerology)
    for _ in range(3):
        equalize_with_pilots(samples, estimate, numerology)
    last = equalize_with_pilots(samples, estimate, numerology)

    assert np.array_equal(first.data_symbols, last.data_symbols)
    assert np.array_equal(first.noise_enhancement, last.noise_enhancement)


def _qpsk_reference(symbol_count: int) -> np.ndarray:
    bits = np.tile(np.array([0, 0, 0, 1, 1, 0, 1, 1], dtype=np.uint8), symbol_count // 4)
    return np.asarray(map_symbols(bits, MCS.QPSK), dtype=np.complex128)


def test_normalized_evm_ignores_the_channel_gain_the_equalizer_keeps() -> None:
    # The OTA equalizer preserves the channel amplitude, so an otherwise exact
    # measurement arrives scaled and rotated.  That is not error.
    reference = _qpsk_reference(64)

    evm, snr_db = normalized_evm(reference, reference * (3.174 * np.exp(1j * 0.023)))

    # Before the gain was removed this measured EVM 2.5 and a negative SNR.
    assert evm < 1e-12
    assert snr_db is None or snr_db > 200.0


def test_normalized_evm_reports_the_error_left_after_removing_the_gain() -> None:
    reference = _qpsk_reference(64)
    rng = np.random.default_rng(20260920)
    noise = rng.normal(size=reference.size) + 1j * rng.normal(size=reference.size)
    noise *= 0.1 / np.sqrt(np.mean(np.abs(noise) ** 2))

    scaled_evm, scaled_snr = normalized_evm(reference, (reference + noise) * 3.174)
    unscaled_evm, unscaled_snr = normalized_evm(reference, reference + noise)

    assert scaled_evm == pytest.approx(unscaled_evm, rel=1e-9)
    assert scaled_snr == pytest.approx(unscaled_snr, rel=1e-9)
    assert scaled_evm == pytest.approx(0.1, abs=0.02)
    assert scaled_snr == pytest.approx(20.0, abs=2.0)


def test_normalized_evm_rejects_inputs_it_cannot_compare() -> None:
    reference = _qpsk_reference(64)

    assert normalized_evm(reference, reference[:-1]) == (None, None)
    assert normalized_evm(reference[:0], reference[:0]) == (None, None)
    assert normalized_evm(reference, np.zeros_like(reference)) == (None, None)


def _averaged_ls(rng: np.random.Generator, noise_variance: float, symbols: int):
    from ofdm_link.phy.channel import ChannelEstimate

    numerology = OfdmNumerology()
    carriers = np.asarray(numerology.active_carriers)
    taps = np.array([0.9, 0.3 - 0.2j, 0.1j])
    truth = np.exp(-2j * np.pi * np.outer(carriers, np.arange(3)) / 64) @ taps
    noise = rng.standard_normal((symbols, carriers.size)) + 1j * rng.standard_normal(
        (symbols, carriers.size)
    )
    measured = truth + np.sqrt(noise_variance / 2) * noise.mean(axis=0)
    return ChannelEstimate(measured.astype(np.complex64), numerology.active_carriers)


def test_averaged_symbols_reports_the_noise_per_sample_not_per_estimate() -> None:
    """The LTF pair's LS estimate carries half the noise of one symbol.

    Its residual therefore measures sigma^2 / 2; scaled back by the symbol
    count and pooled with the per-sample LTF-difference estimate it must
    come out at sigma^2.  Without the scaling the pooled value lands near
    0.8 sigma^2 and the smoothing test compares against the wrong limit.
    """

    from ofdm_link.phy.channel import refine_channel_estimate

    rng = np.random.default_rng(20261101)
    variance = 0.02
    scaled, unscaled = [], []
    for _ in range(300):
        estimate = _averaged_ls(rng, variance, 2)
        scaled.append(
            refine_channel_estimate(
                estimate,
                preamble_noise_variance=variance,
                preamble_degrees_of_freedom=52,
                averaged_symbols=2,
            )
        )
        unscaled.append(
            refine_channel_estimate(
                estimate, preamble_noise_variance=variance, preamble_degrees_of_freedom=52
            ).noise_variance
        )
    assert all(item.smoothed for item in scaled)
    assert np.mean([item.noise_variance for item in scaled]) == pytest.approx(variance, rel=0.03)
    assert np.mean(unscaled) < 0.85 * variance


def test_averaged_symbols_without_a_preamble_estimate_scales_the_residual() -> None:
    from ofdm_link.phy.channel import refine_channel_estimate

    rng = np.random.default_rng(7)
    readings = [
        refine_channel_estimate(_averaged_ls(rng, 0.05, 2), averaged_symbols=2).noise_variance
        for _ in range(300)
    ]

    assert np.mean(readings) == pytest.approx(0.05, rel=0.05)


@pytest.mark.parametrize("count", [0, -1, 1.5, True])
def test_averaged_symbols_must_be_a_positive_integer(count: object) -> None:
    from ofdm_link.phy.channel import ChannelEstimationError, refine_channel_estimate

    with pytest.raises(ChannelEstimationError):
        refine_channel_estimate(
            _averaged_ls(np.random.default_rng(1), 0.01, 1),
            averaged_symbols=count,  # type: ignore[arg-type]
        )


def test_slope_tracked_in_time_follows_a_drift_the_pilot_spacing_aliases() -> None:
    # Pilots 14 carriers apart alias a slope beyond pi/14 rad/carrier, 2.3
    # samples of timing; a burst drifting to 4 samples must still read true.
    numerology = OfdmNumerology()
    symbols = 600
    rng = np.random.default_rng(21)
    payload = np.exp(2j * np.pi * rng.integers(0, 4, symbols * 48) / 4).astype(np.complex64)
    waveform = modulate_ofdm(payload, numerology, first_symbol_index=3)
    drift = np.linspace(0.0, 4.0, symbols)
    slope = -2.0 * np.pi * drift / 64
    cpe = rng.uniform(-np.pi, np.pi, symbols)
    channel = np.ones(52, dtype=np.complex64)
    received = _apply_frequency_response_and_phase(
        waveform.samples, numerology, channel, cpe, slope
    )
    estimate = ChannelEstimate(channel, numerology.active_carriers)

    tracked = equalize_with_pilots(
        received, estimate, numerology, first_symbol_index=3, track_slope_in_time=True
    )
    across = equalize_with_pilots(received, estimate, numerology, first_symbol_index=3)

    np.testing.assert_allclose(tracked.phase_slope_rad_per_carrier, slope, atol=1e-4)
    np.testing.assert_allclose(tracked.data_symbols.reshape(-1), payload, atol=1e-3)
    assert np.max(np.abs(across.phase_slope_rad_per_carrier - slope)) > 0.2
    with pytest.raises(ChannelEstimationError):
        equalize_with_pilots(
            received, estimate, numerology, common_phase_only=True, track_slope_in_time=True
        )


def test_common_phase_only_equalization_removes_one_phase_and_reports_no_slope() -> None:
    from ofdm_link.phy.channel import ChannelEstimate

    numerology = OfdmNumerology()
    rng = np.random.default_rng(9)
    symbols = (rng.choice([-1.0, 1.0], 48 * 3)).astype(np.complex64)
    waveform = modulate_ofdm(symbols, numerology).samples * np.exp(1j * 0.9)
    gains = (0.5 + rng.random(52)) * np.exp(1j * rng.uniform(-np.pi, np.pi, 52))
    # Apply the per-carrier channel in the frequency domain, symbol by symbol.
    blocks = waveform.reshape(3, 80)[:, 16:]
    spectrum = np.fft.fft(blocks, axis=1, norm="ortho")
    bins = np.asarray(numerology.active_carriers) % 64
    spectrum[:, bins] *= gains
    useful = np.fft.ifft(spectrum, axis=1, norm="ortho")
    received = np.concatenate((useful[:, -16:], useful), axis=1).reshape(-1)
    estimate = ChannelEstimate(gains.astype(np.complex64), numerology.active_carriers)

    batch = equalize_with_pilots(received, estimate, numerology, common_phase_only=True)

    assert np.allclose(batch.common_phase_rad, 0.9, atol=1e-5)
    assert not batch.phase_slope_rad_per_carrier.any()
    assert np.allclose(batch.data_symbols.reshape(-1), symbols, atol=1e-4)
    with pytest.raises(ChannelEstimationError):
        equalize_with_pilots(received, estimate, numerology, common_phase_only=1)  # type: ignore[arg-type]


def _burst_model_case(rng, symbols, noise_std, steps_samples=None):
    numerology = OfdmNumerology()
    payload = np.exp(2j * np.pi * rng.integers(0, 4, symbols * 48) / 4).astype(np.complex64)
    waveform = modulate_ofdm(payload, numerology, first_symbol_index=3)
    line = -2.0 * np.pi * np.linspace(0.2, 1.4, symbols) / 64
    steps = (
        np.zeros(symbols)
        if steps_samples is None
        else 2.0 * np.pi * np.asarray(steps_samples, dtype=float) / 64
    )
    cpe = np.cumsum(rng.normal(0.0, 0.05, symbols)) + 0.4  # phase noise: new every symbol
    channel = (
        np.linspace(0.5, 1.4, 52) * np.exp(1j * np.linspace(-1.0, 2.0, 52))
    ).astype(np.complex64)
    received = _apply_frequency_response_and_phase(
        waveform.samples, numerology, channel, cpe, line + steps
    )
    received = received + noise_std * (
        rng.standard_normal(received.size) + 1j * rng.standard_normal(received.size)
    ) / np.sqrt(2)
    estimate = ChannelEstimate(channel, numerology.active_carriers)
    return received, estimate, numerology, payload, line + steps, cpe


def test_burst_pilot_model_fits_one_slope_line_and_a_common_phase_per_symbol() -> None:
    rng = np.random.default_rng(5)
    shifts = np.repeat([0, 1, 2], 40)
    received, estimate, numerology, payload, slope, cpe = _burst_model_case(
        rng, 120, 0.0, shifts
    )

    result = equalize_with_pilots(
        received, estimate, numerology, first_symbol_index=3, track_slope_in_time=True,
        burst_pilot_model=True, slope_steps_rad_per_carrier=2 * np.pi * shifts / 64,
    )

    np.testing.assert_allclose(result.phase_slope_rad_per_carrier, slope, atol=1e-5)
    np.testing.assert_allclose(result.common_phase_rad, np.angle(np.exp(1j * cpe)), atol=1e-4)
    np.testing.assert_allclose(result.data_symbols.reshape(-1), payload, atol=1e-3)


@pytest.mark.parametrize("magnitude", [False, True])
def test_burst_pilot_model_leaves_less_pilot_noise_on_the_data(magnitude: bool) -> None:
    # Four pilots per symbol: a per-symbol slope (and magnitude) fit adds
    # their noise to every carrier; the burst model averages it away and
    # still follows a common phase that changes every symbol.
    rng = np.random.default_rng(11)
    received, estimate, numerology, payload, _, _ = _burst_model_case(rng, 200, 0.3)
    errors = {}
    for burst in (False, True):
        result = equalize_with_pilots(
            received, estimate, numerology, first_symbol_index=3, track_slope_in_time=True,
            burst_pilot_model=burst, correct_pilot_magnitude=magnitude,
        )
        errors[burst] = np.mean(np.abs(result.data_symbols.reshape(-1) - payload) ** 2)
    ratio_db = 10 * np.log10(errors[False] / errors[True])
    assert ratio_db > (1.0 if magnitude else 0.4)


@pytest.mark.parametrize("noise_std", [0.05, 0.3])
def test_burst_pilot_model_follows_a_channel_that_changes_within_the_burst(noise_std) -> None:
    # A flat fade of +-2 dB that rises and falls once, and a delay that
    # wanders by +-0.25 sample, within 300 symbols: the per-symbol fit
    # follows both by construction; the burst model must not do worse.
    # (Its first version had one magnitude drift line per burst and lost
    # 8 dB here, review 2026-12-18.)
    rng = np.random.default_rng(23)
    symbols = 300
    numerology = OfdmNumerology()
    payload = np.exp(2j * np.pi * rng.integers(0, 4, symbols * 48) / 4).astype(np.complex64)
    waveform = modulate_ofdm(payload, numerology, first_symbol_index=3)
    time = np.arange(symbols)
    slope = -2.0 * np.pi * (0.3 + 0.25 * np.sin(2 * np.pi * time / symbols)) / 64
    cpe = np.cumsum(rng.normal(0.0, 0.05, symbols))
    channel = (np.linspace(0.6, 1.3, 52) * np.exp(1j * np.linspace(-1.0, 2.0, 52))).astype(
        np.complex64
    )
    received = _apply_frequency_response_and_phase(
        waveform.samples, numerology, channel, cpe, slope
    ).reshape(symbols, -1)
    received *= 10 ** (2.0 * np.sin(2 * np.pi * time / symbols + 0.7) / 20)[:, None]
    received = received.reshape(-1) + noise_std * (
        rng.standard_normal(received.size) + 1j * rng.standard_normal(received.size)
    ) / np.sqrt(2)
    estimate = ChannelEstimate(channel, numerology.active_carriers)
    errors = {}
    for burst in (False, True):
        result = equalize_with_pilots(
            received, estimate, numerology, first_symbol_index=3, track_slope_in_time=True,
            burst_pilot_model=burst, correct_pilot_magnitude=True,
        )
        errors[burst] = np.mean(np.abs(result.data_symbols.reshape(-1) - payload) ** 2)
    # Measured margins 1.6 dB (noise 0.05) and 2.1 dB (noise 0.3).
    assert 10 * np.log10(errors[False] / errors[True]) > (0.5 if noise_std < 0.1 else 1.0)


def test_burst_pilot_model_takes_a_gain_step_from_the_symbols_own_pilots(monkeypatch) -> None:
    # 2.5 dB down for four symbols: averaged over the 33-symbol window it all
    # but vanishes, so those symbols would keep a 25 % amplitude error.
    rng = np.random.default_rng(37)
    received, estimate, numerology, payload, _, _ = _burst_model_case(rng, 120, 0.05)
    fallen = received.reshape(120, -1).copy()
    fallen[60:64] *= 10 ** (-2.5 / 20)
    errors = {}
    for name, samples in (("steady", received), ("fallen", fallen.reshape(-1))):
        result = equalize_with_pilots(
            samples, estimate, numerology, first_symbol_index=3, track_slope_in_time=True,
            burst_pilot_model=True, correct_pilot_magnitude=True,
        )
        error = np.abs(result.data_symbols - payload.reshape(120, 48)) ** 2
        errors[name] = error.mean(axis=1)
    noise = errors["steady"].mean()
    assert errors["fallen"][60:64].mean() < 3 * noise  # the noise itself rises by 2.5 dB
    np.testing.assert_allclose(
        np.delete(errors["fallen"], np.s_[60:64]).mean(), noise, rtol=0.15
    )

    # A steady channel keeps the window's average: next to no pilot noise added.
    monkeypatch.setattr("ofdm_link.phy.channel._GAIN_STEP_SIGMAS", np.inf)
    window_only = equalize_with_pilots(
        received, estimate, numerology, first_symbol_index=3, track_slope_in_time=True,
        burst_pilot_model=True, correct_pilot_magnitude=True,
    )
    error = np.abs(window_only.data_symbols - payload.reshape(120, 48)) ** 2
    assert noise < 1.02 * error.mean()


def test_burst_pilot_model_needs_the_time_tracked_slope() -> None:
    received, estimate, numerology = _equalizable_batch()
    with pytest.raises(ChannelEstimationError):
        equalize_with_pilots(received, estimate, numerology, burst_pilot_model=True)
    with pytest.raises(ChannelEstimationError):
        equalize_with_pilots(
            received, estimate, numerology, track_slope_in_time=True,
            slope_steps_rad_per_carrier=np.zeros(4),
        )
    with pytest.raises(ChannelEstimationError):
        equalize_with_pilots(
            received, estimate, numerology, track_slope_in_time=True, burst_pilot_model=True,
            slope_steps_rad_per_carrier=np.zeros(3),
        )


def _ls_with_taps(rng, taps, lags, noise_variance):
    from ofdm_link.phy.channel import ChannelEstimate

    numerology = OfdmNumerology()
    carriers = np.asarray(numerology.active_carriers)
    truth = np.exp(-2j * np.pi * np.outer(carriers, np.asarray(lags)) / 64) @ np.asarray(taps)
    noise = rng.standard_normal(carriers.size) + 1j * rng.standard_normal(carriers.size)
    measured = truth + np.sqrt(noise_variance / 2) * noise
    return truth, ChannelEstimate(measured.astype(np.complex64), numerology.active_carriers)


def test_delay_window_selection_shortens_a_short_channel_and_cuts_its_error() -> None:
    from ofdm_link.phy.channel import refine_channel_estimate

    rng = np.random.default_rng(3)
    errors = {False: [], True: []}
    for _ in range(200):
        truth, ls = _ls_with_taps(rng, [0.9, 0.3 - 0.2j, 0.1j], [0, 1, 2], 0.02)
        for select in errors:
            fitted = refine_channel_estimate(
                ls, preamble_noise_variance=0.02, preamble_degrees_of_freedom=52,
                select_delay_window=select,
            ).estimate.coefficients
            errors[select].append(np.mean(np.abs(fitted - truth) ** 2))
    # 8 taps instead of 20: about 10 log10(20 / 8) = 4 dB less estimation noise.
    assert 10 * np.log10(np.mean(errors[False]) / np.mean(errors[True])) > 3.0


def test_delay_window_selection_keeps_a_real_late_path() -> None:
    from ofdm_link.phy.channel import refine_channel_estimate

    rng = np.random.default_rng(4)
    for _ in range(100):
        # A path at 1.4 us, 20 dB below the first, with the estimate 30 dB clean:
        # far above the noise the short windows would remove, so it must stay.
        truth, ls = _ls_with_taps(rng, [1.0, 0.1], [0, 14], 0.001)
        fitted = refine_channel_estimate(
            ls, preamble_noise_variance=0.001, preamble_degrees_of_freedom=52,
            select_delay_window=True,
        ).estimate.coefficients
        assert np.mean(np.abs(fitted - truth) ** 2) < 0.002
