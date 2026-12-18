"""The simulation channel's sample-clock offset model."""

from __future__ import annotations

import numpy as np
import pytest

from ofdm_link.radio import SimulationChannelConfig, apply_simulation_channel


@pytest.mark.parametrize("frequency", [0.05, 0.25, 0.375, 0.41])
@pytest.mark.parametrize("ppm", [50.0, -50.0])
def test_sfo_resampling_is_band_limited_across_the_occupied_band(
    frequency: float, ppm: float
) -> None:
    # A long burst sweeps through every fractional offset.  Linear
    # interpolation lost 8 dB at a half-sample offset for a carrier at 0.375
    # cycles/sample; a band-limited resampler keeps every carrier intact.
    samples = np.exp(2j * np.pi * frequency * np.arange(60_000))
    received, diagnostics = apply_simulation_channel(
        samples, SimulationChannelConfig(sample_rate_offset_ppm=ppm)
    )

    ratio = 1.0 + ppm * 1e-6
    assert received.size == (samples.size - 1) * (1_000_000 + int(ppm)) // 1_000_000 + 1
    assert diagnostics.sample_rate_ratio == pytest.approx(ratio)
    ideal = np.exp(2j * np.pi * frequency * np.arange(received.size) / ratio)
    core = slice(32, received.size - 32)
    error = np.abs(received[core] - ideal[core])
    assert np.max(error) < 1e-3


def test_zero_sfo_is_still_an_exact_pass_through() -> None:
    samples = np.exp(2j * np.pi * 0.3 * np.arange(1000))
    received, _ = apply_simulation_channel(samples, SimulationChannelConfig())
    assert np.array_equal(received, samples)


def test_phase_noise_has_the_configured_rms_and_corner() -> None:
    samples = np.ones(400_000, dtype=complex)
    config = SimulationChannelConfig(
        phase_noise_rms_radians=0.05, phase_noise_corner_cycles_per_sample=0.002, seed=3
    )
    received, _ = apply_simulation_channel(samples, config)
    phase = np.angle(received)
    assert np.abs(received) == pytest.approx(1.0)
    assert np.std(phase) == pytest.approx(0.05, rel=0.15)
    # First-order process: correlation exp(-2 pi f_c lag).
    lag = 100
    correlation = np.mean(phase[lag:] * phase[:-lag]) / np.var(phase)
    assert correlation == pytest.approx(np.exp(-2 * np.pi * 0.002 * lag), abs=0.1)
    again, _ = apply_simulation_channel(samples, config)
    assert np.array_equal(received, again)


def test_phase_noise_does_not_change_the_noise_realization() -> None:
    samples = np.exp(2j * np.pi * 0.1 * np.arange(2000))
    plain, _ = apply_simulation_channel(samples, SimulationChannelConfig(snr_db=10.0, seed=5))
    noisy, _ = apply_simulation_channel(
        samples,
        SimulationChannelConfig(
            snr_db=10.0, seed=5, phase_noise_rms_radians=0.01,
            phase_noise_corner_cycles_per_sample=0.01,
        ),
    )
    assert np.abs(noisy - plain).max() < 0.05


def test_fading_taps_have_the_clarke_rate_and_the_configured_power() -> None:
    # One tap, Rayleigh: unit mean power over many fading cycles, and the
    # gain decorrelates on the Doppler time scale (J0(2 pi fd tau) has its
    # first zero at fd*tau = 0.383).
    doppler = 1e-3
    tone = np.ones(400_000, dtype=np.complex128)
    powers, correlations = [], []
    for seed in range(8):
        out, _ = apply_simulation_channel(
            tone, SimulationChannelConfig(taps=(1.0,), fading_doppler_cycles_per_sample=doppler,
                                          seed=seed),
        )
        powers.append(np.mean(np.abs(out) ** 2))
        lag = int(0.383 / doppler)
        correlations.append(np.mean(out[lag:] * np.conj(out[:-lag])))
    assert abs(np.mean(powers) - 1.0) < 0.15
    assert abs(np.mean(correlations)) < 0.15
    out, _ = apply_simulation_channel(
        tone, SimulationChannelConfig(taps=(1.0,), fading_doppler_cycles_per_sample=doppler))
    short_lag = int(0.02 / doppler)
    assert abs(np.mean(out[short_lag:] * np.conj(out[:-short_lag]))) > 0.9 * np.mean(np.abs(out) ** 2)


def test_rician_fading_keeps_the_line_of_sight_share() -> None:
    tone = np.ones(200_000, dtype=np.complex128)
    out, _ = apply_simulation_channel(
        tone, SimulationChannelConfig(taps=(1.0,), fading_doppler_cycles_per_sample=1e-3,
                                      fading_rician_k_db=10.0, seed=3),
    )
    # K = 10: the steady part carries 10/11 of the power.
    assert abs(np.abs(np.mean(out)) ** 2 - 10 / 11) < 0.1


def test_amplitude_ripple_and_validation() -> None:
    tone = np.ones(10_000, dtype=np.complex128)
    out, _ = apply_simulation_channel(
        tone, SimulationChannelConfig(amplitude_ripple_db=2.0,
                                      amplitude_ripple_cycles_per_sample=1e-3, seed=1),
    )
    level = 20 * np.log10(np.abs(out))
    assert level.max() == pytest.approx(2.0, abs=0.01)
    assert level.min() == pytest.approx(-2.0, abs=0.01)
    for bad in (dict(fading_doppler_cycles_per_sample=0.5),
                dict(fading_doppler_cycles_per_sample=-1e-3),
                dict(fading_rician_k_db=6.0),
                dict(amplitude_ripple_db=-1.0),
                dict(amplitude_ripple_db=1.0)):
        with pytest.raises(ValueError):
            SimulationChannelConfig(**bad)


def test_fading_off_leaves_the_static_channel_bit_identical() -> None:
    rng = np.random.default_rng(4)
    x = rng.standard_normal(5000) + 1j * rng.standard_normal(5000)
    config = SimulationChannelConfig(taps=(1.0, 0.3j, 0.1), snr_db=20.0, seed=9)
    a, _ = apply_simulation_channel(x, config)
    b = np.convolve(x, np.asarray(config.taps), mode="full")
    noise_free, _ = apply_simulation_channel(x, SimulationChannelConfig(taps=(1.0, 0.3j, 0.1)))
    assert np.array_equal(noise_free, b)
    assert a.shape == b.shape
