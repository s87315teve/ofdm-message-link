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
