"""Payload section of the new air format: which symbol is what, and every known value in it.

A payload is ``data_symbols`` OFDM symbols of 128 points with a 16-sample
cyclic prefix.  After every ``midamble_interval`` data symbols comes one
midamble, a symbol whose 104 carriers are all known, unless no data follow it.
Subcarriers are 78.125 kHz apart at 10 MS/s, half the header's spacing, and
span the same band.

:class:`PayloadLayout` is the only place that knows where the midambles are;
transmitter, receiver and air-time estimates all ask it.  Nothing here depends
on the code the bits come from.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray

from .ofdm import _PILOT_POLARITY_V1

FFT_SIZE = 128
CP_LENGTH = 16
SYMBOL_SAMPLES = CP_LENGTH + FFT_SIZE
#: Signed carrier numbers, low to high: the order of every per-carrier array.
ACTIVE_CARRIERS = np.array([k for k in range(-52, 53) if k])
PILOT_CARRIERS = np.array([-49, -35, -21, -7, 7, 21, 35, 49])
#: Columns of the pilots and of the data carriers in a per-carrier array.
PILOT_COLUMNS = np.searchsorted(ACTIVE_CARRIERS, PILOT_CARRIERS)
DATA_COLUMNS = np.setdiff1d(np.arange(ACTIVE_CARRIERS.size), PILOT_COLUMNS)
DATA_CARRIER_COUNT = DATA_COLUMNS.size
PILOT_BASE = np.array([1, 1, 1, -1, -1, 1, 1, 1], dtype=np.float32)
PILOT_POLARITY = np.array(_PILOT_POLARITY_V1, dtype=np.float32)
#: c_init of the midamble's Gold sequence, part of the air format: of 1 .. 2**18 the
#: one with the lowest peak-to-average ratio, 5.1 dB (experiments/v6_payload/pick_midamble.py).
MIDAMBLE_GOLD_INIT = 120359

for _table in (ACTIVE_CARRIERS, PILOT_CARRIERS, PILOT_COLUMNS, DATA_COLUMNS, PILOT_BASE, PILOT_POLARITY):
    _table.setflags(write=False)


class PayloadError(ValueError):
    """Raised when a layout, bits, samples or a channel do not fit together."""


@dataclass(frozen=True, slots=True)
class PayloadLayout:
    """What the modulator and demodulator have to know about one payload.  Plain data.

    ``midamble_interval`` is M, the data symbols between midambles (0: none).
    ``first_pilot_index`` is the pilot polarity index of the payload's first
    symbol: the number of header symbols before it.  Midambles take an index too.
    ``bits_per_symbol`` is 2, 4 or 6 bits per constellation symbol.
    """

    data_symbols: int
    midamble_interval: int
    first_pilot_index: int
    bits_per_symbol: int

    def __post_init__(self) -> None:
        if self.data_symbols < 1 or self.midamble_interval < 0 or self.first_pilot_index < 0:
            raise PayloadError("data_symbols must be positive, the interval and index not negative")
        if self.bits_per_symbol not in (2, 4, 6):
            raise PayloadError("bits_per_symbol must be 2, 4 or 6")

    @property
    def midamble_count(self) -> int:
        interval = self.midamble_interval
        return (self.data_symbols - 1) // interval if interval else 0

    @property
    def midamble_positions(self) -> NDArray[np.int64]:
        """Index of each midamble among all the payload's symbols."""

        return np.arange(1, self.midamble_count + 1) * (self.midamble_interval + 1) - 1

    @property
    def symbol_count(self) -> int:
        """Data symbols and midambles."""

        return self.data_symbols + self.midamble_count

    @property
    def sample_count(self) -> int:
        return self.symbol_count * SYMBOL_SAMPLES

    @property
    def coded_bits(self) -> int:
        """Bits the payload carries; the encoder has to fill them all."""

        return self.data_symbols * DATA_CARRIER_COUNT * self.bits_per_symbol


@dataclass(frozen=True, slots=True)
class KnownCells:
    """Signal and error energy over the cells (one carrier of one symbol) whose symbol X is known.

    ``signal`` is the sum of ``|H X|^2`` and ``error`` that of ``|Y - H X|^2``, raised to what it
    would be if the cells had no part in estimating H.  Parts of a burst are joined by adding all
    three fields; decibels come last.
    """

    signal: float
    error: float
    count: int

    @property
    def sinr_db(self) -> float:
        """Defined like the reported preamble SNR, over the whole sample rate; at most 59 dB."""

        ratio = self.signal / max(self.error, 1e-6 * self.signal)
        return 10.0 * math.log10(ratio * ACTIVE_CARRIERS.size / FFT_SIZE)


def data_positions(layout: PayloadLayout) -> NDArray[np.int64]:
    """Index of each data symbol among all the payload's symbols."""

    is_data = np.ones(layout.symbol_count, dtype=bool)
    is_data[layout.midamble_positions] = False
    return np.flatnonzero(is_data)


def pilot_values(layout: PayloadLayout) -> NDArray[np.float32]:
    """Pilots of every symbol, one row each; the rows of midambles are not transmitted."""

    index = (layout.first_pilot_index + np.arange(layout.symbol_count)) % PILOT_POLARITY.size
    return PILOT_POLARITY[index, None] * PILOT_BASE


def gold_sequence(initial: int, length: int) -> NDArray[np.uint8]:
    """The pseudo-random sequence c(n) of TS 38.211 5.2.1 for ``c_init = initial``."""

    first, second = 1, initial
    bits = np.empty(length, dtype=np.uint8)
    for n in range(-1600, length):
        if n >= 0:
            bits[n] = (first ^ second) & 1
        first = first >> 1 | ((first >> 3 ^ first) & 1) << 30
        second = second >> 1 | ((second >> 3 ^ second >> 2 ^ second >> 1 ^ second) & 1) << 30
    return bits


def gold_qpsk(bits: NDArray) -> NDArray[np.complex64]:
    """QPSK of TS 38.211 5.1.3 on the last axis, unit power."""

    signs = 1.0 - 2.0 * bits
    return ((signs[..., 0::2] + 1j * signs[..., 1::2]) / np.sqrt(2.0)).astype(np.complex64)


@lru_cache(maxsize=1)
def midamble() -> NDArray[np.complex64]:
    """The midamble's value on each active carrier; the same in every burst."""

    values = gold_qpsk(gold_sequence(MIDAMBLE_GOLD_INIT, 2 * ACTIVE_CARRIERS.size))
    values.setflags(write=False)
    return values
