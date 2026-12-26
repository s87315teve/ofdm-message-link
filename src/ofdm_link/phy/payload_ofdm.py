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

**Noise.**  Every data symbol has its own variance, so noise that rises within a
burst (this node's own transmission, Wi-Fi) weakens the LLRs it hits and few
others.  It is the error of the pilots after equalization, and so holds what the
channel estimate got wrong as well, averaged over the symbol and the 8 data
symbols on either side.  The window counts data symbols only: it runs across
midambles without using them.  At the ends of the payload it is cut, down to 9
symbols, and not moved inwards.  Only a payload with fewer pilots than that in
the window (up to 8 data symbols) fills up with the noise the opening measured.
Where the windows of a payload differ no more than chance makes them, they are
drawn towards their mean: steady noise is averaged over the whole payload.

**Hit symbols.**  When this node's own signal comes on or goes off, the phase of
what a B210 receives jumps by about 0.3 rad for 10 us: one or two symbols are 12 dB
worse than their neighbours, and LLRs scaled for the neighbours' noise are wrong and
sure of it, which costs a high-rate block.  A symbol whose pilots are that far off
gets a common phase and a noise variance of its own, from its own pilots.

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
    KnownCells,
    PayloadError,
    PayloadLayout,
    data_positions,
    midamble,
    pilot_values,
)

__all__ = [
    "InitialChannel", "KnownCells", "PayloadLayout", "PayloadReception", "demap", "demodulate",
    "modulate",
]

_MODULATION = {2: MCS.QPSK, 4: MCS.QAM16, 6: MCS.QAM64}
_ACTIVE_BINS = ACTIVE_CARRIERS % FFT_SIZE
_DATA_BINS = _ACTIVE_BINS[DATA_COLUMNS]
_PILOT_BINS = _ACTIVE_BINS[PILOT_COLUMNS]
# Data symbols on either side whose pilots measure a symbol's noise with its own.
_NOISE_HALF_WINDOW = 8
# With fewer pilots than this in the window the opening's noise makes up the difference.
# The cut window at the end of a longer payload, 9 symbols, holds more.
_MIN_NOISE_CARRIERS = 64
# A symbol is hit when its pilots' error is this many times the median of the window's.
# With noise alone about 5 symbols in a million are.
_HIT_RATIO = 4.0
# Noise floor relative to the signal: caps the SNR of a noiseless input at 60 dB.
_MIN_NOISE = 1e-6


@dataclass(frozen=True, slots=True)
class PayloadReception:
    """Soft bits of one payload, and how it was received.

    ``known`` compares the payload's pilots and midambles with what was expected:
    its error is noise, clipping, phase noise, interference and tracking error.
    Add the header's before turning it into decibels; ``sinr_data_db`` is the
    payload's alone.  ``noise_variance`` is what the LLRs of each data symbol were
    scaled with.  ``assumed_speed_kmh`` is the channel model used between the
    midambles, None without midambles.  ``residual_cfo`` is the frequency offset
    that was left in the samples, in cycles per sample.  ``symbols`` are the equalized data symbols
    in the order of the bits, only when asked for.
    """

    llrs: NDArray[np.float32]
    known: KnownCells
    noise_variance: NDArray[np.float64]
    assumed_speed_kmh: float | None
    residual_cfo: float
    symbols: NDArray[np.complex64] | None = None

    @property
    def sinr_data_db(self) -> float:
        return self.known.sinr_db

    @property
    def cfo_share(self) -> float:
        """How much of the error is the residual frequency offset leaking between carriers."""

        leaked = np.pi**2 / 3.0 * (self.residual_cfo * FFT_SIZE) ** 2
        return leaked * self.known.signal / max(self.known.error, 1e-30)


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
    samples: ArrayLike,
    channel: InitialChannel,
    layout: PayloadLayout,
    *,
    with_symbols: bool = False,
) -> PayloadReception:
    """Soft bits of one payload.

    ``samples`` are ``layout.sample_count`` samples with the frequency offset
    already corrected, in the phase and timing reference of ``channel``: if the
    opening's FFT windows were taken some samples early, these start as early.
    What is left of the frequency offset, and the sample clocks' drift, is
    tracked here; the drift has to stay inside the cyclic prefix.
    ``with_symbols`` also returns the equalized symbols, for a constellation plot.
    """

    received = spectra(samples, layout)
    pilots = pilot_values(layout).astype(np.complex64)
    midambles = layout.midamble_positions
    pilots[midambles] = midamble()[PILOT_COLUMNS]
    tracked = track_channel(received, pilots, midambles, midamble(), channel)
    response = tracked.response
    rows = data_positions(layout)
    expected = response[:, PILOT_COLUMNS] * pilots
    error = np.abs(received[rows][:, PILOT_COLUMNS] - expected[rows]) ** 2
    error = np.sum(error, axis=1, dtype=np.float64)
    hit, usual = _hit_symbols(error)
    noise = _windowed_noise(
        np.where(hit, usual, error), tracked.pilot_freedom, channel.noise_variance
    )
    if np.any(hit):
        struck = rows[hit]
        seen = received[struck][:, PILOT_COLUMNS] * np.conj(expected[struck])
        turn = np.exp(1j * np.angle(np.sum(seen, axis=1, keepdims=True))).astype(np.complex64)
        response[struck] *= turn
        left = np.abs(received[struck][:, PILOT_COLUMNS] - expected[struck] * turn) ** 2
        own = np.sum(left, axis=1, dtype=np.float64) / (PILOT_COLUMNS.size - 0.5)
        noise[hit] = np.maximum(noise[hit], own)
    noise = np.maximum(noise, _MIN_NOISE * float(np.mean(np.abs(response) ** 2)))

    # Energies per known cell; the error by its degrees of freedom, then for all cells.
    pilot_count, midamble_count = PILOT_COLUMNS.size, ACTIVE_CARRIERS.size
    known = KnownCells(
        signal=float(
            np.sum(np.abs(expected[rows]) ** 2, dtype=np.float64)
            + np.sum(np.abs(response[midambles]) ** 2, dtype=np.float64)
        ),
        error=float(
            np.sum(error) * pilot_count / tracked.pilot_freedom
            + np.sum(tracked.midamble_noise) * midamble_count
        ),
        count=pilot_count * rows.size + midamble_count * midambles.size,
    )

    data = np.ix_(rows, DATA_COLUMNS)
    cells, gain = received[data], response[data]
    return PayloadReception(
        llrs=demap(cells, gain, noise, layout.bits_per_symbol),
        known=known,
        noise_variance=noise,
        assumed_speed_kmh=tracked.assumed_speed_kmh,
        residual_cfo=tracked.frequency / (2.0 * np.pi * SYMBOL_SAMPLES),
        symbols=(cells / gain).reshape(-1) if with_symbols else None,
    )


def _hit_symbols(error: NDArray[np.float64]) -> tuple[NDArray[np.bool_], NDArray[np.float64]]:
    """Which data symbols are far worse than those around them, and what is usual there.

    The median of a window stays put when a few of its symbols are hit, and
    follows noise that is higher for longer: that is the window average's job.
    """

    half = _NOISE_HALF_WINDOW
    if error.size <= 2 * half:
        usual = np.full(error.size, np.median(error))
    else:
        windows = np.lib.stride_tricks.sliding_window_view(error, 2 * half + 1)
        middle = np.partition(windows, half, axis=1)[:, half]
        usual = np.concatenate((np.repeat(middle[:1], half), middle, np.repeat(middle[-1:], half)))
    return error > _HIT_RATIO * usual, usual


def _windowed_noise(
    error: NDArray[np.float64], freedom: float, opening_noise: float
) -> NDArray[np.float64]:
    """Noise variance at each data symbol from the pilots' error energy per data symbol.

    ``freedom`` is how many pilots' worth of noise a symbol's error holds.
    """

    half = _NOISE_HALF_WINDOW
    window = np.ones(2 * half + 1)
    inside = slice(half, half + error.size)
    energy = np.convolve(error, window)[inside]
    carriers = freedom * np.convolve(np.ones(error.size), window)[inside]
    borrowed = np.maximum(_MIN_NOISE_CARRIERS - carriers, 0.0)
    noise = (energy + borrowed * opening_noise) / (carriers + borrowed)
    # Noise that stays the same makes the windows differ by this much, and only this much.
    mean = np.mean(noise)
    chance = mean**2 * np.mean(1.0 / (carriers + borrowed))
    spread = np.mean((noise - mean) ** 2)
    kept = 1.0 - chance / spread if spread > chance else 0.0
    return mean + kept * (noise - mean)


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
