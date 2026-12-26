"""The second header body (SIG2) of a retransmission, after either opening.

It has the coding, the repetition and the pilots of the SIG before it, whose pilot
indices it continues, so the opening's channel estimate reads it.  It is not used as
training itself: the payload starts one header later and is otherwise received as ever.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
from numpy.typing import NDArray

from .burst import BurstConfig, BurstDecodeError
from .header_v5 import V5_HEADER_OFDM_SYMBOL_COUNT, V5HeaderDecodeError, decode_sig_body
from .header_v6 import V6Header, V6Sig2
from .ofdm import OfdmNumerology, pilot_symbols
from .opening import OpeningReception, opening_for
from .sync_long import ACTIVE_CARRIERS, LongCandidate
from .sync_v5 import V5Acquisition, correct_v5_cfo

_CP, _FFT = 16, 64
_SYMBOL_SAMPLES = _CP + _FFT
_ROUND_SHIFT = 8  # carriers from one repetition to the next, as in the SIG
_NUMEROLOGY = OfdmNumerology()
_PILOTS = np.searchsorted(ACTIVE_CARRIERS, _NUMEROLOGY.pilot_carriers)
_DATA = np.searchsorted(ACTIVE_CARRIERS, _NUMEROLOGY.data_carriers)
_PHASE_WINDOW = {"short": 3, "long": 9}  # symbols whose pilots are averaged


class LongerHeaderError(BurstDecodeError):
    """The SIG announces a SIG2 whose samples are not here yet (``required_sample_count``)."""


def receive_sig2(
    values: NDArray[np.complex64],
    header: V6Header,
    opening: OpeningReception,
    acquisition: V5Acquisition | LongCandidate,
    settings: BurstConfig,
) -> tuple[V6Sig2, OpeningReception]:
    """The SIG2 that follows a decoded SIG, and the opening with the payload moved past it."""

    symbols = opening_for(opening.kind).header_symbols(has_sig2=False)
    length = symbols * _SYMBOL_SAMPLES
    start = opening.payload_start
    if start + length > values.size:
        raise LongerHeaderError(
            "truncated burst before its second header", required_sample_count=start + length
        )
    first = start - settings.v5.fft_backoff_samples
    samples = correct_v5_cfo(values[first : first + length], start=first, acquisition=acquisition)
    received = np.fft.fft(
        samples.reshape(symbols, _SYMBOL_SAMPLES)[:, _CP:], axis=1, norm="ortho"
    )[:, ACTIVE_CARRIERS % _FFT]
    matched = received * np.conj(opening.channel.coefficients)
    pilots = pilot_symbols(symbols, first_symbol_index=symbols, version=settings.pilot_version)
    phase = np.angle(np.convolve(
        np.sum(matched[:, _PILOTS] * pilots, axis=1),
        np.ones(_PHASE_WINDOW[opening.kind]), mode="same",
    ))
    level = (matched[:, _DATA] * np.exp(-1j * phase)[:, None]).real
    llrs = 4.0 / max(opening.channel.noise_variance, 1e-12) * level
    rounds = llrs.reshape(-1, V5_HEADER_OFDM_SYMBOL_COUNT, _DATA.size)
    combined = sum(np.roll(part, _ROUND_SHIFT * i, axis=1) for i, part in enumerate(rounds))
    try:
        sig2 = V6Sig2.from_body(
            decode_sig_body(combined.reshape(-1).astype(np.float32)),
            block_count=header.block_count,
        )
    except V5HeaderDecodeError as error:
        raise BurstDecodeError(f"fixed signaling header decode failed: {error}") from error
    channel = replace(opening.channel, centre_sample=opening.channel.centre_sample - length)
    return sig2, replace(opening, payload_start=start + length, channel=channel)
