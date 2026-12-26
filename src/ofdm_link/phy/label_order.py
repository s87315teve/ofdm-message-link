"""Order of the bits inside one constellation symbol: NR against this project's mapper.

NR numbers a symbol's bits I0 Q0 I1 Q1 (I2 Q2) and its bit interleaver puts the
systematic bits on the first, most reliable ones.  ``codec.map_symbols`` takes
I0 I1 (I2) Q0 Q1 (Q2).  Converting belongs to the modulation side: scramble in
NR order, convert, map; on receive demap, convert back, descramble.

After the conversion a 16QAM or 64QAM label is NR's with every bit inverted
(QPSK is identical): the same reliability for every bit, another point of the
constellation.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray


def nr_to_mapper(values: NDArray, bits_per_symbol: int) -> NDArray:
    """Bits (or LLRs) in NR order -> the order ``map_symbols`` takes."""

    symbols = values.reshape(-1, bits_per_symbol // 2, 2)
    return symbols.transpose(0, 2, 1).reshape(-1)


def mapper_to_nr(values: NDArray, bits_per_symbol: int) -> NDArray:
    """LLRs (or bits) as ``soft_demap_symbols`` returns them -> NR order."""

    symbols = values.reshape(-1, 2, bits_per_symbol // 2)
    return symbols.transpose(0, 2, 1).reshape(-1)
