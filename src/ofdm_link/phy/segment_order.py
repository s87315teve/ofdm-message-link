"""Order on the air of a block that is coded as two segments: their symbols take turns.

NR sends one segment after the other, so noise or a fade over one of them loses the block.
Here the first segment's constellation symbols are at places 0, 2, 4 ... of the block and the
second's at 1, 3, 5 ...; of an odd number of symbols the second segment has one more (the E_r
of TS 38.212 5.4.2.1) and it comes last.  Each block by itself; a block of one segment is not
touched.

Between the codec, which works in NR order, and the scrambler.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from .block_codec import BlockCodePlan


def to_air_order(values: NDArray, plan: BlockCodePlan) -> NDArray:
    """A burst's coded bits as the codec returns them -> the order they are sent in."""

    if plan.segments == 1:
        return values
    return _moved(values, plan, to_air=True)


def to_codec_order(values: NDArray, plan: BlockCodePlan) -> NDArray:
    """A burst's LLRs in the order they were sent -> the order the codec takes."""

    if plan.segments == 1:
        return values
    return _moved(values, plan, to_air=False)


def _moved(values: NDArray, plan: BlockCodePlan, *, to_air: bool) -> NDArray:
    symbols = values.reshape(-1, plan.bits_per_symbol)
    counts = [bits // plan.bits_per_symbol for bits in plan.output_bits]
    if len(symbols) != sum(counts):
        raise ValueError(f"the plan has {sum(counts)} symbols, not {len(symbols)}")
    moved = np.empty_like(symbols)
    first = 0
    for count in counts:
        source, target = symbols[first : first + count], moved[first : first + count]
        half = count // 2
        if to_air:
            target[: 2 * half : 2] = source[:half]
            target[1 : 2 * half : 2] = source[half : 2 * half]
        else:
            target[:half] = source[: 2 * half : 2]
            target[half : 2 * half] = source[1 : 2 * half : 2]
        target[2 * half :] = source[2 * half :]
        first += count
    return moved.reshape(-1)
