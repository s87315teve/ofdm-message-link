"""Plain NumPy pieces of TS 38.212 5.4.2, written from the text, shared by vectors.py and awgn.py."""

from __future__ import annotations

import math

import numpy as np

# The rates the new format uses: rows of TS 38.214 table 5.1.3.1-1, (bits per symbol, 1024 x code rate).
RATES = (
    *((2, rate) for rate in (120, 157, 193, 251, 308, 526, 679)),
    *((4, rate) for rate in (490, 658)),
    *((6, rate) for rate in (517, 666, 772, 873)),
)

_START = {1: (0, 17, 33, 56), 2: (0, 13, 25, 43)}


def transmitted_positions(plan, output_bits: int, rv: int) -> np.ndarray:
    """Circular-buffer position of each transmitted bit, in transmission order."""

    z, n = plan.lifting_size, plan.soft_value_count
    filler = range(plan.info_bits - 2 * z, (22 if plan.base_graph == 1 else 10) * z - 2 * z)
    # Bit selection (5.4.2.1): from k0 around the buffer, skipping <NULL>.
    order = (_START[plan.base_graph][rv] * z + np.arange(n)) % n
    order = order[(order < filler.start) | (order >= filler.stop)]
    selected = np.tile(order, math.ceil(output_bits / order.size))[:output_bits]
    # Bit interleaving (5.4.2.2).
    return selected.reshape(plan.bits_per_symbol, -1).T.reshape(-1)
