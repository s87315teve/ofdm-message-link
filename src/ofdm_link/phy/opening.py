"""The part of a burst before its payload: preamble and header, sent and received.

An :class:`Opening` is one way to do it.  The short one (STF, LTF, 3 SIG symbols;
exactly the v5 burst's) is here; the long one, for MCS 20-23, is in
:mod:`.opening_long`.

An opening carries 48-bit header bodies and does not know their fields: v5 and v6
bursts share the short opening, and the body's version nibble tells them apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from .burst import BurstConfig, BurstDecodeError, BurstValidationError
from .channel import (
    ChannelEstimate,
    EqualizedBatch,
    RefinedChannel,
    _numerology_indices,
    equalize_with_pilots,
    refine_channel_estimate,
)
from .header_v5 import (
    V5_HEADER_LLR_CLIP,
    V5_HEADER_OFDM_SYMBOL_COUNT,
    V5HeaderDecodeError,
    decode_sig_body,
    encode_sig_body,
    sig_symbols,
)
from .ofdm import modulate_ofdm, pilot_symbols
from .payload_channel import InitialChannel
from .sync_long import LongCandidate
from .sync_v5 import (
    V5_FIXED_LENGTH,
    V5_SIG_OFFSET,
    LtfMeasurement,
    V5Acquisition,
    correct_v5_cfo,
    generate_ltf,
    generate_stf,
    measure_ltf_pair,
)

_SYMBOL_SAMPLES = 80
# Middle of the useful part of L1, L2 and the first SIG symbol, from the first STF sample.
_LTF_CENTRES = (224, 288)
_FIRST_SIG_CENTRE = 368
# The SIG is equalized with a 20-tap channel fitted to 2 x 52 LTF carriers; that
# estimate's error adds this share to the error seen on the SIG symbols.
_LTF_ESTIMATE_ERROR = 20.0 / 104.0


class UnsupportedOpeningError(BurstValidationError):
    """Raised when an entry names an opening this version does not have."""


@dataclass(frozen=True, slots=True)
class KnownCells:
    """Signal and error energy summed over carriers whose symbols are known (SPEC v6.1 3.4)."""

    signal: float
    error: float
    count: int


@dataclass(frozen=True, slots=True)
class OpeningReception:
    """What the payload receiver needs from a decoded opening.

    ``body`` is the CRC-checked 48-bit header.  ``payload_start`` indexes the
    buffer the opening was received from.  ``channel`` averages every known
    symbol of the opening.  ``acquisition`` is given when the opening refined it:
    the payload's frequency offset is then corrected with this one.
    """

    body: int
    payload_start: int
    channel: InitialChannel
    header_cells: KnownCells
    header_noise_variance: float
    preamble_noise_variance: float
    kind: str = "short"
    acquisition: LongCandidate | None = None


class Opening(Protocol):
    """One kind of opening.  ``has_sig2``: a second header body follows the first."""

    kind: str

    def header_symbols(self, has_sig2: bool) -> int:
        """Header symbols, which take the first pilot indices of the burst."""

    def sample_count(self, has_sig2: bool) -> int:
        """Samples before the payload."""

    def transmit(self, bodies: tuple[int, ...], settings: BurstConfig) -> NDArray[np.complex64]:
        """Samples of the opening with one or two header bodies."""

    def receive(
        self, values: NDArray[np.complex64], acquisition, settings: BurstConfig
    ) -> OpeningReception:
        """Decode the opening found at ``acquisition``; :class:`BurstDecodeError` if it fails."""


@dataclass(frozen=True, slots=True)
class SigReception:
    """The short opening up to its CRC-checked SIG: what v5 and v6 both start from."""

    body: int
    ltf: LtfMeasurement
    refined: RefinedChannel
    corrected_sig: NDArray[np.complex64]
    equalized_sig: EqualizedBatch


def receive_sig(
    values: NDArray[np.complex64], acquisition: V5Acquisition, settings: BurstConfig
) -> SigReception:
    """Measure the LTF pair and decode the SIG of an acquired short opening."""

    rx = settings.v5
    numerology = settings.numerology
    sig_start = acquisition.stf_start + V5_SIG_OFFSET
    fixed_end = acquisition.stf_start + V5_FIXED_LENGTH
    if fixed_end > values.size:
        # Wait for the SIG rather than give the burst up: the preamble was
        # found, and a stream that cut the segment short can extend it.
        raise BurstDecodeError(
            "truncated burst before the fixed signaling header",
            required_sample_count=fixed_end,
        )
    # Every FFT window -- LTF, SIG, payload -- starts this many samples into
    # its cyclic prefix, so the linear phase it costs is the same everywhere
    # and the LTF channel estimate carries it to the data.
    backoff = rx.fft_backoff_samples
    try:
        # ``values`` were checked by the caller (_input_samples, or the
        # stream's buffer, which is checked on the way in).
        ltf = measure_ltf_pair(
            values,
            acquisition,
            numerology,
            average=rx.ltf_average,
            backoff=backoff,
            assume_finite=True,
        )
        if ltf is None:
            raise BurstDecodeError(
                "fixed signaling header decode failed: the LTF pair is unusable"
            )
        refined = (
            refine_channel_estimate(
                ltf.least_squares,
                numerology,
                preamble_noise_variance=ltf.noise_variance,
                preamble_degrees_of_freedom=ltf.degrees_of_freedom,
                averaged_symbols=2 if rx.ltf_average else 1,
            )
            if rx.channel_smoothing
            else RefinedChannel(ltf.least_squares, ltf.noise_variance, False)
        )
        corrected_sig = correct_v5_cfo(
            values[sig_start - backoff : fixed_end - backoff],
            start=sig_start - backoff,
            acquisition=acquisition,
        )
        equalized_sig = equalize_with_pilots(
            corrected_sig,
            refined.estimate,
            numerology,
            first_symbol_index=0,
            pilot_version=settings.pilot_version,
            common_phase_only=True,
        )
        symbols = equalized_sig.data_symbols.reshape(-1)
        enhancement = equalized_sig.noise_enhancement.reshape(-1)
        llrs = np.clip(
            4.0 * symbols.real / (enhancement * refined.noise_variance),
            -V5_HEADER_LLR_CLIP,
            V5_HEADER_LLR_CLIP,
        ).astype(np.float32)
        body = decode_sig_body(llrs)
    except BurstDecodeError:
        raise
    except (V5HeaderDecodeError, ValueError) as error:
        raise BurstDecodeError(f"fixed signaling header decode failed: {error}") from error
    return SigReception(body, ltf, refined, corrected_sig, equalized_sig)


def known_symbol_noise(reference: NDArray[np.complex64], equalized: EqualizedBatch) -> float:
    """Pre-equalization noise variance of a decoded header, whose symbols are then known."""

    error = np.abs(equalized.data_symbols - reference.reshape(equalized.data_symbols.shape)) ** 2
    return float(max(np.mean(error / equalized.noise_enhancement), 1e-12))


def average_with_sig(
    least_squares: ChannelEstimate,
    averaged: int,
    corrected_sig: NDArray[np.complex64],
    reference: NDArray[np.complex64],
    equalized_sig: EqualizedBatch,
    settings: BurstConfig,
) -> tuple[ChannelEstimate, int]:
    """The LTF estimate averaged with the three decoded SIG symbols as training.

    A SIG whose CRC passed is known on every active carrier: its BPSK data
    (``reference``) and its pilots.  Each symbol's estimate is turned back by the
    common phase the SIG equalizer measured against the LTF estimate (CFO residue,
    phase noise), so all estimates share the LTF's phase reference; the
    timing they share through the FFT backoff needs nothing.  Returns the
    per-carrier average and how many symbols it holds.
    """

    numerology = settings.numerology
    indices = _numerology_indices(numerology)
    block = numerology.fft_size + numerology.cp_length
    blocks = corrected_sig.reshape(-1, block)[:, numerology.cp_length:]
    received = np.fft.fft(blocks, axis=1, norm="ortho")[:, indices.active_bins]
    known = np.empty(received.shape, dtype=np.complex128)
    known[:, indices.data_indices] = reference.reshape(received.shape[0], -1)
    known[:, indices.pilot_indices] = pilot_symbols(
        received.shape[0], first_symbol_index=0, version=settings.pilot_version
    )
    rotation = np.exp(-1j * np.asarray(equalized_sig.common_phase_rad))[:, None]
    total = averaged * least_squares.coefficients.astype(np.complex128) + np.sum(
        received / known * rotation, axis=0
    )
    count = averaged + received.shape[0]
    return (
        ChannelEstimate((total / count).astype(np.complex64), least_squares.active_carriers),
        count,
    )


@lru_cache(maxsize=1)
def short_preamble() -> NDArray[np.complex64]:
    """STF and LTF."""

    preamble = np.concatenate((generate_stf(), generate_ltf())).astype(np.complex64)
    preamble.setflags(write=False)
    return preamble


class ShortOpening:
    """STF, LTF, and 3 BPSK symbols per header body."""

    kind = "short"

    def header_symbols(self, has_sig2: bool) -> int:
        return V5_HEADER_OFDM_SYMBOL_COUNT * (2 if has_sig2 else 1)

    def sample_count(self, has_sig2: bool) -> int:
        return V5_SIG_OFFSET + _SYMBOL_SAMPLES * self.header_symbols(has_sig2)

    def transmit(self, bodies: tuple[int, ...], settings: BurstConfig) -> NDArray[np.complex64]:
        header = modulate_ofdm(
            np.concatenate([sig_symbols(encode_sig_body(body)) for body in bodies]),
            settings.numerology,
            first_symbol_index=0,
            pilot_version=settings.pilot_version,
        )
        return np.concatenate((short_preamble(), header.samples)).astype(np.complex64, copy=False)

    def receive(
        self,
        values: NDArray[np.complex64],
        acquisition: V5Acquisition,
        settings: BurstConfig,
        sig: SigReception | None = None,
    ) -> OpeningReception:
        """``sig``: what :func:`receive_sig` returned, if the caller already has it."""

        sig = receive_sig(values, acquisition, settings) if sig is None else sig
        rx = settings.v5
        reference = sig_symbols(encode_sig_body(sig.body))
        header_noise = known_symbol_noise(reference, sig.equalized_sig)
        estimate, averaged = sig.ltf.least_squares, 2 if rx.ltf_average else 1
        centres = list(_LTF_CENTRES[:averaged])
        if rx.sig_channel_training:
            estimate, averaged = average_with_sig(
                estimate, averaged, sig.corrected_sig, reference, sig.equalized_sig, settings
            )
            centres += [_FIRST_SIG_CENTRE + _SYMBOL_SAMPLES * index
                        for index in range(V5_HEADER_OFDM_SYMBOL_COUNT)]
        noise = {
            "max": max(header_noise, sig.refined.noise_variance),
            "header": header_noise,
            "ltf": sig.refined.noise_variance,
        }[rx.llr_noise_source]
        power = float(np.mean(np.abs(sig.refined.estimate.coefficients) ** 2))
        return OpeningReception(
            body=sig.body,
            payload_start=acquisition.stf_start + V5_FIXED_LENGTH,
            channel=InitialChannel(
                estimate.coefficients, noise, averaged, float(np.mean(centres)) - V5_FIXED_LENGTH
            ),
            header_cells=KnownCells(
                power * reference.size,
                header_noise / (1.0 + _LTF_ESTIMATE_ERROR) * reference.size,
                reference.size,
            ),
            header_noise_variance=header_noise,
            preamble_noise_variance=sig.ltf.noise_variance,
        )


SHORT_OPENING = ShortOpening()


def opening_for(kind: str) -> Opening:
    """The opening of that kind; :class:`UnsupportedOpeningError` if there is none."""

    if kind == "short":
        return SHORT_OPENING
    if kind == "long":
        from .opening_long import LONG_OPENING  # which imports this module

        return LONG_OPENING
    raise UnsupportedOpeningError(f"there is no {kind!r} opening")
