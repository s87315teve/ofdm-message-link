"""The long-range opening (MCS 20-23): long preamble and a SIG sent six times (SPEC v6.1 2.3).

::

    | long preamble 832 | SIG x 6 1440 | [SIG2 x 6 1440] | payload ...

The SIG is the short opening's: the same 48 bits, code and 3 BPSK symbols.  The
three symbols are sent six times over, and round ``r`` puts on data carrier ``j``
what the first round has on carrier ``(j + 8 r) mod 48``, so no fade hits the same
bit twice.  The receiver turns the soft bits back and adds them.

The preamble has no guards between its segments, so it is not read symbol by symbol:
all of it is one known input, and 20 delay taps (3 samples before the start to 16
after) are fitted to it by least squares.  What the fit leaves is noise.  Once the SIG
has decoded, its 18 symbols are known too and refine frequency offset and channel.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray

from .burst import BurstConfig, BurstDecodeError
from .channel import ChannelEstimate, ChannelEstimationError
from .header_v5 import (
    V5_HEADER_OFDM_SYMBOL_COUNT,
    V5HeaderDecodeError,
    decode_sig_body,
    encode_sig_body,
    sig_symbols,
)
from .ofdm import OfdmNumerology, modulate_ofdm, pilot_symbols
from .opening import OpeningReception
from .payload_channel import InitialChannel
from .payload_layout import KnownCells
from .sync_long import (
    ACTIVE_CARRIERS,
    LONG_PREAMBLE_SAMPLES,
    SEGMENT_SAMPLES,
    LongCandidate,
    long_preamble,
)
from .sync_v5 import LtfMeasurement, correct_v5_cfo

SIG_ROUNDS = 6
_ROUND_SHIFT = 8  # carriers from one round to the next
_SIG_SYMBOLS = SIG_ROUNDS * V5_HEADER_OFDM_SYMBOL_COUNT
_CP, _FFT = 16, 64
_SYMBOL_SAMPLES = _CP + _FFT
_SIG_END = LONG_PREAMBLE_SAMPLES + _SIG_SYMBOLS * _SYMBOL_SAMPLES
_NUMEROLOGY = OfdmNumerology()
_PILOT_COLUMNS = np.searchsorted(ACTIVE_CARRIERS, _NUMEROLOGY.pilot_carriers)
_DATA_COLUMNS = np.searchsorted(ACTIVE_CARRIERS, _NUMEROLOGY.data_carriers)
_EARLY_TAPS = 3
_DELAYS = np.arange(-_EARLY_TAPS, 17)
# The last samples would need the header's first ones, which are not known yet.
_FIT_SAMPLES = LONG_PREAMBLE_SAMPLES - _EARLY_TAPS
_WHOLE_SEGMENTS = _FIT_SAMPLES // SEGMENT_SAMPLES
# The preamble as a number of training symbols, and the noise dimensions it has in band.
_PREAMBLE_SYMBOLS = _FIT_SAMPLES / _FFT
_IN_BAND = _PREAMBLE_SYMBOLS * ACTIVE_CARRIERS.size
# Out of band the preamble has no energy: a little diagonal loading keeps the fit defined.
_RIDGE = 1e-3
_PHASE_WINDOW = 9  # header symbols whose pilots are averaged for the common phase
_CFO_REFINEMENTS = 3
# Caps a noiseless reading at 60 dB, as the LTF measurement does.
_MINIMUM_NOISE_FRACTION = 1e-6


@dataclass(frozen=True, slots=True)
class PreambleFit:
    """The channel the preamble shows.

    ``taps`` are the gains at delays -3 to 16.  ``noise_variance`` is per carrier and in
    band, and ``signal_power`` the mean ``|H|^2`` with the fit's own noise taken off: the
    two numbers the LTF pair gives for a short opening.
    """

    taps: NDArray[np.complex128]
    noise_variance: float
    signal_power: float

    def channel(self, backoff: int) -> NDArray[np.complex128]:
        """On the 52 active carriers, for FFT windows that start ``backoff`` samples early."""

        return _steering(backoff) @ self.taps


@dataclass(frozen=True, slots=True)
class LongSigReception:
    """The long opening up to its CRC-checked SIG: all that is needed to bound the burst."""

    body: int
    candidate: LongCandidate


@lru_cache(maxsize=16)
def _steering(backoff: int) -> NDArray[np.complex128]:
    return np.exp(-2j * np.pi / _FFT * np.outer(ACTIVE_CARRIERS, _DELAYS + backoff))


@lru_cache(maxsize=1)
def _fit_matrices() -> tuple[NDArray[np.complex128], NDArray[np.complex128], float]:
    """Taps to samples, samples to taps, and the fit's noise per carrier for unit noise."""

    margin = _DELAYS.size
    known = np.pad(long_preamble().astype(np.complex128), margin)
    model = known[np.arange(_FIT_SAMPLES)[:, None] - _DELAYS + margin]
    gram = model.conj().T @ model
    loading = _RIDGE * np.trace(gram).real / _DELAYS.size * np.eye(_DELAYS.size)
    solve = np.linalg.solve(gram + loading, model.conj().T)
    gain = float(np.mean(np.sum(np.abs(_steering(0) @ solve) ** 2, axis=1)))
    return model, solve, gain


def _fit_preamble(corrected: NDArray[np.complex64]) -> PreambleFit | None:
    """``corrected`` starts at the preamble; None if it does not hold one."""

    model, solve, gain = _fit_matrices()
    received = corrected[:_FIT_SAMPLES]
    taps = solve @ received
    rest = (received - model @ taps)[: _WHOLE_SEGMENTS * SEGMENT_SAMPLES]
    spectra = np.fft.fft(rest.reshape(_WHOLE_SEGMENTS, SEGMENT_SAMPLES), axis=1, norm="ortho")
    left = np.abs(spectra[:, ACTIVE_CARRIERS % _FFT]) ** 2
    noise = float(np.mean(left)) / (1.0 - _DELAYS.size / _IN_BAND)
    signal = float(np.mean(np.abs(_steering(0) @ taps) ** 2)) - gain * noise
    if not (signal > 0.0 and np.isfinite(noise)):
        return None
    return PreambleFit(taps, max(noise, signal * _MINIMUM_NOISE_FRACTION), signal)


def measure_long_preamble(
    values: NDArray[np.complex64], candidate: LongCandidate
) -> LtfMeasurement | None:
    """What ``measure_ltf_pair`` gives for a short opening; None if it cannot be measured.

    ``streaming.link_snr_db`` takes either, and the two SNRs mean the same.
    """

    part = values[candidate.start : candidate.start + LONG_PREAMBLE_SAMPLES]
    if part.size < LONG_PREAMBLE_SAMPLES:
        return None
    fit = _fit_preamble(correct_v5_cfo(part, start=candidate.start, acquisition=candidate))
    if fit is None:
        return None
    try:
        estimate = ChannelEstimate(
            fit.channel(0).astype(np.complex64), _NUMEROLOGY.active_carriers
        )
    except ChannelEstimationError:
        return None
    return LtfMeasurement(
        least_squares=estimate,
        noise_variance=fit.noise_variance,
        signal_power=fit.signal_power,
        degrees_of_freedom=round(_IN_BAND) - _DELAYS.size,
    )


def _observe(
    values: NDArray[np.complex64], candidate: LongCandidate, backoff: int
) -> tuple[NDArray[np.complex64], PreambleFit, NDArray[np.complex128]]:
    """The opening with the candidate's frequency offset removed, the preamble's fit, and the
    SIG's 18 symbols on the active carriers."""

    start = candidate.start
    corrected = correct_v5_cfo(
        values[start : start + _SIG_END], start=start, acquisition=candidate
    )
    fit = _fit_preamble(corrected)
    if fit is None:
        raise BurstDecodeError(
            "fixed signaling header decode failed: the long preamble is unusable"
        )
    first = LONG_PREAMBLE_SAMPLES + _CP - backoff
    windows = first + _SYMBOL_SAMPLES * np.arange(_SIG_SYMBOLS)[:, None] + np.arange(_FFT)
    spectra = np.fft.fft(corrected[windows], axis=1, norm="ortho")
    return corrected, fit, spectra[:, ACTIVE_CARRIERS % _FFT]


def _common_phase(matched: NDArray[np.complex128]) -> NDArray[np.float64]:
    """Phase of every header symbol, averaged over its neighbours."""

    return np.angle(np.convolve(matched, np.ones(_PHASE_WINDOW), mode="same"))


def _sent_rounds(body: int) -> NDArray[np.complex64]:
    """The SIG's 18 x 48 data symbols."""

    once = sig_symbols(encode_sig_body(body)).reshape(V5_HEADER_OFDM_SYMBOL_COUNT, -1)
    return np.concatenate(
        [np.roll(once, -_ROUND_SHIFT * index, axis=1) for index in range(SIG_ROUNDS)]
    )


def receive_long_sig(
    values: NDArray[np.complex64], candidate: LongCandidate, settings: BurstConfig
) -> LongSigReception:
    """Decode the SIG after a detected long preamble; the fields are not looked at.

    Raises :class:`BurstDecodeError` as the short opening does: with
    ``required_sample_count`` when samples are missing, else "fixed signaling header
    decode failed: ...".
    """

    end = candidate.start + _SIG_END
    if end > values.size:
        raise BurstDecodeError(
            "truncated burst before the fixed signaling header", required_sample_count=end
        )
    backoff = settings.v5.fft_backoff_samples
    _, fit, received = _observe(values, candidate, backoff)
    channel = fit.channel(backoff)
    matched = received * np.conj(channel)
    pilots = pilot_symbols(_SIG_SYMBOLS, version=settings.pilot_version)
    phase = _common_phase(np.sum(matched[:, _PILOT_COLUMNS] * pilots, axis=1))
    level = matched[:, _DATA_COLUMNS] * np.exp(-1j * phase)[:, None]
    llrs = (4.0 / fit.noise_variance * level.real).reshape(SIG_ROUNDS, -1, _DATA_COLUMNS.size)
    combined = sum(
        np.roll(llrs[index], _ROUND_SHIFT * index, axis=1) for index in range(SIG_ROUNDS)
    )
    try:
        body = decode_sig_body(combined.reshape(-1))
    except V5HeaderDecodeError as error:
        raise BurstDecodeError(f"fixed signaling header decode failed: {error}") from error
    return LongSigReception(body, candidate)


def _refine_cfo(
    candidate: LongCandidate,
    corrected: NDArray[np.complex64],
    fit: PreambleFit,
    received: NDArray[np.complex128],
    sent: NDArray[np.complex64],
    backoff: int,
) -> LongCandidate:
    """The frequency offset left over the whole opening: a line through its phases."""

    model, _, _ = _fit_matrices()
    whole = _WHOLE_SEGMENTS * SEGMENT_SAMPLES
    preamble = corrected[:whole] * np.conj(model[:whole] @ fit.taps)
    phasors = np.concatenate((
        preamble.reshape(_WHOLE_SEGMENTS, SEGMENT_SAMPLES).sum(axis=1),
        np.sum(received * np.conj(fit.channel(backoff) * sent), axis=1),
    ))
    times = np.concatenate((
        SEGMENT_SAMPLES * np.arange(_WHOLE_SEGMENTS) + SEGMENT_SAMPLES / 2,
        _sig_centres() - backoff,
    ))
    angle = np.unwrap(np.angle(phasors))
    weight = np.abs(phasors)
    offset = times - np.sum(weight * times) / np.sum(weight)
    slope = np.sum(weight * offset * angle) / np.sum(weight * offset**2)
    return replace(candidate, cfo=candidate.cfo + float(slope) * _FFT / (2.0 * np.pi))


def _sig_centres() -> NDArray[np.float64]:
    """Middle of each header symbol's useful part, from the preamble's first sample."""

    first = LONG_PREAMBLE_SAMPLES + _CP + _FFT / 2
    return first + _SYMBOL_SAMPLES * np.arange(_SIG_SYMBOLS)


class LongOpening:
    """The long preamble, and 18 BPSK symbols per header body."""

    kind = "long"

    def header_symbols(self, has_sig2: bool) -> int:
        return _SIG_SYMBOLS * (2 if has_sig2 else 1)

    def sample_count(self, has_sig2: bool) -> int:
        return LONG_PREAMBLE_SAMPLES + _SYMBOL_SAMPLES * self.header_symbols(has_sig2)

    def transmit(self, bodies: tuple[int, ...], settings: BurstConfig) -> NDArray[np.complex64]:
        header = modulate_ofdm(
            np.concatenate([_sent_rounds(body) for body in bodies]).reshape(-1),
            settings.numerology,
            first_symbol_index=0,
            pilot_version=settings.pilot_version,
        )
        return np.concatenate((long_preamble(), header.samples)).astype(np.complex64, copy=False)

    def receive(
        self,
        values: NDArray[np.complex64],
        acquisition: LongCandidate,
        settings: BurstConfig,
        sig: LongSigReception | None = None,
    ) -> OpeningReception:
        """``sig``: what :func:`receive_long_sig` returned, if the caller already has it.

        The payload is to be corrected with the ``acquisition`` returned, whose
        frequency offset is refined on the whole opening.
        """

        sig = receive_long_sig(values, acquisition, settings) if sig is None else sig
        backoff = settings.v5.fft_backoff_samples
        sent = np.empty((_SIG_SYMBOLS, ACTIVE_CARRIERS.size), dtype=np.complex64)
        sent[:, _DATA_COLUMNS] = _sent_rounds(sig.body)
        sent[:, _PILOT_COLUMNS] = pilot_symbols(_SIG_SYMBOLS, version=settings.pilot_version)

        candidate = sig.candidate
        for _ in range(_CFO_REFINEMENTS):
            seen = _observe(values, candidate, backoff)
            candidate = _refine_cfo(candidate, *seen, sent, backoff)
        _, fit, received = _observe(values, candidate, backoff)

        # Each header symbol is one more estimate of the channel; phase noise turned off.
        channel = fit.channel(backoff)
        estimates = received * np.conj(sent)
        phase = _common_phase(estimates @ np.conj(channel))
        estimates = estimates * np.exp(-1j * phase)[:, None]
        error = float(np.mean(np.abs(estimates - channel) ** 2))
        header_noise = max(error / (1.0 + _fit_matrices()[2]), 1e-12)
        training = _PREAMBLE_SYMBOLS + _SIG_SYMBOLS
        average = (_PREAMBLE_SYMBOLS * channel + np.sum(estimates, axis=0)) / training
        centre = (
            _PREAMBLE_SYMBOLS * _FIT_SAMPLES / 2 + np.sum(_sig_centres())
        ) / training
        noise = {
            "max": max(header_noise, fit.noise_variance),
            "header": header_noise,
            "ltf": fit.noise_variance,
        }[settings.v5.llr_noise_source]
        return OpeningReception(
            body=sig.body,
            payload_start=candidate.start + _SIG_END,
            channel=InitialChannel(
                average.astype(np.complex64), noise, round(training), float(centre) - _SIG_END
            ),
            header_cells=KnownCells(
                fit.signal_power * sent.size, header_noise * sent.size, sent.size
            ),
            header_noise_variance=header_noise,
            preamble_noise_variance=fit.noise_variance,
            kind=self.kind,
            acquisition=candidate,
        )


LONG_OPENING = LongOpening()
