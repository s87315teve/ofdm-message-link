"""Aligned OFDM channel estimation and bounded pilot tracking.

This module deliberately starts after burst acquisition and CFO correction.  It
estimates a static frequency response from one known long-training symbol, then
uses payload pilots to remove common phase error and a linear phase ramp from
each already-aligned OFDM symbol. Payload callers can also request a bounded
quadratic log-magnitude correction for time-varying passband droop.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import ArrayLike, NDArray

from ._arrays import all_finite
from .ofdm import OfdmNumerology, pilot_symbols


class ChannelEstimationError(ValueError):
    """Raised when aligned channel-estimation inputs are unusable."""


# Fixed v1 BPSK long-training values in ascending signed-carrier order.  The
# values cover all 52 active carriers; they do not depend on a library PRNG.
_TRAINING_BPSK_V1 = (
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
)

_DEFAULT_NUMEROLOGY = OfdmNumerology()
_MIN_USABLE_MAGNITUDE = 1e-8


@dataclass(frozen=True, slots=True)
class TrainingSymbol:
    """One immutable CP-prefixed training symbol and its active references."""

    samples: NDArray[np.complex64]
    active_symbols: NDArray[np.complex64]

    def __post_init__(self) -> None:
        samples = _frozen_complex_array(self.samples, "samples", ndim=1)
        references = _frozen_complex_array(
            self.active_symbols,
            "active_symbols",
            ndim=1,
            minimum_magnitude=_MIN_USABLE_MAGNITUDE,
        )
        if samples.size == 0 or references.size == 0:
            raise ChannelEstimationError("training arrays must not be empty")
        object.__setattr__(self, "samples", samples)
        object.__setattr__(self, "active_symbols", references)


@dataclass(frozen=True, slots=True)
class ChannelEstimate:
    """Immutable frequency response ordered by ``active_carriers``."""

    coefficients: NDArray[np.complex64]
    active_carriers: tuple[int, ...]

    def __post_init__(self) -> None:
        carriers = tuple(self.active_carriers)
        if not carriers or any(type(carrier) is not int for carrier in carriers):
            raise ChannelEstimationError("active_carriers must contain integers")
        if tuple(sorted(set(carriers))) != carriers or 0 in carriers:
            raise ChannelEstimationError(
                "active_carriers must be unique, ascending, and exclude DC"
            )
        coefficients = _frozen_complex_array(
            self.coefficients,
            "coefficients",
            ndim=1,
            minimum_magnitude=_MIN_USABLE_MAGNITUDE,
        )
        if coefficients.size != len(carriers):
            raise ChannelEstimationError(
                "coefficients must contain one value per active carrier"
            )
        object.__setattr__(self, "coefficients", coefficients)
        object.__setattr__(self, "active_carriers", carriers)


@dataclass(frozen=True, slots=True)
class PilotMagnitudeDiagnostics:
    """Bounded summary of optional per-symbol pilot magnitude correction."""

    enabled: bool
    pilot_magnitude_min: float
    pilot_magnitude_max: float
    correction_gain_min: float
    correction_gain_max: float
    log_magnitude_fit_rmse_p95: float
    log_magnitude_fit_rmse_max: float
    clamp_count: int
    fallback_count: int

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ChannelEstimationError("magnitude diagnostics enabled must be a bool")
        finite_values = (
            self.pilot_magnitude_min,
            self.pilot_magnitude_max,
            self.correction_gain_min,
            self.correction_gain_max,
            self.log_magnitude_fit_rmse_p95,
            self.log_magnitude_fit_rmse_max,
        )
        if not np.all(np.isfinite(finite_values)):
            raise ChannelEstimationError("magnitude diagnostics must be finite")
        if self.pilot_magnitude_min < 0 or self.pilot_magnitude_max < 0:
            raise ChannelEstimationError("pilot magnitudes must be non-negative")
        if self.correction_gain_min <= 0 or self.correction_gain_max <= 0:
            raise ChannelEstimationError("magnitude correction gains must be positive")
        if type(self.clamp_count) is not int or self.clamp_count < 0:
            raise ChannelEstimationError("clamp_count must be a non-negative integer")
        if type(self.fallback_count) is not int or self.fallback_count < 0:
            raise ChannelEstimationError("fallback_count must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class EqualizedBatch:
    """Pilot-corrected data symbols and phase diagnostics for an OFDM batch."""

    data_symbols: NDArray[np.complex64]
    noise_enhancement: NDArray[np.float64]
    common_phase_rad: NDArray[np.float64]
    phase_slope_rad_per_carrier: NDArray[np.float64]
    magnitude_diagnostics: PilotMagnitudeDiagnostics

    def __post_init__(self) -> None:
        data = _frozen_complex_array(self.data_symbols, "data_symbols", ndim=2)
        noise_enhancement = _frozen_positive_array(
            self.noise_enhancement,
            "noise_enhancement",
            shape=data.shape,
        )
        common_phase = _frozen_real_vector(self.common_phase_rad, "common_phase_rad")
        slope = _frozen_real_vector(
            self.phase_slope_rad_per_carrier,
            "phase_slope_rad_per_carrier",
        )
        if data.shape[0] == 0 or data.shape[1] == 0:
            raise ChannelEstimationError("data_symbols must not be empty")
        if common_phase.size != data.shape[0] or slope.size != data.shape[0]:
            raise ChannelEstimationError(
                "phase diagnostics must contain one value per OFDM symbol"
            )
        if not isinstance(self.magnitude_diagnostics, PilotMagnitudeDiagnostics):
            raise ChannelEstimationError(
                "magnitude_diagnostics must be PilotMagnitudeDiagnostics"
            )
        object.__setattr__(self, "data_symbols", data)
        object.__setattr__(self, "noise_enhancement", noise_enhancement)
        object.__setattr__(self, "common_phase_rad", common_phase)
        object.__setattr__(self, "phase_slope_rad_per_carrier", slope)

    def post_equalization_noise_variance(
        self,
        input_complex_noise_variance: float,
    ) -> NDArray[np.float64]:
        """Propagate one pre-FFT complex AWGN variance to every DATA symbol."""

        variance = _positive_finite_scalar(
            input_complex_noise_variance,
            "input complex noise variance",
        )
        # The product is already a fresh array this method owns, so copying
        # it again only duplicated a full DATA-carrier grid per burst.
        result = self.noise_enhancement * variance
        if not np.all(np.isfinite(result)) or np.any(result <= 0.0):
            raise ChannelEstimationError(
                "post-equalization noise variance must be positive and finite"
            )
        result.setflags(write=False)
        return result


def generate_training_symbol(
    numerology: OfdmNumerology = _DEFAULT_NUMEROLOGY,
) -> TrainingSymbol:
    """Generate the deterministic v1 BPSK long-training OFDM symbol.

    Every active carrier is nonzero.  Guard carriers and DC remain zero, and
    the returned time-domain symbol includes one cyclic prefix.
    """

    _require_numerology(numerology)
    references = np.asarray(_TRAINING_BPSK_V1, dtype=np.complex64)
    if references.size != len(numerology.active_carriers):
        raise ChannelEstimationError(
            "training sequence length does not match the active carrier allocation"
        )

    grid = np.zeros(numerology.fft_size, dtype=np.complex64)
    active_bins = np.asarray(numerology.active_carriers) % numerology.fft_size
    grid[active_bins] = references
    useful = np.fft.ifft(grid, norm="ortho")
    samples = np.concatenate((useful[-numerology.cp_length :], useful))
    return TrainingSymbol(samples=samples, active_symbols=references)


def estimate_channel(
    received_training_symbol: ArrayLike,
    numerology: OfdmNumerology = _DEFAULT_NUMEROLOGY,
    *,
    reference_active_symbols: ArrayLike | None = None,
    minimum_reference_magnitude: float = 1e-6,
) -> ChannelEstimate:
    """Estimate one coefficient per active carrier from one aligned symbol.

    ``reference_active_symbols`` is in ascending signed-carrier order.  When it
    is omitted, the deterministic v1 long-training values are used.
    """

    _require_numerology(numerology)
    minimum = _positive_finite_scalar(
        minimum_reference_magnitude,
        "minimum_reference_magnitude",
    )
    block_length = numerology.fft_size + numerology.cp_length
    received = _as_complex_array(received_training_symbol, "received_training_symbol")
    if received.ndim != 1 or received.size != block_length:
        raise ChannelEstimationError(
            f"received_training_symbol must contain exactly {block_length} samples"
        )

    if reference_active_symbols is None:
        references = np.asarray(_TRAINING_BPSK_V1, dtype=np.complex64)
    else:
        references = _as_complex_array(
            reference_active_symbols,
            "reference_active_symbols",
        )
    active_count = len(numerology.active_carriers)
    if references.ndim != 1 or references.size != active_count:
        raise ChannelEstimationError(
            "reference_active_symbols must contain one value per active carrier "
            f"({active_count})"
        )
    if np.any(np.abs(references) < minimum):
        raise ChannelEstimationError(
            "reference_active_symbols contains a zero or low-power reference"
        )

    useful = received[numerology.cp_length :]
    grid = np.fft.fft(useful, norm="ortho")
    active_bins = np.asarray(numerology.active_carriers) % numerology.fft_size
    coefficients = grid[active_bins] / references
    return ChannelEstimate(coefficients, numerology.active_carriers)


# How far before the FFT window a smoothed channel may reach.  Acquisition
# lands on the strongest correlation, so a few samples of pre-cursor cover the
# filter skirt ahead of it; the cyclic prefix bounds the far end.
SMOOTHING_PRECURSOR_TAPS = 4
# The smoothed estimate is kept only while what it leaves out looks like noise.
# The residual rests on 32 complex degrees of freedom and the preamble's
# in-band estimate on 26, so their ratio is F(64, 52)-distributed and exceeds
# 3 by chance about 4 times in 100 000 bursts; a false fallback costs only
# that burst's smoothing.  Both estimates are in band, so a receiver whose
# noise is not white does not tip the comparison.
SMOOTHING_RESIDUAL_LIMIT = 3.0


@dataclass(frozen=True, slots=True)
class RefinedChannel:
    """A channel estimate and the noise variance that goes with it.

    ``noise_variance`` is the complex noise variance per sample, which with the
    unitary FFT is also the noise variance on every carrier.  ``smoothed`` says
    whether ``estimate`` is the delay-limited fit or the raw per-carrier
    least-squares estimate it fell back to.
    """

    estimate: ChannelEstimate
    noise_variance: float
    smoothed: bool


def refine_channel_estimate(
    least_squares: ChannelEstimate,
    numerology: OfdmNumerology = _DEFAULT_NUMEROLOGY,
    *,
    preamble_noise_variance: float | None = None,
    preamble_degrees_of_freedom: int | None = None,
    averaged_symbols: int = 1,
    select_delay_window: bool = False,
) -> RefinedChannel:
    """Fit a delay-limited channel to one training symbol and estimate noise.

    A channel whose impulse response fits inside the cyclic prefix has at most
    ``SMOOTHING_PRECURSOR_TAPS + cp_length`` taps, fewer than the active
    carriers that measure it.  Projecting the per-carrier least-squares
    estimate onto those taps keeps the channel and discards the part of the
    noise outside them -- 20 of 52 dimensions with the default numerology, so
    the estimation error falls by about 4 dB.  What the projection discards is
    noise too, which gives a second variance estimate from the training symbol.

    ``preamble_noise_variance`` comes from the repeated preamble halves,
    measured on the same carriers (:func:`~ofdm_link.phy.sync.measure_preamble`).
    The two are pooled by their degrees of freedom.  When the residual exceeds the
    preamble estimate by ``SMOOTHING_RESIDUAL_LIMIT``, the channel does not fit
    the delay window -- a timing error, or a delay spread longer than the
    prefix -- so the raw estimate is kept and only the preamble variance used.

    ``averaged_symbols`` is how many training symbols ``least_squares``
    averages (2 for the v5 LTF pair).  Its noise per carrier is then the
    per-sample variance divided by that count, so the residual is scaled back
    up before it is compared or pooled; the returned ``noise_variance`` is
    always per sample.  With the default 1 nothing changes.

    ``select_delay_window`` (needs ``preamble_noise_variance``) then keeps
    the shortest window of :data:`DELAY_WINDOW_LAST_LAGS` whose discarded
    taps hold no more than noise: the energy the full window captures beyond
    it, over the preamble's noise per estimate, is Gamma(dropped taps)
    distributed when those taps are empty, and the window is refused above
    its :data:`DELAY_WINDOW_SIGNIFICANCE` point.  A real path there is
    therefore kept unless it is weaker than the noise the shorter window
    removes.  The residual test and the returned noise variance stay those
    of the full window.
    """

    _require_numerology(numerology)
    if not isinstance(least_squares, ChannelEstimate):
        raise ChannelEstimationError("least_squares must be a ChannelEstimate")
    if least_squares.active_carriers != numerology.active_carriers:
        raise ChannelEstimationError(
            "least_squares active carriers do not match numerology"
        )
    if preamble_noise_variance is not None:
        preamble_noise_variance = _positive_finite_scalar(
            preamble_noise_variance,
            "preamble_noise_variance",
        )
        if preamble_degrees_of_freedom is None:
            preamble_degrees_of_freedom = numerology.fft_size // 2
        if type(preamble_degrees_of_freedom) is not int or preamble_degrees_of_freedom < 1:
            raise ChannelEstimationError(
                "preamble_degrees_of_freedom must be a positive integer"
            )

    if type(averaged_symbols) is not int or averaged_symbols < 1:
        raise ChannelEstimationError("averaged_symbols must be a positive integer")

    projection, residual_dof = _smoothing_projection(numerology)
    measured = least_squares.coefficients.astype(np.complex128)
    smoothed = projection @ measured
    residual = measured - smoothed
    residual_variance = float(np.vdot(residual, residual).real) / residual_dof
    if averaged_symbols != 1:
        residual_variance *= averaged_symbols

    if preamble_noise_variance is None:
        if not residual_variance > 0.0:
            # A noiseless training symbol: nothing to weigh, nothing to clip.
            residual_variance = float(np.mean(np.abs(measured) ** 2)) * 1e-6
        return RefinedChannel(
            ChannelEstimate(smoothed.astype(np.complex64), least_squares.active_carriers),
            residual_variance,
            True,
        )
    if residual_variance > SMOOTHING_RESIDUAL_LIMIT * preamble_noise_variance:
        return RefinedChannel(least_squares, preamble_noise_variance, False)
    if type(select_delay_window) is not bool:
        raise ChannelEstimationError("select_delay_window must be a bool")
    if select_delay_window:
        smoothed = _shortest_delay_window(
            measured, smoothed, numerology, preamble_noise_variance / averaged_symbols
        )
    pooled = (
        preamble_degrees_of_freedom * preamble_noise_variance
        + residual_dof * residual_variance
    ) / (preamble_degrees_of_freedom + residual_dof)
    return RefinedChannel(
        ChannelEstimate(smoothed.astype(np.complex64), least_squares.active_carriers),
        pooled,
        True,
    )


# Candidate ends (exclusive) of the payload channel's delay window, shortest
# first; the full window ends at the cyclic prefix.  8 to 20 taps of 100 ns
# at 10 MS/s: 0.4 to 1.6 us of delay after the precursor.
DELAY_WINDOW_LAST_LAGS = (4, 8, 12)
# Gamma upper-tail point per dropped tap count (1 % false refusals of a
# window whose dropped taps are empty): scipy.stats.gamma.ppf(0.99, k).
DELAY_WINDOW_SIGNIFICANCE = 0.01
_GAMMA_99 = {4: 10.0451, 8: 16.0, 12: 21.4899}


def _shortest_delay_window(
    measured: NDArray[np.complex128],
    full: NDArray[np.complex128],
    numerology: OfdmNumerology,
    noise_per_estimate: float,
) -> NDArray[np.complex128]:
    """The fit of the shortest window whose dropped taps look like noise, else ``full``."""

    full_taps = SMOOTHING_PRECURSOR_TAPS + numerology.cp_length
    for last_lag in DELAY_WINDOW_LAST_LAGS:
        if last_lag >= numerology.cp_length:
            break
        projection, _ = _smoothing_projection(numerology, last_lag)
        fitted = projection @ measured
        dropped = full_taps - (SMOOTHING_PRECURSOR_TAPS + last_lag)
        extra = float(np.vdot(full - fitted, full - fitted).real) / noise_per_estimate
        if extra <= _GAMMA_99[dropped]:
            return fitted
    return full


@lru_cache(maxsize=16)
def _smoothing_projection(
    numerology: OfdmNumerology,
    last_lag: int | None = None,
) -> tuple[NDArray[np.complex128], int]:
    """Projection onto delay-limited responses, and the residual's dimension.

    The window runs from ``-SMOOTHING_PRECURSOR_TAPS`` to ``last_lag``
    (exclusive), by default the cyclic prefix length.
    """

    carriers = np.asarray(numerology.active_carriers, dtype=np.float64)
    lags = np.arange(
        -SMOOTHING_PRECURSOR_TAPS,
        numerology.cp_length if last_lag is None else last_lag,
        dtype=np.float64,
    )
    if lags.size >= carriers.size:
        raise ChannelEstimationError(
            "the delay window must have fewer taps than there are active carriers"
        )
    basis = np.exp(-2j * np.pi * np.outer(carriers, lags) / numerology.fft_size)
    projection = basis @ np.linalg.pinv(basis)
    projection.setflags(write=False)
    return projection, int(carriers.size - lags.size)


def equalize_with_pilots(
    received_samples: ArrayLike,
    channel_estimate: ChannelEstimate,
    numerology: OfdmNumerology = _DEFAULT_NUMEROLOGY,
    *,
    first_symbol_index: int = 0,
    pilot_version: int = 1,
    minimum_pilot_magnitude: float = 1e-6,
    correct_pilot_magnitude: bool = False,
    minimum_magnitude_fit_pilot: float = 0.25,
    maximum_magnitude_correction_gain: float = 2.0,
    common_phase_only: bool = False,
    track_slope_in_time: bool = False,
    burst_pilot_model: bool = False,
    slope_steps_rad_per_carrier: ArrayLike | None = None,
) -> EqualizedBatch:
    """Equalize an aligned batch and remove pilot-derived phase ramps.

    The input is a flat sequence of complete CP-prefixed symbols.  Pilot phase
    is unwrapped across signed carrier number, fitted to ``cpe + slope * k``,
    and removed from all active carriers independently for each OFDM symbol.
    The slope is a timing/SFO phase-ramp diagnostic, not an SFO control loop.
    When ``correct_pilot_magnitude`` is true, a quadratic log-magnitude model
    fitted to the four pilots also compensates bounded, time-varying passband
    droop.  Header callers keep that optional correction disabled.

    ``common_phase_only`` fits only the common phase, as the channel-power
    weighted mean of the pilot rotations, and reports a zero slope.  It is
    for symbols right after a fresh channel estimate (the v5 SIG): there the
    timing is exact, so the slope term only adds noise, and at the SIG's
    operating SNR -- around 3 dB per carrier -- unwrapping and fitting a line
    through four noisy pilot phases cost about 3 dB of SIG robustness in
    simulation.  The weighting keeps a faded pilot from steering the phase.

    ``track_slope_in_time`` unwraps each symbol's pilot phases relative to
    the slope predicted for it from the symbols before (a line fitted to
    their slopes) instead of from zero.  Pilots 14 carriers apart make the
    across-carrier unwrap ambiguous beyond pi/14 rad/carrier -- 2.3 samples
    of timing drift -- so a long burst's slope wraps and the sample-clock
    estimate built on it aliases; along time it never comes close, because
    the slope moves by less than 0.003 rad/carrier per symbol at 50 ppm.

    ``burst_pilot_model`` (needs ``track_slope_in_time``) fits the pilots of
    the whole batch at once instead of symbol by symbol, because four pilots
    per symbol are too few to fit anything but a common phase without adding
    their own noise to every carrier:

    * the phase slope is one straight line in time, the shape a timing
      offset plus a sample-clock offset gives.  ``slope_steps_rad_per_carrier``
      are known per-symbol steps added on top of it (the ``2 pi d / N``
      ramp of a window moved by ``d`` whole samples);
    * the common phase stays per symbol -- phase noise moves it from one
      symbol to the next -- as the mean pilot rotation weighted by the
      pilots' channel power at that symbol (the LTF's times the pilot's own
      change since), so a faded pilot does not steer it;
    * the slope may also wander slowly around the line, and the optional
      magnitude correction is a quadratic log-magnitude across carriers;
      both are fitted per symbol to the pilots of a sliding window of 33
      symbols (weighted the same way), so a channel that changes within a
      burst is followed and a static one is still averaged over many pilots.
    """

    _require_numerology(numerology)
    if not isinstance(channel_estimate, ChannelEstimate):
        raise ChannelEstimationError("channel_estimate must be a ChannelEstimate")
    if channel_estimate.active_carriers != numerology.active_carriers:
        raise ChannelEstimationError(
            "channel_estimate active carriers do not match numerology"
        )
    minimum = _positive_finite_scalar(
        minimum_pilot_magnitude,
        "minimum_pilot_magnitude",
    )
    fit_minimum = _positive_finite_scalar(
        minimum_magnitude_fit_pilot,
        "minimum_magnitude_fit_pilot",
    )
    maximum_gain = _positive_finite_scalar(
        maximum_magnitude_correction_gain,
        "maximum_magnitude_correction_gain",
    )
    if maximum_gain < 1.0:
        raise ChannelEstimationError(
            "maximum_magnitude_correction_gain must be at least 1"
        )
    if type(correct_pilot_magnitude) is not bool:
        raise ChannelEstimationError("correct_pilot_magnitude must be a bool")
    if type(first_symbol_index) is not int or first_symbol_index < 0:
        raise ChannelEstimationError("first_symbol_index must be a non-negative integer")
    if type(common_phase_only) is not bool:
        raise ChannelEstimationError("common_phase_only must be a bool")
    if type(track_slope_in_time) is not bool:
        raise ChannelEstimationError("track_slope_in_time must be a bool")
    if common_phase_only and track_slope_in_time:
        raise ChannelEstimationError("common_phase_only fits no slope to track")
    if type(burst_pilot_model) is not bool:
        raise ChannelEstimationError("burst_pilot_model must be a bool")
    if burst_pilot_model and not track_slope_in_time:
        raise ChannelEstimationError("burst_pilot_model needs track_slope_in_time")
    if slope_steps_rad_per_carrier is not None and not burst_pilot_model:
        raise ChannelEstimationError("slope steps apply to the burst pilot model only")

    received = _as_complex_array(received_samples, "received_samples")
    block_length = numerology.fft_size + numerology.cp_length
    if received.ndim != 1 or received.size == 0 or received.size % block_length:
        raise ChannelEstimationError(
            f"received_samples length must be a positive multiple of {block_length}"
        )

    blocks = received.reshape(-1, block_length)
    useful = blocks[:, numerology.cp_length :]
    grid = np.fft.fft(useful, axis=1, norm="ortho")
    indices = _numerology_indices(numerology)
    active_carriers = indices.active_carriers
    equalized = (
        grid[:, indices.active_bins]
        / channel_estimate.coefficients[np.newaxis, :]
    )

    received_pilots = equalized[:, indices.pilot_indices]
    if np.any(np.abs(received_pilots) < minimum):
        raise ChannelEstimationError("received pilot contains a zero or low-power value")
    expected_pilots = pilot_symbols(
        blocks.shape[0],
        first_symbol_index=first_symbol_index,
        version=pilot_version,
    )
    residual = received_pilots / expected_pilots

    # Unwrap in increasing carrier order even if a custom numerology listed its
    # pilots in another order.  All operations remain batch-vectorized.
    pilot_order = indices.pilot_order
    if common_phase_only:
        pilot_power = np.abs(channel_estimate.coefficients[indices.pilot_indices]) ** 2
        common_phase = np.angle(residual @ pilot_power)
        slope = np.zeros_like(common_phase)
    elif burst_pilot_model:
        steps = (
            np.zeros(blocks.shape[0])
            if slope_steps_rad_per_carrier is None
            else _frozen_real_vector(slope_steps_rad_per_carrier, "slope steps")
        )
        if steps.size != blocks.shape[0]:
            raise ChannelEstimationError("slope steps need one value per OFDM symbol")
        pilot_power = np.abs(channel_estimate.coefficients[indices.pilot_indices]) ** 2
        slope, common_phase = _burst_phase_model(
            residual[:, pilot_order], pilot_power[pilot_order], steps, indices
        )
    elif track_slope_in_time:
        slope, intercept = _slopes_tracked_in_time(residual[:, pilot_order], indices)
        common_phase = np.angle(np.exp(1j * intercept))
    else:
        phase = np.unwrap(np.angle(residual[:, pilot_order]), axis=1)
        phase_mean = np.mean(phase, axis=1)
        slope = np.sum(
            (phase - phase_mean[:, np.newaxis]) * indices.pilot_x_centered,
            axis=1,
        ) / indices.pilot_x_centered_square_sum
        intercept = phase_mean - slope * indices.pilot_x_mean
        common_phase = np.angle(np.exp(1j * intercept))

    phase_model = (
        common_phase[:, np.newaxis]
        + slope[:, np.newaxis] * active_carriers[np.newaxis, :]
    )
    # phase_model stays within a few radians, so it needs no wrapping before
    # the float32 rotation.
    phase_corrected = equalized * conjugate_rotation(phase_model)
    pilot_magnitude = np.abs(residual)
    data_indices = indices.data_indices
    channel_power = np.abs(channel_estimate.coefficients[data_indices]) ** 2
    clamp_count = 0
    fallback_count = 0
    if correct_pilot_magnitude and burst_pilot_model:
        (data_symbols, noise_enhancement, correction_gain_min, correction_gain_max,
         fit_rmse_p95, fit_rmse_max, clamp_count, fallback_count) = _burst_magnitude_model(
            phase_corrected, pilot_magnitude, channel_estimate, indices,
            fit_minimum, maximum_gain,
        )
    elif correct_pilot_magnitude:
        design = indices.magnitude_design
        log_magnitude = np.log(np.maximum(pilot_magnitude[:, pilot_order], _MIN_USABLE_MAGNITUDE))
        coefficients = log_magnitude @ indices.magnitude_design_pseudo_inverse_t
        predicted_log_magnitude = coefficients @ indices.active_design_t
        predicted_pilot_log_magnitude = coefficients @ design.T
        fit_rmse = np.sqrt(
            np.mean((predicted_pilot_log_magnitude - log_magnitude) ** 2, axis=1)
        )
        usable = np.all(pilot_magnitude >= fit_minimum, axis=1) & np.all(
            np.isfinite(predicted_log_magnitude), axis=1
        )
        fallback_count = int(np.count_nonzero(~usable))
        unbounded_gain = np.exp(-predicted_log_magnitude)
        lower_gain = 1.0 / maximum_gain
        bounded_gain = np.clip(unbounded_gain, lower_gain, maximum_gain)
        clamp_count = int(
            np.count_nonzero((bounded_gain != unbounded_gain)[usable])
        )
        correction_gain = np.ones_like(equalized.real, dtype=np.float64)
        correction_gain[usable] = bounded_gain[usable]
        fit_rmse[~usable] = 0.0
        corrected = phase_corrected * correction_gain
        data_symbols = corrected[:, data_indices]
        noise_enhancement = (
            correction_gain[:, data_indices] ** 2 / channel_power[np.newaxis, :]
        )
        correction_gain_min = float(np.min(correction_gain))
        correction_gain_max = float(np.max(correction_gain))
        fit_rmse_p95 = float(np.percentile(fit_rmse, 95))
        fit_rmse_max = float(np.max(fit_rmse))
    else:
        # Without the magnitude fit the gain is one everywhere and the fit
        # residual is zero everywhere, so neither the full-size gain matrix nor
        # the percentile over a zero vector buys anything.
        data_symbols = phase_corrected[:, data_indices]
        noise_enhancement = np.broadcast_to(
            1.0 / channel_power,
            data_symbols.shape,
        )
        correction_gain_min = 1.0
        correction_gain_max = 1.0
        fit_rmse_p95 = 0.0
        fit_rmse_max = 0.0
    magnitude_diagnostics = PilotMagnitudeDiagnostics(
        enabled=correct_pilot_magnitude,
        pilot_magnitude_min=float(np.min(pilot_magnitude)),
        pilot_magnitude_max=float(np.max(pilot_magnitude)),
        correction_gain_min=correction_gain_min,
        correction_gain_max=correction_gain_max,
        log_magnitude_fit_rmse_p95=fit_rmse_p95,
        log_magnitude_fit_rmse_max=fit_rmse_max,
        clamp_count=clamp_count,
        fallback_count=fallback_count,
    )
    return EqualizedBatch(
        data_symbols=data_symbols,
        noise_enhancement=noise_enhancement,
        common_phase_rad=common_phase,
        phase_slope_rad_per_carrier=slope,
        magnitude_diagnostics=magnitude_diagnostics,
    )


# Symbols in the first block of the time-tracked slope fit; each later block
# doubles, so a prediction never reaches further ahead than the fit behind it.
_SLOPE_TRACK_FIRST_BLOCK = 16


def _slopes_tracked_in_time(
    ordered_pilots: NDArray[np.complex64], indices: _NumerologyIndices
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Per-symbol pilot phase slope and intercept, unwrapped along time.

    Symbols are taken in doubling blocks.  Each block's slopes are predicted
    by the least-squares line through every slope fitted so far (zero for
    the first block: the LTF estimate was taken at the burst's own timing),
    the pilots are rotated back by the prediction, and only the small rest is
    unwrapped across carriers and fitted, then added back.  A sample-clock
    offset drifts the slope linearly in time, so the line extrapolates it.
    """

    pilot_x = indices.pilot_x
    symbols = ordered_pilots.shape[0]
    slopes = np.empty(symbols)
    intercepts = np.empty(symbols)
    done = 0
    block = _SLOPE_TRACK_FIRST_BLOCK
    while done < symbols:
        end = min(symbols, done + block)
        index = np.arange(done, end, dtype=np.float64)
        if done >= 2:
            rate, offset = np.polyfit(np.arange(done, dtype=np.float64), slopes[:done], 1)
            predicted = offset + rate * index
        else:
            predicted = np.zeros(end - done)
        rotated = ordered_pilots[done:end] * np.exp(-1j * predicted[:, None] * pilot_x[None, :])
        phase = np.unwrap(np.angle(rotated), axis=1)
        phase_mean = np.mean(phase, axis=1)
        rest = np.sum(
            (phase - phase_mean[:, None]) * indices.pilot_x_centered, axis=1
        ) / indices.pilot_x_centered_square_sum
        slopes[done:end] = predicted + rest
        intercepts[done:end] = phase_mean - rest * indices.pilot_x_mean
        done = end
        block *= 2
    return slopes, intercepts


# Gauss-Newton passes of the burst phase model after its first line fit.
_BURST_MODEL_REFINEMENTS = 2
# Half-width, in OFDM symbols, of the sliding window over which the burst
# model lets the slope and the magnitude shape move: 33 symbols = 264 us at
# 10 MS/s, 6 % of a fading cycle at 215 Hz Doppler (40 km/h at 5.8 GHz),
# while averaging 33 x 4 pilots leaves little of their noise on the data.
_BURST_MODEL_HALF_WINDOW = 16
# A symbol whose pilots' common gain is this many standard deviations away
# from the sliding window's fit has its own gain: far enough out that noise
# alone (1 symbol in 16 000) adds next to nothing on a steady channel.
_GAIN_STEP_SIGMAS = 4.0


def _line_fit(time_index: NDArray[np.float64], values: NDArray[np.float64]) -> tuple[float, float]:
    """Least-squares ``(rate, offset)`` of ``values = offset + rate * time_index`` (two or more points)."""

    t_mean = float(np.mean(time_index))
    centred = time_index - t_mean
    rate = float(np.dot(centred, values) / np.dot(centred, centred))
    return rate, float(np.mean(values)) - rate * t_mean


def _window_sum(values: NDArray[np.float64], half: int) -> NDArray[np.float64]:
    """Sum over symbols ``n - half .. n + half`` (cut at the batch's ends), along axis 0."""

    symbols = values.shape[0]
    total = np.concatenate((np.zeros((1,) + values.shape[1:]), np.cumsum(values, axis=0)))
    index = np.arange(symbols)
    return total[np.minimum(index + half + 1, symbols)] - total[np.maximum(index - half, 0)]


def _burst_phase_model(
    ordered_pilots: NDArray[np.complex64],
    pilot_power: NDArray[np.float64],
    steps: NDArray[np.float64],
    indices: _NumerologyIndices,
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Per-symbol slope from a line in time (plus ``steps``) plus a slow wander, and weighted common phase.

    The first line goes through the per-symbol slopes unwrapped along time
    (:func:`_slopes_tracked_in_time`).  Each refinement removes the model and
    each symbol's weighted common phase, and fits the correction to the
    wrapped pilot phase that is left -- which never needs an unwrap, so a
    pilot buried in noise moves the fit by at most pi.  The correction is a
    line plus what is left of it averaged over a sliding window
    (:data:`_BURST_MODEL_HALF_WINDOW`): a channel whose delay moves during a
    long burst is followed, a static one keeps the line.
    """

    symbols = ordered_pilots.shape[0]
    raw, _ = _slopes_tracked_in_time(ordered_pilots, indices)
    time_index = np.arange(symbols, dtype=np.float64)
    if symbols >= 2:
        rate, offset = _line_fit(time_index, raw - steps)
    else:
        rate, offset = 0.0, float(raw[0] - steps[0])
    wander = np.zeros(symbols)
    pilot_x = indices.pilot_x
    pilots = ordered_pilots.astype(np.complex128)
    # Each pilot weighted by its channel power now: the LTF power times the
    # pilot's own power relative to it, so a pilot the channel has faded
    # since the LTF stops steering the fit.
    power = pilot_power[None, :] * np.abs(pilots) ** 2
    weight = power / np.sum(power, axis=1, keepdims=True)
    centred_x = pilot_x[None, :] - np.sum(weight * pilot_x[None, :], axis=1, keepdims=True)
    scale = np.sum(weight * centred_x**2, axis=1)
    counts = _window_sum(np.ones(symbols), _BURST_MODEL_HALF_WINDOW)
    for _ in range(_BURST_MODEL_REFINEMENTS):
        slope = offset + rate * time_index + steps + wander
        aligned = pilots * np.exp(-1j * slope[:, None] * pilot_x[None, :])
        common = np.sum(aligned * weight, axis=1)
        rest = np.angle(aligned * np.conj(common)[:, None])
        # Weighted least squares of rest[n, p] = correction[n] * centred_x[n, p].
        per_symbol = np.sum(rest * weight * centred_x, axis=1) / scale
        if symbols >= 2:
            d_rate, d_offset = _line_fit(time_index, per_symbol)
        else:
            d_rate, d_offset = 0.0, float(per_symbol[0])
        rate += d_rate
        offset += d_offset
        wander += _window_sum(per_symbol - d_offset - d_rate * time_index,
                              _BURST_MODEL_HALF_WINDOW) / counts
    slope = offset + rate * time_index + steps + wander
    aligned = pilots * np.exp(-1j * slope[:, None] * pilot_x[None, :])
    return slope, np.angle(np.sum(aligned * weight, axis=1))


def _burst_magnitude_model(
    phase_corrected: NDArray[np.complex64],
    pilot_magnitude: NDArray[np.float64],
    channel_estimate: ChannelEstimate,
    indices: _NumerologyIndices,
    fit_minimum: float,
    maximum_gain: float,
):
    """A quadratic log-magnitude across carriers per symbol, fitted over a sliding window in time.

    Each symbol's quadratic is the weighted least-squares fit to the pilots
    of the symbols within :data:`_BURST_MODEL_HALF_WINDOW` of it (weighted by
    their channel power at that symbol, as the phase model), so the gain
    follows a fade that rises and falls within the burst while the fit still
    averages 33 symbols' pilots.  A gain that steps within the window (the
    GB10's B210 loses 2-3 dB for some 35 us whenever its Wi-Fi transmits;
    two-host recordings, 2026-12-19) is taken from the symbol's own pilots:
    the weighted mean of what the window's fit leaves, where that exceeds
    :data:`_GAIN_STEP_SIGMAS` of its spread over the burst.  Pilots below
    ``fit_minimum`` are left out (a deep fade, not a gain change); a symbol
    whose window holds fewer than three usable pilot carriers falls back to
    unit gain.
    """

    symbols = phase_corrected.shape[0]
    pilot_x = indices.pilot_x
    ordered = pilot_magnitude[:, indices.pilot_order]
    power = np.abs(channel_estimate.coefficients[indices.pilot_indices])[indices.pilot_order] ** 2
    usable = ordered >= fit_minimum
    data_indices = indices.data_indices
    channel_power = np.abs(channel_estimate.coefficients[data_indices]) ** 2
    basis = np.column_stack((np.ones_like(pilot_x), pilot_x, pilot_x**2))
    weight = power[None, :] * ordered**2 * usable
    target = np.log(np.maximum(ordered, _MIN_USABLE_MAGNITUDE))
    half = _BURST_MODEL_HALF_WINDOW
    normal = _window_sum(np.einsum("np,pi,pj->nij", weight, basis, basis), half)
    projected = _window_sum((weight * target) @ basis, half)
    carriers_seen = np.count_nonzero(_window_sum(usable.astype(np.float64), half) > 0, axis=1)
    fitted = carriers_seen >= 3
    coefficients = np.zeros((symbols, 3))
    if np.any(fitted):
        coefficients[fitted] = np.linalg.solve(normal[fitted], projected[fitted][:, :, None])[:, :, 0]
        left = np.sum(weight * (target - coefficients @ basis.T), axis=1)
        left /= np.maximum(np.sum(weight, axis=1), np.finfo(np.float64).tiny)
        spread = 1.4826 * float(np.median(np.abs(left[fitted])))
        stepped = fitted & (np.abs(left) > _GAIN_STEP_SIGMAS * spread)
        coefficients[stepped, 0] += left[stepped]
    residual = coefficients @ basis.T - target
    residual[~usable | ~fitted[:, None]] = 0.0
    fit_rmse = np.sqrt(np.mean(residual**2, axis=1))
    carriers = indices.active_carriers.astype(np.float64)
    predicted = coefficients @ np.vstack((np.ones_like(carriers), carriers, carriers**2))
    unbounded = np.exp(-predicted)
    gain = np.clip(unbounded, 1.0 / maximum_gain, maximum_gain)
    clamp_count = int(np.count_nonzero((gain != unbounded)[fitted]))
    gain[~fitted] = 1.0
    fallback_count = int(np.count_nonzero(~fitted))
    data_symbols = phase_corrected[:, data_indices] * gain[:, data_indices]
    noise_enhancement = gain[:, data_indices] ** 2 / channel_power[np.newaxis, :]
    return (
        data_symbols,
        noise_enhancement,
        float(np.min(gain)),
        float(np.max(gain)),
        float(np.percentile(fit_rmse, 95)),
        float(np.max(fit_rmse)),
        clamp_count,
        fallback_count,
    )


def normalized_evm(
    expected: ArrayLike,
    received: ArrayLike,
) -> tuple[float | None, float | None]:
    """Return post-equalization EVM and the effective SNR it implies.

    EVM is only defined once the ideal complex gain between the reference
    constellation and the measurement has been removed.  The equalizer keeps
    the channel's amplitude, so comparing its output directly against a
    unit-power reference reports that amplitude as error: an OTA burst
    received at 3.2x the reference scale measures EVM 2.5 and a negative
    effective SNR however clean it is.  The least-squares gain is estimated
    from the same symbols, which costs one complex degree of freedom.

    Returns ``(None, None)`` when the inputs cannot be compared, and
    ``(0.0, None)`` when the measurement is exact.
    """

    reference = np.asarray(expected, dtype=np.complex128)
    measurement = np.asarray(received, dtype=np.complex128)
    if reference.shape != measurement.shape or reference.size == 0:
        return None, None
    total_reference_power = float(np.vdot(reference, reference).real)
    if not math.isfinite(total_reference_power) or total_reference_power <= 0.0:
        return None, None
    gain = complex(np.vdot(reference, measurement) / total_reference_power)
    if not math.isfinite(gain.real) or not math.isfinite(gain.imag) or gain == 0.0:
        return None, None
    error_power = float(np.mean(np.abs(measurement / gain - reference) ** 2))
    if not math.isfinite(error_power):
        return None, None
    if error_power <= np.finfo(np.float64).tiny:
        return 0.0, None
    evm_rms = math.sqrt(error_power / (total_reference_power / reference.size))
    return evm_rms, -20.0 * math.log10(evm_rms)


def conjugate_rotation(phase: NDArray[np.float64]) -> NDArray[np.complex64]:
    """Return ``exp(-1j * phase)`` as complex64, via float32 cos and sin.

    ``np.exp`` on a complex argument runs in complex128 and dominated the
    equalizer.  float32 cos/sin keep about seven significant digits, so the
    caller must pass a phase already reduced to a small range: a phase that
    grows with sample index has to be wrapped first, or the absolute error
    grows with it.
    """

    phase32 = np.asarray(phase, dtype=np.float32)
    rotation = np.empty(phase32.shape, dtype=np.complex64)
    np.cos(phase32, out=rotation.real)
    np.sin(phase32, out=rotation.imag)
    np.negative(rotation.imag, out=rotation.imag)
    return rotation


@dataclass(frozen=True, slots=True)
class _NumerologyIndices:
    """Carrier indices and fit matrices implied by one frozen numerology."""

    active_carriers: NDArray[np.int64]
    active_bins: NDArray[np.int64]
    pilot_indices: NDArray[np.int64]
    data_indices: NDArray[np.int64]
    pilot_order: NDArray[np.int64]
    pilot_x: NDArray[np.float64]
    pilot_x_mean: float
    pilot_x_centered: NDArray[np.float64]
    pilot_x_centered_square_sum: float
    magnitude_design: NDArray[np.float64]
    magnitude_design_pseudo_inverse_t: NDArray[np.float64]
    active_design_t: NDArray[np.float64]


@lru_cache(maxsize=8)
def _numerology_indices(numerology: OfdmNumerology) -> _NumerologyIndices:
    """Derive and retain the per-numerology arrays every equalize call needs.

    ``OfdmNumerology`` is frozen, so these depend on nothing else and were
    being rebuilt on every burst.
    """

    active_carriers = np.asarray(numerology.active_carriers)
    pilot_carriers = np.asarray(numerology.pilot_carriers)
    pilot_order = np.argsort(pilot_carriers)
    pilot_x = pilot_carriers[pilot_order].astype(np.float64)
    pilot_x_mean = float(np.mean(pilot_x))
    pilot_x_centered = pilot_x - pilot_x_mean
    design = np.column_stack((np.ones(pilot_x.size), pilot_x, pilot_x**2))
    active_design = np.column_stack(
        (
            np.ones(active_carriers.size),
            active_carriers,
            active_carriers.astype(np.float64) ** 2,
        )
    )
    indices = _NumerologyIndices(
        active_carriers=active_carriers,
        active_bins=active_carriers % numerology.fft_size,
        pilot_indices=np.searchsorted(active_carriers, pilot_carriers),
        data_indices=np.searchsorted(
            active_carriers,
            np.asarray(numerology.data_carriers),
        ),
        pilot_order=pilot_order,
        pilot_x=pilot_x,
        pilot_x_mean=pilot_x_mean,
        pilot_x_centered=pilot_x_centered,
        pilot_x_centered_square_sum=float(np.sum(pilot_x_centered**2)),
        magnitude_design=design,
        magnitude_design_pseudo_inverse_t=np.linalg.pinv(design).T,
        active_design_t=active_design.T,
    )
    for value in (
        indices.active_carriers,
        indices.active_bins,
        indices.pilot_indices,
        indices.data_indices,
        indices.pilot_order,
        indices.pilot_x,
        indices.pilot_x_centered,
        indices.magnitude_design,
        indices.magnitude_design_pseudo_inverse_t,
        indices.active_design_t,
    ):
        value.setflags(write=False)
    return indices


def _require_numerology(numerology: OfdmNumerology) -> None:
    if not isinstance(numerology, OfdmNumerology):
        raise ChannelEstimationError("numerology must be an OfdmNumerology")


def _as_complex_array(values: ArrayLike, name: str) -> NDArray[np.complex64]:
    array = np.asarray(values)
    if not np.issubdtype(array.dtype, np.number):
        raise ChannelEstimationError(f"{name} must be numeric")
    converted = array.astype(np.complex64, copy=False)
    if not all_finite(converted):
        raise ChannelEstimationError(f"{name} must contain only finite values")
    return converted


def _frozen_complex_array(
    values: ArrayLike,
    name: str,
    *,
    ndim: int,
    minimum_magnitude: float | None = None,
) -> NDArray[np.complex64]:
    array = _as_complex_array(values, name)
    if array.ndim != ndim:
        raise ChannelEstimationError(f"{name} must be {ndim}-dimensional")
    if minimum_magnitude is not None and np.any(np.abs(array) < minimum_magnitude):
        raise ChannelEstimationError(f"{name} contains a zero or near-zero value")
    frozen = np.array(array, dtype=np.complex64, copy=True)
    frozen.setflags(write=False)
    return frozen


def _frozen_real_vector(values: ArrayLike, name: str) -> NDArray[np.float64]:
    array = np.asarray(values)
    if array.ndim != 1 or not np.issubdtype(array.dtype, np.number):
        raise ChannelEstimationError(f"{name} must be a numeric one-dimensional array")
    frozen = np.array(array, dtype=np.float64, copy=True)
    if not np.all(np.isfinite(frozen)):
        raise ChannelEstimationError(f"{name} must contain only finite values")
    frozen.setflags(write=False)
    return frozen


def _frozen_positive_array(
    values: ArrayLike,
    name: str,
    *,
    shape: tuple[int, ...],
) -> NDArray[np.float64]:
    array = np.asarray(values)
    if array.shape != shape or not np.issubdtype(array.dtype, np.number):
        raise ChannelEstimationError(f"{name} must be numeric with shape {shape}")
    frozen = np.array(array, dtype=np.float64, copy=True)
    if not np.all(np.isfinite(frozen)) or np.any(frozen <= 0.0):
        raise ChannelEstimationError(f"{name} must contain positive finite values")
    frozen.setflags(write=False)
    return frozen


def _positive_finite_scalar(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ChannelEstimationError(f"{name} must be a positive finite number")
    converted = float(value)
    if not np.isfinite(converted) or converted <= 0:
        raise ChannelEstimationError(f"{name} must be a positive finite number")
    return converted
