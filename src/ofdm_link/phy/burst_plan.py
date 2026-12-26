"""How long a v6 burst is and what goes where, computed from its header fields alone.

Transmitter, receiver and air-time estimates all ask :func:`burst_plan`, so they
cannot disagree.  Integers only; no samples.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from .block_codec import BlockCodePlan, select_base_graph
from .header_v6 import V6Header, V6Sig2
from .mcs_table import McsTableEntry, McsTableError, mcs_entry
from .opening import opening_for
from .payload_layout import DATA_CARRIER_COUNT, PayloadLayout

#: Longest v6 burst (no guards): the drift of two +-25 ppm sample clocks over it
#: is 4 samples, which has to fit in the cyclic prefix next to the echoes.
MAX_BURST_SAMPLES = 80_000


@dataclass(frozen=True, slots=True)
class BurstPlan:
    """One v6 burst: its opening, its payload's symbols and its blocks' coded bits.

    ``codes.output_bits`` add up to ``layout.coded_bits``; ``sample_count`` has no guards.
    """

    opening: str
    has_sig2: bool
    layout: PayloadLayout
    codes: BlockCodePlan
    opening_samples: int
    sample_count: int


def data_symbol_count(entry: McsTableEntry, codes: BlockCodePlan, block_count: int) -> int:
    """``ceil(blocks B' / (R Qm 96))``: B' is a block's bits with every CRC in it."""

    per_symbol = entry.rate.numerator * entry.bits_per_symbol * DATA_CARRIER_COUNT
    bits = block_count * codes.total_info_bits * entry.rate.denominator
    return -(-bits // per_symbol)


def block_output_bits(data_symbols: int, block_count: int, bits_per_symbol: int) -> tuple[int, ...]:
    """Coded bits of each block: the payload shared out in whole constellation symbols.

    As the E_r of TS 38.212 5.4.2.1: blocks that get one more come last.
    """

    share, extra = divmod(data_symbols * DATA_CARRIER_COUNT, block_count)
    return tuple(
        (share + (block >= block_count - extra)) * bits_per_symbol for block in range(block_count)
    )


def block_codes(
    entry: McsTableEntry, block_bytes: int, block_count: int, base_graph: int | None = None
) -> tuple[BlockCodePlan, int]:
    """The blocks' code and the data symbols they fill.

    ``base_graph`` is given for a retransmission, which keeps the first one's.
    """

    if entry.family != "v6":
        raise McsTableError(f"MCS {entry.index} is not a v6 entry")
    if base_graph is None:
        base_graph = select_base_graph(block_bytes, float(entry.rate))
    qm = entry.bits_per_symbol
    # The number of symbols follows from B', which does not depend on output_bits.
    sizing = BlockCodePlan(block_bytes, base_graph, qm, (qm,))
    symbols = data_symbol_count(entry, sizing, block_count)
    return (
        BlockCodePlan(block_bytes, base_graph, qm, block_output_bits(symbols, block_count, qm)),
        symbols,
    )


@lru_cache(maxsize=4096)
def burst_plan(
    mcs_index: int,
    block_bytes: int,
    block_count: int,
    midamble_interval: int,
    base_graph: int | None = None,
) -> BurstPlan:
    """The plan of a burst.  ``base_graph`` given means a retransmission: it has a SIG2.

    Raises :class:`~.opening.UnsupportedOpeningError` for MCS 20-23.
    """

    entry = mcs_entry(mcs_index)
    codes, symbols = block_codes(entry, block_bytes, block_count, base_graph)
    has_sig2 = base_graph is not None
    opening = opening_for(entry.opening)
    layout = PayloadLayout(
        symbols, midamble_interval, opening.header_symbols(has_sig2), entry.bits_per_symbol
    )
    before = opening.sample_count(has_sig2)
    return BurstPlan(
        entry.opening, has_sig2, layout, codes, before, before + layout.sample_count
    )


def plan_for_header(header: V6Header, sig2: V6Sig2 | None = None) -> BurstPlan:
    """The plan of the burst that ``header`` (and ``sig2``, if it has one) describe."""

    if header.has_sig2 != (sig2 is not None):
        raise McsTableError("a SIG2 is needed exactly when the SIG announces one")
    return burst_plan(
        header.mcs_index,
        header.block_bytes,
        header.block_count,
        header.midamble_interval,
        None if sig2 is None else sig2.base_graph,
    )
