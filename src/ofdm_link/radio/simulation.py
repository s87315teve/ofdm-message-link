"""Deterministic vectorized complex-baseband channel impairments."""

from __future__ import annotations

import cmath
import functools
import math
from dataclasses import dataclass
from fractions import Fraction
from numbers import Real

import numpy as np

_MAX_CACHED_CFO_SAMPLES = 100_000
# Windowed-sinc interpolator for the SFO resampler: 32 Blackman-windowed taps.
_RESAMPLER_TAPS = 32


@dataclass(frozen=True, slots=True)
class SimulationChannelConfig:
    """Parameters for one deterministic simulation-channel application.

    Positive ``sample_rate_offset_ppm`` means the receiver samples faster than
    the transmitter. ``cfo_subcarriers`` is measured in OFDM subcarrier
    spacings, so its cycles/sample value is ``cfo_subcarriers / fft_size``.
    ``snr_db=None`` disables AWGN and makes the defaults an exact pass-through.

    ``phase_noise_rms_radians`` adds the oscillators' phase noise (both ends
    lumped) as a stationary Gaussian phase with that rms whose spectrum is
    flat up to ``phase_noise_corner_cycles_per_sample`` and falls 20 dB per
    decade above it (a first-order process, the shape of a PLL-locked
    synthesizer seen through its loop).  A corner well below the subcarrier
    spacing makes the phase common to each OFDM symbol (pilots can track
    it); a corner near or above it leaves inter-carrier interference.

    ``fading_doppler_cycles_per_sample`` > 0 makes the channel change within
    the burst: every tap fades with a Clarke/Jakes spectrum of that maximum
    Doppler (sum of 16 sinusoids, own random stream ``[seed, 2]``), ``taps``
    giving each tap's rms amplitude.  ``fading_rician_k_db`` (None =
    Rayleigh everywhere) keeps that share of the first tap's power as a
    steady line-of-sight part.  ``amplitude_ripple_db`` > 0 multiplies the
    signal by ``10 ** (ripple * sin(2 pi f n + phase) / 20)`` with
    ``f = amplitude_ripple_cycles_per_sample`` and a phase drawn from
    ``[seed, 3]``: a flat fade that rises and falls within the burst.
    Both act where the static taps do, before SFO, CFO and noise.
    """

    amplitude_gain: float = 1.0
    phase_offset_radians: float = 0.0
    taps: tuple[complex, ...] = (1.0 + 0.0j,)
    sample_rate_offset_ppm: float = 0.0
    cfo_subcarriers: float = 0.0
    fft_size: int = 64
    snr_db: float | None = None
    seed: int = 0
    phase_noise_rms_radians: float = 0.0
    phase_noise_corner_cycles_per_sample: float = 0.0
    fading_doppler_cycles_per_sample: float = 0.0
    fading_rician_k_db: float | None = None
    amplitude_ripple_db: float = 0.0
    amplitude_ripple_cycles_per_sample: float = 0.0

    def __post_init__(self) -> None:
        amplitude_gain = _finite_real("amplitude_gain", self.amplitude_gain)
        if amplitude_gain < 0.0:
            raise ValueError("amplitude_gain must be non-negative")
        _finite_real("phase_offset_radians", self.phase_offset_radians)
        if type(self.taps) is not tuple:
            raise TypeError("taps must be a tuple")
        if not self.taps:
            raise ValueError("taps must not be empty")
        if any(not _is_finite_complex(tap) for tap in self.taps):
            raise ValueError("taps must contain only finite complex values")
        sample_rate_offset_ppm = _finite_real(
            "sample_rate_offset_ppm", self.sample_rate_offset_ppm
        )
        if 1.0 + sample_rate_offset_ppm * 1e-6 <= 0.0:
            raise ValueError("sample_rate_offset_ppm must produce a positive sample rate")
        _finite_real("cfo_subcarriers", self.cfo_subcarriers)
        if type(self.fft_size) is not int or self.fft_size <= 0:
            raise ValueError("fft_size must be a positive integer")
        if self.snr_db is not None:
            _finite_real("snr_db", self.snr_db)
        if type(self.seed) is not int or self.seed < 0:
            raise ValueError("seed must be a non-negative integer")
        if _finite_real("phase_noise_rms_radians", self.phase_noise_rms_radians) < 0.0:
            raise ValueError("phase_noise_rms_radians must be non-negative")
        corner = _finite_real(
            "phase_noise_corner_cycles_per_sample", self.phase_noise_corner_cycles_per_sample
        )
        if self.phase_noise_rms_radians > 0.0 and not 0.0 < corner < 0.5:
            raise ValueError("phase_noise_corner_cycles_per_sample must be in (0, 0.5)")
        doppler = _finite_real(
            "fading_doppler_cycles_per_sample", self.fading_doppler_cycles_per_sample
        )
        if not 0.0 <= doppler < 0.5:
            raise ValueError("fading_doppler_cycles_per_sample must be in [0, 0.5)")
        if self.fading_rician_k_db is not None:
            _finite_real("fading_rician_k_db", self.fading_rician_k_db)
            if doppler == 0.0:
                raise ValueError("fading_rician_k_db needs a fading Doppler")
        if _finite_real("amplitude_ripple_db", self.amplitude_ripple_db) < 0.0:
            raise ValueError("amplitude_ripple_db must be non-negative")
        ripple_rate = _finite_real(
            "amplitude_ripple_cycles_per_sample", self.amplitude_ripple_cycles_per_sample
        )
        if self.amplitude_ripple_db > 0.0 and not 0.0 < ripple_rate < 0.5:
            raise ValueError("amplitude_ripple_cycles_per_sample must be in (0, 0.5)")


@dataclass(frozen=True, slots=True)
class SimulationChannelDiagnostics:
    """Observable values produced while applying the simulated channel.

    ``noise_power`` is the configured complex AWGN variance
    :math:`E[|n|^2]`. ``measured_noise_power`` is the finite seeded
    realization measured before it is added to the signal.
    """

    input_samples: int
    output_samples: int
    sample_rate_ratio: float
    normalized_cfo_cycles_per_sample: float
    signal_power: float
    noise_power: float
    measured_noise_power: float
    measured_snr_db: float | None
    seed: int


def apply_simulation_channel(
    samples: np.ndarray,
    config: SimulationChannelConfig,
) -> tuple[np.ndarray, SimulationChannelDiagnostics]:
    """Apply impairments and return a new complex128 vector plus diagnostics.

    Operations have a stable order: complex scalar gain, full FIR convolution,
    band-limited (windowed-sinc) SFO resampling, CFO rotation, phase noise,
    then complex AWGN. For an FIR/SFO input of length ``N``, resampling returns
    ``floor((N - 1) * (1 + sfo_ppm / 1e6)) + 1`` samples. The local seeded RNG
    never reads or modifies NumPy's process-global RNG state.

    The resampler used to interpolate linearly, which at a half-sample offset
    attenuates a carrier at 0.375 cycles/sample by 8 dB and adds as much
    distortion; a long burst sweeps through every offset, so SFO simulations
    were pessimistic for reasons a real radio does not share.
    """

    if not isinstance(config, SimulationChannelConfig):
        raise TypeError("config must be SimulationChannelConfig")
    try:
        input_samples = np.asarray(samples, dtype=np.complex128)
    except (TypeError, ValueError) as error:
        raise TypeError("samples must contain complex numeric values") from error
    if input_samples.ndim != 1:
        raise ValueError("samples must be one-dimensional")
    if input_samples.size == 0:
        raise ValueError("samples must not be empty")
    if not np.isfinite(input_samples).all():
        raise ValueError("samples must contain only finite values")
    output = input_samples.copy()
    if config.amplitude_gain != 1.0 or config.phase_offset_radians != 0.0:
        output *= cmath.rect(config.amplitude_gain, config.phase_offset_radians)
    if config.amplitude_ripple_db > 0.0:
        output *= _amplitude_ripple(len(output), config)
    if config.fading_doppler_cycles_per_sample > 0.0:
        output = _fading_convolution(output, config)
    elif config.taps != (1.0 + 0.0j,):
        output = np.convolve(output, np.asarray(config.taps, dtype=np.complex128), mode="full")
    sample_rate_ratio = 1.0 + config.sample_rate_offset_ppm * 1e-6
    if config.sample_rate_offset_ppm != 0.0:
        exact_ratio = Fraction(1) + Fraction(str(config.sample_rate_offset_ppm)) / 1_000_000
        output_length = (len(output) - 1) * exact_ratio.numerator // exact_ratio.denominator + 1
        source_positions = np.arange(output_length, dtype=np.float64) / sample_rate_ratio
        output = _band_limited_resample(output, source_positions)
    normalized_cfo = config.cfo_subcarriers / config.fft_size
    if config.cfo_subcarriers != 0.0:
        output *= _cfo_rotation(len(output), normalized_cfo)
    if config.phase_noise_rms_radians > 0.0:
        output *= np.exp(1j * _phase_noise(len(output), config))
    signal_power = float(np.mean(np.abs(output) ** 2))
    if not math.isfinite(signal_power):
        raise ValueError("channel impairments produced non-finite signal power")
    noise_power = 0.0
    measured_noise_power = 0.0
    measured_snr_db = None
    if config.snr_db is not None:
        if signal_power <= 0.0:
            raise ValueError("requested SNR requires positive signal power")
        try:
            noise_power = signal_power * math.pow(10.0, -config.snr_db / 10.0)
        except OverflowError as error:
            raise ValueError(
                "derived complex noise variance must be positive and finite"
            ) from error
        if not math.isfinite(noise_power) or noise_power <= 0.0:
            raise ValueError("derived complex noise variance must be positive and finite")
        noise_scale = np.sqrt(noise_power / 2.0)
        generator = np.random.default_rng(config.seed)
        noise = noise_scale * (
            generator.standard_normal(len(output))
            + 1j * generator.standard_normal(len(output))
        )
        measured_noise_power = float(np.mean(np.abs(noise) ** 2))
        if not math.isfinite(measured_noise_power) or measured_noise_power <= 0.0:
            raise ValueError("measured complex noise variance must be positive and finite")
        measured_snr_db = 10.0 * math.log10(signal_power / measured_noise_power)
        output += noise
    diagnostics = SimulationChannelDiagnostics(
        input_samples=len(input_samples),
        output_samples=len(output),
        sample_rate_ratio=sample_rate_ratio,
        normalized_cfo_cycles_per_sample=normalized_cfo,
        signal_power=signal_power,
        noise_power=noise_power,
        measured_noise_power=measured_noise_power,
        measured_snr_db=measured_snr_db,
        seed=config.seed,
    )
    return output, diagnostics


def _band_limited_resample(samples: np.ndarray, positions: np.ndarray) -> np.ndarray:
    """Evaluate ``samples`` at fractional ``positions`` with a windowed sinc.

    Samples outside the input count as zero, so the ends taper over half the
    filter length instead of being extrapolated.  The loop runs over the 32
    taps, each a vectorized pass over every output sample.
    """

    half = _RESAMPLER_TAPS // 2
    base = np.floor(positions).astype(np.int64)
    fraction = positions - base
    padded = np.concatenate((np.zeros(half), samples, np.zeros(half + 1)))
    output = np.zeros(positions.size, dtype=np.complex128)
    for k in range(-half + 1, half + 1):
        distance = k - fraction
        phase = np.pi * distance / half
        window = 0.42 + 0.5 * np.cos(phase) + 0.08 * np.cos(2.0 * phase)
        output += np.sinc(distance) * window * padded[base + k + half]
    return output


def _phase_noise(sample_count: int, config: SimulationChannelConfig) -> np.ndarray:
    """First-order Gauss-Markov phase, stationary from the first sample.

    Its own random stream (``[seed, 1]``), so switching phase noise on does
    not change the AWGN realization.
    """

    generator = np.random.default_rng([config.seed, 1])
    pole = math.exp(-2.0 * math.pi * config.phase_noise_corner_cycles_per_sample)
    drive = generator.standard_normal(sample_count) * (
        config.phase_noise_rms_radians * math.sqrt(1.0 - pole * pole)
    )
    phase = np.empty(sample_count)
    value = generator.standard_normal() * config.phase_noise_rms_radians
    for index, step in enumerate(drive.tolist()):
        value = pole * value + step
        phase[index] = value
    return phase


# Sinusoids per fading tap, and the spacing of the samples the fading is
# computed at (linear interpolation in between: at 0.5e-4 cycles/sample, 215 Hz
# at 10 MS/s, the tap moves by 0.02 rad over 64 samples).
_FADING_SINUSOIDS = 16
_FADING_GRID = 64


def _fading_convolution(samples: np.ndarray, config: SimulationChannelConfig) -> np.ndarray:
    """Full convolution with taps that fade in time (Clarke spectrum, sum of sinusoids)."""

    generator = np.random.default_rng([config.seed, 2])
    taps = np.asarray(config.taps, dtype=np.complex128)
    output_length = samples.size + taps.size - 1
    grid = np.arange(0, output_length + _FADING_GRID, _FADING_GRID, dtype=np.float64)
    arrival = generator.uniform(0.0, 2.0 * np.pi, (taps.size, _FADING_SINUSOIDS))
    start = generator.uniform(0.0, 2.0 * np.pi, (taps.size, _FADING_SINUSOIDS))
    frequency = 2.0 * np.pi * config.fading_doppler_cycles_per_sample * np.cos(arrival)
    diffuse = np.exp(1j * (frequency[:, :, None] * grid[None, None, :] + start[:, :, None]))
    fading = diffuse.sum(axis=1) / math.sqrt(_FADING_SINUSOIDS)
    if config.fading_rician_k_db is not None:
        k = 10.0 ** (config.fading_rician_k_db / 10.0)
        line_of_sight = cmath.exp(1j * generator.uniform(0.0, 2.0 * np.pi))
        fading[0] = math.sqrt(k / (k + 1.0)) * line_of_sight + math.sqrt(1.0 / (k + 1.0)) * fading[0]
    position = np.arange(output_length, dtype=np.float64)
    output = np.zeros(output_length, dtype=np.complex128)
    for index, tap in enumerate(taps):
        if tap == 0:
            continue
        gain = np.interp(position, grid, fading[index].real) + 1j * np.interp(
            position, grid, fading[index].imag
        )
        output[index : index + samples.size] += tap * gain[index : index + samples.size] * samples
    return output


def _amplitude_ripple(sample_count: int, config: SimulationChannelConfig) -> np.ndarray:
    phase = np.random.default_rng([config.seed, 3]).uniform(0.0, 2.0 * np.pi)
    angle = 2.0 * np.pi * config.amplitude_ripple_cycles_per_sample * np.arange(sample_count) + phase
    return 10.0 ** (config.amplitude_ripple_db * np.sin(angle) / 20.0)


def _cfo_rotation(sample_count: int, normalized_cfo: float) -> np.ndarray:
    if sample_count <= _MAX_CACHED_CFO_SAMPLES:
        return _cached_cfo_rotation(sample_count, normalized_cfo)
    return _make_cfo_rotation(sample_count, normalized_cfo)


@functools.lru_cache(maxsize=8)
def _cached_cfo_rotation(sample_count: int, normalized_cfo: float) -> np.ndarray:
    return _make_cfo_rotation(sample_count, normalized_cfo)


def _make_cfo_rotation(sample_count: int, normalized_cfo: float) -> np.ndarray:
    rotation = np.exp(
        2j * np.pi * normalized_cfo * np.arange(sample_count, dtype=np.float64)
    )
    rotation.setflags(write=False)
    return rotation


def _finite_real(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{name} must be a real number")
    converted = float(value)
    if not math.isfinite(converted):
        raise ValueError(f"{name} must be finite")
    return converted


def _is_finite_complex(value: object) -> bool:
    if isinstance(value, bool):
        return False
    try:
        converted = complex(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(converted.real) and math.isfinite(converted.imag)
