"""Channel tracking through a payload of the new air format.

From the received carriers of a payload and the channel its opening measured to
one channel response per OFDM symbol, in five steps:

1. **Ramp.**  The residual frequency offset turns every carrier alike and the
   sample clocks' drift tilts the phase across carriers, both linearly in time.
   The pilots give both rates (:func:`_phase_ramp`).
2. **Estimates.**  The opening and every midamble are one channel estimate each,
   confined to the same 20 delay taps and turned to one common phase.
3. **Weights.**  Each symbol's channel is a weighted sum of *all* estimates.
   The channel is taken as a steady part plus a part that fades with a Clarke
   spectrum, 6 dB weaker; the weights are the best linear ones for that model at
   2, 20 or 40 km/h.  Which of the three follows from how much the estimates
   differ from one another (:func:`_time_weights`).
4. **Common phase.**  Phase noise is left; each symbol's pilots give it, averaged
   over as many symbols as the noise asks for (:func:`_common_phase`).
5. **Common gain.**  A B210 that starts to transmit takes some 100 us to reach its
   level: the opening is received up to 3 dB weaker than what follows.  Each
   symbol's pilots, smoothed over time, give the amplitude (:func:`_common_gain`).

The speeds assume a 5.8 GHz carrier and 10 MS/s.  At another carrier or rate
they are other speeds, and the choice between them still follows the channel.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray

from .channel import SMOOTHING_PRECURSOR_TAPS, conjugate_rotation
from .payload_layout import (
    ACTIVE_CARRIERS,
    CP_LENGTH,
    FFT_SIZE,
    PILOT_CARRIERS,
    PILOT_COLUMNS,
    SYMBOL_SAMPLES,
    PayloadError,
)

#: Carriers of the opening's 64-point symbols, in the order of its estimate.
OPENING_CARRIERS = np.array([k for k in range(-26, 27) if k])
SPEEDS_KMH = (2.0, 20.0, 40.0)
_DOPPLER_PER_KMH = 5.8e9 / 3.6 / 299_792_458.0 / 10e6  # cycles per sample
_FADING_SHARE = 1.0 / (1.0 + 10**0.6)  # K = 6 dB
# The steady part is an unknown constant: a correlation this far above the fading
# part's makes the weights of every symbol add up to one.
_STEADY = 1e3
# "When in doubt, the faster model": the measured change is raised by this many
# of its standard deviations before a model is chosen.
_CHANGE_MARGIN = 0.5
_TAPS = SMOOTHING_PRECURSOR_TAPS + CP_LENGTH
# First minimum of J0 at the top speed, in symbols.
_LONGEST_PAIR = 3.83 / (2.0 * np.pi * SPEEDS_KMH[-1] * _DOPPLER_PER_KMH * SYMBOL_SAMPLES)
# Noise relative to the signal is never taken as smaller than this.
_MIN_NOISE = 1e-6
# What the ramp is expected to be before looking: 550 Hz of residual frequency
# offset (radians per symbol) and 7 ppm of clock drift (radians per symbol and
# carrier; the radios' clocks are good to 2.5 ppm each).
_FREQUENCY_SPREAD = 0.05
_DRIFT_SPREAD = 5e-5
# Common phase: at most 16 symbols averaged, on a kernel cut at +-16 symbols.
_MAX_DECAY = 15.0 / 17.0
_KERNEL_HALF = 16
# Common gain: a line is fitted over this many symbols on either side, at the payload's first
# symbol and at most; the reach grows by one every two symbols.
_GAIN_REACH = (2, 8)
# Slope of the gain expected before looking, per symbol.  Where the pilots are too noisy to
# show a slope this small the line lies flat, which averages better.
_GAIN_SLOPE = 0.05
_MIN_GAIN = 0.1


@dataclass(frozen=True, slots=True)
class InitialChannel:
    """The channel as the burst's opening measured it.

    ``coefficients`` are the 52 carriers -26..-1, 1..26 of the 64-point grid.
    ``noise_variance`` is per carrier (unitary FFT, so also per sample).
    ``training_symbols`` is how many 64-point symbols the estimate averages, and
    ``centre_sample`` their mean time, in samples from the first payload sample
    (negative).
    """

    coefficients: NDArray[np.complexfloating]
    noise_variance: float
    training_symbols: int
    centre_sample: float

    def __post_init__(self) -> None:
        if np.shape(self.coefficients) != (OPENING_CARRIERS.size,):
            raise PayloadError(f"coefficients must hold {OPENING_CARRIERS.size} carriers")
        if self.training_symbols < 1 or not self.noise_variance >= 0.0:
            raise PayloadError("training_symbols must be positive and the noise not negative")


@dataclass(frozen=True, slots=True)
class TrackedChannel:
    """One response per symbol and active carrier, phase and gain included, and the noise found.

    ``pilot_freedom`` is how many of a symbol's 8 pilots are left to measure
    noise with once its common phase and gain are fitted.  ``frequency`` is the residual
    frequency offset, in radians per symbol.
    """

    response: NDArray[np.complex64]
    midamble_noise: NDArray[np.float64]
    midamble_freedom: int
    pilot_freedom: float
    assumed_speed_kmh: float | None
    frequency: float


def track_channel(
    received: NDArray[np.complex64],
    pilots: NDArray[np.complex64],
    midamble_positions: NDArray[np.int64],
    midamble: NDArray[np.complex64],
    opening: InitialChannel,
) -> TrackedChannel:
    """The channel at every symbol of a payload.

    ``received`` has one row per symbol and one column per active carrier;
    ``pilots`` the values sent on the pilot carriers of each symbol, midambles
    included.
    """

    from_opening, confine = _delay_fits()
    initial = from_opening @ np.asarray(opening.coefficients, dtype=np.complex128)
    power = float(np.mean(np.abs(initial) ** 2))
    if not power > 0.0:
        raise PayloadError("the opening's channel estimate is empty or not finite")
    opening_noise = max(opening.noise_variance, _MIN_NOISE * power)
    # Time in symbols since the opening's estimate, at the middle of each FFT window.
    first_lag = (CP_LENGTH + FFT_SIZE / 2 - opening.centre_sample) / SYMBOL_SAMPLES
    times = first_lag + np.arange(received.shape[0])

    seen = received[:, PILOT_COLUMNS].astype(np.complex128) * np.conj(pilots)
    frequency, drift = _phase_ramp(seen, power / opening_noise)
    turn, tilt = frequency * times, drift * times
    seen *= np.exp(-1j * (turn[:, None] + tilt[:, None] * PILOT_CARRIERS))

    at = midamble_positions
    measured = received[at] * np.conj(midamble)
    measured = measured * np.exp(-1j * (turn[at, None] + tilt[at, None] * ACTIVE_CARRIERS))
    confined = measured @ confine.T
    freedom = ACTIVE_CARRIERS.size - _TAPS
    midamble_noise = np.sum(np.abs(measured - confined) ** 2, axis=1) / freedom

    error = np.concatenate((
        [opening_noise * _TAPS / (OPENING_CARRIERS.size * opening.training_symbols)],
        np.maximum(midamble_noise, _MIN_NOISE * power) * _TAPS / ACTIVE_CARRIERS.size,
    ))
    estimates = _to_common_phase(np.vstack((initial, confined)), error)
    weights, speed = _time_weights(received.shape[0], at, first_lag, estimates, error)
    response = weights @ estimates

    # Every symbol's pilots against the response: its energy, their match with it, their own energy.
    expected = response[:, PILOT_COLUMNS]
    energy = np.sum(np.abs(expected) ** 2, axis=1)
    match = np.sum(seen * np.conj(expected), axis=1)
    total = np.sum(np.abs(seen) ** 2, axis=1)
    phase, pilot_freedom = _common_phase(energy, match, total)
    gain, absorbed = _common_gain(energy, (match * np.exp(-1j * phase)).real, total)
    response *= gain[:, None]
    phase = np.remainder(phase + turn, 2.0 * np.pi)
    rotation = conjugate_rotation(-(phase[:, None] + tilt[:, None] * ACTIVE_CARRIERS))
    return TrackedChannel(
        response=response.astype(np.complex64) * rotation,
        midamble_noise=midamble_noise,
        midamble_freedom=freedom,
        pilot_freedom=pilot_freedom - absorbed,
        assumed_speed_kmh=speed,
        frequency=frequency,
    )


@lru_cache(maxsize=1)
def _delay_fits() -> tuple[NDArray[np.complex128], NDArray[np.complex128]]:
    """Least-squares fits of 20 delay taps, from the opening's carriers and from the payload's.

    Both give the payload's 104 carriers.  They span the same band as the
    opening's 52, so nothing is extrapolated.
    """

    delays = np.arange(-SMOOTHING_PRECURSOR_TAPS, CP_LENGTH)
    opening = np.exp(-2j * np.pi / 64 * np.outer(OPENING_CARRIERS, delays))
    payload = np.exp(-2j * np.pi / FFT_SIZE * np.outer(ACTIVE_CARRIERS, delays))
    return payload @ np.linalg.pinv(opening), payload @ np.linalg.pinv(payload)


def _phase_ramp(pilots: NDArray[np.complex128], snr: float) -> tuple[float, float]:
    """Phase per symbol, and phase per symbol and carrier, of the pilots (modulation removed).

    Products of symbols ``lag`` apart cancel the channel, as far as it stands still.  The
    lag doubles up to a quarter to half of the payload, and each step only adds
    what the previous ones left, so no phase has to be unwrapped.  A payload too
    short to tell the ramp from noise gets less of it, down to none.
    """

    symbols = pilots.shape[0]
    if symbols < 2:
        return 0.0, 0.0
    # Equal weight for every symbol, or a loud interference burst would lead the fit.
    scale = np.sqrt(np.mean(np.abs(pilots) ** 2, axis=1, keepdims=True))
    pilots = pilots / np.maximum(scale, 1e-30)
    index = np.arange(symbols)[:, None]
    frequency = drift = 0.0
    lag = 1
    while True:
        level = pilots * np.exp(-1j * index * (frequency + drift * PILOT_CARRIERS))
        product = np.sum(level[lag:] * np.conj(level[:-lag]), axis=0)
        common = np.angle(np.sum(product))
        rest = np.angle(product * np.exp(-1j * common))
        weight = np.abs(product) / max(float(np.sum(np.abs(product))), 1e-30)
        centre = weight @ PILOT_CARRIERS
        offset = PILOT_CARRIERS - centre
        spread = max(float(weight @ offset**2), 1.0)
        slope = (weight * offset) @ rest / spread
        frequency += (common + weight @ rest - slope * centre) / lag
        drift += slope / lag
        if 4 * lag > symbols:
            break
        lag *= 2
    # Error of one pilot's phase over ``lag``: noise, and fading at the top speed, which no
    # averaging over the symbols removes and which looks like a tilt across the carriers.
    fading = _FADING_SHARE * (1.0 - _fading_correlation(0.0, 1 << symbols.bit_length())[-1, lag])
    variance = (1.0 / snr + 0.5 / snr**2) / (symbols - lag) + fading
    variance /= PILOT_CARRIERS.size * lag**2
    frequency *= _FREQUENCY_SPREAD**2 / (_FREQUENCY_SPREAD**2 + variance)
    drift *= _DRIFT_SPREAD**2 / (_DRIFT_SPREAD**2 + variance / spread)
    return float(frequency), float(drift)


def _to_common_phase(
    estimates: NDArray[np.complex128], error: NDArray[np.float64]
) -> NDArray[np.complex128]:
    """The estimates, each turned to the phase of their average."""

    reference = estimates[0]
    for _ in range(2):
        match = estimates @ np.conj(reference)
        estimates = estimates * np.exp(-1j * np.angle(match))[:, None]
        reference = (1.0 / error) @ estimates
    return estimates


@lru_cache(maxsize=32)
def _fading_correlation(first_lag: float, count: int) -> NDArray[np.float64]:
    """Clarke correlation ``J0(2 pi f lag)`` at lags ``first_lag + n`` symbols.

    One row for a channel that stands still, then one per speed.
    """

    doppler = np.array((0.0, *SPEEDS_KMH)) * _DOPPLER_PER_KMH * SYMBOL_SAMPLES
    argument = 2.0 * np.pi * doppler[:, None] * (first_lag + np.arange(count))
    angle = (np.arange(64) + 0.5) * np.pi / 64  # J0(x) is the mean of cos(x cos angle)
    table = np.mean(np.cos(argument[..., None] * np.cos(angle)), axis=-1)
    table.setflags(write=False)
    return table


def _time_weights(
    symbols: int,
    midamble_positions: NDArray[np.int64],
    first_lag: float,
    estimates: NDArray[np.complex128],
    error: NDArray[np.float64],
) -> tuple[NDArray[np.float64], float | None]:
    """Weight of every estimate at every symbol, and the speed they were computed for.

    For each speed the weights are the linear ones of least error.  Their error
    on a channel that really stands still, or moves at each of the speeds, is
    known too; the mean change between the estimates, beyond what their noise
    explains, says where between those the channel is.  The speed whose
    weights do best there is taken.
    """

    count = midamble_positions.size + 1
    if count == 1:
        return np.ones((symbols, 1)), None
    size = 1 << symbols.bit_length()
    moments = np.concatenate(([-first_lag], midamble_positions))  # when each estimate was made
    lags = np.abs(np.arange(symbols)[:, None] - midamble_positions)
    # Correlation (still, then each speed) of every symbol, and of every estimate, with every estimate.
    reach = np.empty((1 + len(SPEEDS_KMH), symbols, count))
    reach[:, :, 0] = _fading_correlation(first_lag, size)[:, :symbols]
    reach[:, :, 1:] = _fading_correlation(0.0, size)[:, lags]
    among = np.ones((reach.shape[0], count, count))
    among[:, 1:] = reach[:, midamble_positions]
    among[:, 0, 1:] = among[:, 1:, 0]

    # Everything from here on is relative to the channel's power.
    power = max(float(np.mean(np.abs(estimates) ** 2) - np.mean(error)), 1e-30)
    noise = np.maximum(error / power, _MIN_NOISE)
    inverse = np.linalg.inv(_STEADY + _FADING_SHARE * among[1:] + np.diag(noise))
    sparse = reach[:, ::8]
    trial = (_STEADY + _FADING_SHARE * sparse[1:]) @ inverse
    times = sparse.shape[1]
    crossed = np.einsum("dtj,ktj->dk", trial, sparse) / times
    spread = np.einsum("dti,kij,dtj->dk", trial, among, trial, optimize=True) / times
    risk = _FADING_SHARE * (1.0 - 2.0 * crossed + spread)
    risk += (np.sum(trial**2, axis=1) @ noise / times)[:, None]

    # Mean change between estimates.  Each pair is weighted by its change at the top speed against
    # its noise, and less once that change is larger than the noise: then the close pairs suffice,
    # and they are the ones that say what lies between two estimates.  Pairs further apart than
    # the first minimum of J0 at that speed are left out: up to there a faster channel always
    # changes more.
    spacing = np.abs(np.subtract.outer(moments, moments))
    pair_noise = noise[:, None] + noise
    expected = 2.0 * _FADING_SHARE * (1.0 - among)
    near = (spacing <= _LONGEST_PAIR) | (spacing <= np.min(spacing[spacing > 0]))
    weight = near * expected[-1] / (pair_noise + expected[-1]) ** 3
    weight /= np.sum(weight)
    overlap = (estimates @ np.conj(estimates.T)).real / ACTIVE_CARRIERS.size / power
    size_of = np.diag(overlap)
    change = size_of[:, None] + size_of - 2.0 * overlap
    # The sum is a quadratic form of the estimates; with noise alone, over 20 taps, it varies by:
    form = 2.0 * (np.diag(np.sum(weight, axis=1)) - weight)
    deviation = np.sqrt(noise @ form**2 @ noise / _TAPS)
    measured = np.sum(weight * (change - pair_noise)) + _CHANGE_MARGIN * deviation
    expected = np.sum(expected * weight, axis=(1, 2))
    chosen = int(np.argmin([np.interp(measured, expected, row) for row in risk]))

    weights = (_STEADY + _FADING_SHARE * reach[1 + chosen]) @ inverse[chosen]
    return weights / np.sum(weights, axis=1, keepdims=True), SPEEDS_KMH[chosen]


def _common_phase(
    energy: NDArray[np.float64], match: NDArray[np.complex128], total: NDArray[np.float64]
) -> tuple[NDArray[np.float64], float]:
    """Each symbol's phase against the response, and the pilots per symbol left over.

    The phase is taken as a random walk.  How fast it walks follows from the
    correlation of neighbouring symbols, and with the pilots' noise that sets the
    two-sided exponential average that estimates it best: a few symbols when the
    phase noise is stronger, up to 16 when the thermal noise is.
    """

    symbols, carriers = energy.size, PILOT_CARRIERS.size
    noise = total - np.abs(match) ** 2 / np.maximum(energy, 1e-30)
    noise = np.maximum(noise, 0.0) / (carriers - 1)
    decay = _MAX_DECAY
    if symbols > 1:
        disturbance = float(noise @ energy)
        aligned = float(np.sum(np.abs(match) ** 2)) - disturbance
        follows = abs(np.vdot(match[:-1], match[1:])) * symbols / (symbols - 1)
        if aligned > 0.0 and follows > 0.0:
            variance = max(disturbance / (2.0 * aligned), 1e-12)  # of one symbol's phase
            walk = -2.0 * np.log(min(1.0, follows / aligned))  # per symbol
            walk = max(0.0, walk - 4.0 * variance * np.sqrt(1.2 / symbols))
            ratio = walk / variance
            decay = min(decay, 1.0 / (1.0 + ratio / 2.0 + np.sqrt(ratio + ratio**2 / 4.0)))
    kernel = decay ** np.abs(np.arange(-_KERNEL_HALF, _KERNEL_HALF + 1))
    # Symbols hit by interference count less.
    trust = 1.0 / np.maximum(noise + np.median(noise), 1e-30)
    averaged = np.convolve(match * trust, kernel)[_KERNEL_HALF : _KERNEL_HALF + symbols]
    kernel /= np.sum(kernel)
    absorbed = 2.0 * kernel[_KERNEL_HALF] - np.sum(kernel**2)
    return np.angle(averaged), float(carriers - absorbed / 2.0)


@lru_cache(maxsize=64)
def _gain_windows(symbols: int) -> tuple[NDArray[np.float64], NDArray[np.intp], NDArray[np.intp]]:
    """The symbols' numbers, and the first and one past the last symbol of each one's fit."""

    at = np.arange(symbols)
    reach = np.minimum(_GAIN_REACH[0] + at // 2, _GAIN_REACH[1])
    windows = at.astype(float), np.maximum(at - reach, 0), np.minimum(at + reach + 1, symbols)
    for values in windows:
        values.setflags(write=False)
    return windows


def _common_gain(
    energy: NDArray[np.float64], match: NDArray[np.float64], total: NDArray[np.float64]
) -> tuple[NDArray[np.float64], float]:
    """Each symbol's amplitude against the response, and how many pilots per symbol that used up.

    ``match`` is the part of the match in the direction of the common phase.  A
    straight line is fitted around every symbol.  Whatever settles after the burst's
    start bends less the later it is: at time t no exponential, fast or slow, bends more
    than 0.54 / t**2 of its size.  So the reach of the fit grows with time, and no time
    constant is assumed.  What the fits find is then reduced by the share that noise alone
    would make them find, down to nothing: a steady amplitude is left as it is.
    """

    symbols, carriers = energy.size, PILOT_CARRIERS.size
    energy = np.maximum(energy, 1e-30)
    noise = np.maximum(total - match**2 / energy, 0.0) / (carriers - 0.5)
    ordered = np.sort(noise)
    usual = 0.5 * (ordered[(symbols - 1) // 2] + ordered[symbols // 2])
    # One over the variance of a symbol's gain.  Symbols hit by interference or by a phase
    # jump count less.
    trust = 2.0 * energy / np.maximum(0.5 * (noise + usual), _MIN_NOISE * energy / carriers)

    at, first, last = _gain_windows(symbols)
    terms = np.zeros((5, symbols + 1))
    departure = trust * (match / energy - 1.0)
    terms[:, 1:] = trust, trust * at, trust * at**2, departure, departure * at
    np.cumsum(terms, axis=1, out=terms)
    weight, lever, inertia, level, moment = terms[:, last] - terms[:, first]
    # Moments about the symbol itself, so the line's value there is the answer.
    inertia += at * (at * weight - 2.0 * lever) + 1.0 / _GAIN_SLOPE**2
    lever -= at * weight
    moment -= at * level
    determinant = weight * inertia - lever**2
    found = (inertia * level - lever * moment) / determinant
    variance = inertia / determinant

    chance, spread = float(np.mean(variance)), float(np.mean(found**2))
    kept = 1.0 - chance / spread if spread > chance else 0.0
    absorbed = kept * (2.0 - kept) * float(np.mean(trust * variance))
    return np.maximum(1.0 + kept * found, _MIN_GAIN), absorbed / 2.0
