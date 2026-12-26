"""Payload section of the new air format: coded bits to samples, samples to soft bits.

Self-contained and code-agnostic: :func:`modulate` takes the scrambled coded
bits, :func:`demodulate` the payload's samples and the channel the burst's
opening measured (:class:`~ofdm_link.phy.payload_channel.InitialChannel`).
What is where comes from a :class:`~ofdm_link.phy.payload_layout.PayloadLayout`.

**Bit order.**  Bits and LLRs are in the order of ``codec.map_symbols``: carriers
low to high, then symbols in time; inside a symbol all I bits, then all Q bits.
The LDPC codec works in NR order (I0 Q0 I1 Q1 ...); ``phy/label_order.py``
converts, and the caller applies it.

**LLR scale.**  ``log(P(0)/P(1))`` in natural log, max-log for 16QAM and 64QAM,
for the noise measured on this payload.  Not clipped and not normalised per
burst, so LLRs of different transmissions add up.

**Noise.**  One variance per segment, a segment being the data between two
midambles: noise that rises within a burst (this node's own transmission,
Wi-Fi) weakens the LLRs of the segments it hits and no others.  It is the error
of the pilots after equalization, so it holds what the channel estimate got
wrong as well.

**DC.**  A receiver's DC offset is not removed here.  With a frequency offset
corrected it is a tone between the null and carrier +-1.  30 dB below the signal
it costs 64QAM 0.07 dB and the others nothing (experiments/v6_payload); the B210s
measured below -70 dB.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import ArrayLike, NDArray

from . import native_backend
from .codec import MCS, map_symbols
from .payload_channel import InitialChannel, track_channel
from .payload_layout import (
    ACTIVE_CARRIERS,
    CP_LENGTH,
    DATA_COLUMNS,
    FFT_SIZE,
    PILOT_BASE,
    PILOT_COLUMNS,
    PILOT_POLARITY,
    SYMBOL_SAMPLES,
    PayloadError,
    PayloadLayout,
    data_positions,
    midamble,
    pilot_values,
)

__all__ = ["InitialChannel", "PayloadLayout", "PayloadReception", "demap", "demodulate", "modulate"]

_MODULATION = {2: MCS.QPSK, 4: MCS.QAM16, 6: MCS.QAM64}
_ACTIVE_BINS = ACTIVE_CARRIERS % FFT_SIZE
_DATA_BINS = _ACTIVE_BINS[DATA_COLUMNS]
_PILOT_BINS = _ACTIVE_BINS[PILOT_COLUMNS]
# A segment with fewer pilots than this many carriers (16 symbols of pilots)
# borrows the noise measured just before it to make up the difference.
_MIN_NOISE_CARRIERS = 128
# Noise floor relative to the signal: caps the SNR of a noiseless input at 60 dB.
_MIN_NOISE = 1e-6


@dataclass(frozen=True, slots=True)
class PayloadReception:
    """Soft bits of one payload, and how it was received.

    ``sinr_data_db`` is the signal over everything that is not the expected
    signal on the payload's known carriers (pilots and midambles): noise,
    clipping, phase noise, interference, tracking error.  It is defined like the
    reported preamble SNR (over the whole sample rate), so the two compare directly.
    ``noise_variance`` has one value per segment.  ``assumed_speed_kmh`` is the
    channel model used between the midambles, None without midambles.
    """

    llrs: NDArray[np.float32]
    sinr_data_db: float
    noise_variance: NDArray[np.float64]
    assumed_speed_kmh: float | None


def modulate(bits: ArrayLike, layout: PayloadLayout) -> NDArray[np.complex64]:
    """Samples of the payload whose coded bits, scrambled and in mapper order, are ``bits``.

    Every active carrier has the power of a header carrier, on average.
    """

    symbols = map_symbols(bits, _MODULATION[layout.bits_per_symbol])
    if symbols.size != layout.data_symbols * DATA_COLUMNS.size:
        raise PayloadError(f"the layout carries {layout.coded_bits} bits, not {np.size(bits)}")
    # For every OFDM symbol the row of ``symbols`` it carries, -1 for a midamble.
    source = np.full(layout.symbol_count, -1, dtype=np.int32)
    source[data_positions(layout)] = np.arange(layout.data_symbols)
    native = native_backend.module("tx")
    if native is not None:
        samples = np.empty(layout.sample_count, dtype=np.complex64)
        native.modulate_payload(
            symbols, source, layout.first_pilot_index, CP_LENGTH, _DATA_BINS, _PILOT_BINS,
            PILOT_BASE, PILOT_POLARITY, _ACTIVE_BINS, midamble(), samples,
        )
        return samples
    active = np.empty((layout.symbol_count, ACTIVE_CARRIERS.size), dtype=np.complex64)
    active[:, PILOT_COLUMNS] = pilot_values(layout)
    active[np.ix_(source >= 0, DATA_COLUMNS)] = symbols.reshape(layout.data_symbols, -1)
    active[source < 0] = midamble()
    grid = np.zeros((layout.symbol_count, FFT_SIZE), dtype=np.complex64)
    grid[:, _ACTIVE_BINS] = active
    useful = np.fft.ifft(grid, axis=1, norm="ortho")
    return np.concatenate((useful[:, -CP_LENGTH:], useful), axis=1).astype(np.complex64).reshape(-1)


def demodulate(
    samples: ArrayLike, channel: InitialChannel, layout: PayloadLayout
) -> PayloadReception:
    """Soft bits of one payload.

    ``samples`` are ``layout.sample_count`` samples with the frequency offset
    already corrected, in the phase and timing reference of ``channel``: if the
    opening's FFT windows were taken some samples early, these start as early.
    What is left of the frequency offset, and the sample clocks' drift, is
    tracked here; the drift has to stay inside the cyclic prefix.
    """

    received = spectra(samples, layout)
    pilots = pilot_values(layout).astype(np.complex64)
    midambles = layout.midamble_positions
    pilots[midambles] = midamble()[PILOT_COLUMNS]
    tracked = track_channel(received, pilots, midambles, midamble(), channel)
    response = tracked.response
    power = float(np.mean(np.abs(response) ** 2))
    floor = _MIN_NOISE * power

    # The pilots' error, segment by segment.
    rows = data_positions(layout)
    error = received[:, PILOT_COLUMNS] - response[:, PILOT_COLUMNS] * pilots
    error_energy = np.sum(np.abs(error[rows]) ** 2, axis=1, dtype=np.float64)
    segment = np.searchsorted(midambles, rows)
    count = layout.midamble_count + 1
    energy = np.bincount(segment, error_energy, count)
    freedom = np.bincount(segment, minlength=count) * tracked.pilot_freedom
    before = np.concatenate(([channel.noise_variance], tracked.midamble_noise))
    borrowed = np.clip(_MIN_NOISE_CARRIERS - freedom, 0.0, tracked.midamble_freedom)
    noise = np.maximum((energy + borrowed * before) / (freedom + borrowed), floor)

    total = np.sum(energy) + tracked.midamble_freedom * np.sum(tracked.midamble_noise)
    total_freedom = np.sum(freedom) + tracked.midamble_freedom * tracked.midamble_noise.size
    sinr = power / max(total / total_freedom, floor) * ACTIVE_CARRIERS.size / FFT_SIZE

    data = np.ix_(rows, DATA_COLUMNS)
    llrs = demap(received[data], response[data], noise[segment], layout.bits_per_symbol)
    return PayloadReception(llrs, float(10.0 * np.log10(sinr)), noise, tracked.assumed_speed_kmh)


def spectra(samples: ArrayLike, layout: PayloadLayout) -> NDArray[np.complex64]:
    """Every OFDM symbol on the active carriers: one row per symbol, unitary FFT."""

    values = np.asarray(samples, dtype=np.complex64)
    if values.shape != (layout.sample_count,):
        raise PayloadError(f"the layout has {layout.sample_count} samples, not {values.shape}")
    blocks = values.reshape(-1, SYMBOL_SAMPLES)[:, CP_LENGTH:]
    return np.fft.fft(blocks, axis=1, norm="ortho")[:, _ACTIVE_BINS].astype(np.complex64)


def demap(
    received: NDArray[np.complex64],
    response: NDArray[np.complex64],
    noise_variance: NDArray[np.float64],
    bits_per_symbol: int,
) -> NDArray[np.float32]:
    """Max-log LLRs of ``received = response * symbol + noise``, in mapper order.

    One row per OFDM symbol, with that symbol's noise variance.  The same
    values as ``soft.soft_demap_symbols``, before its clipping, in closed form:
    the levels of an axis are odd multiples of a half-spacing, so each bit's
    LLR is piecewise linear, and scaled by the channel's power it needs no
    division per carrier.
    """

    points = {2: 2.0, 4: 10.0, 6: 42.0}[bits_per_symbol]  # mean of level**2 over both axes
    matched = np.conj(response) * received * np.float32(np.sqrt(points))
    step = 2.0 * (response.real**2 + response.imag**2)  # two half-spacings, scaled alike
    scale = (4.0 / (points * np.asarray(noise_variance))).astype(np.float32)[:, None]
    half = bits_per_symbol // 2
    llrs = np.empty((*received.shape, bits_per_symbol), dtype=np.float32)
    for first, axis in ((0, matched.real), (half, matched.imag)):
        if half == 1:
            llrs[..., first] = axis * scale
            continue
        size = np.abs(axis)
        sign_bit = size + np.maximum(size - step, 0.0)
        if half == 2:
            llrs[..., first + 1] = (size - step) * scale
        else:
            middle = size - 2.0 * step
            outer = np.maximum(size - 3.0 * step, 0.0)
            sign_bit += np.maximum(middle, 0.0) + outer
            llrs[..., first + 1] = (middle + np.minimum(size - step, 0.0) + outer) * scale
            llrs[..., first + 2] = (np.abs(middle) - step) * scale
        llrs[..., first] = -np.copysign(sign_bit, axis) * scale
    return llrs.reshape(-1)
