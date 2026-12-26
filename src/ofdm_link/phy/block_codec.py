"""Code blocks of the new air format: 5G NR LDPC (TS 38.212), bytes to coded bits and back.

Every block is one NR transport block: CRC16 or CRC24A, base graph 1 or 2, LDPC,
rate matching from the full circular buffer (rv 0-3), bit interleaving.  A block
too long for base graph 2 is coded as two segments, each with a CRC24B; that stays
inside this module, callers only see blocks.  It knows nothing about subcarriers,
headers, MCS numbers or when to retransmit; the caller describes the blocks in
a :class:`BlockCodePlan`.

Bits and LLRs are in NR order (I0 Q0 I1 Q1 ...), so they compare one to one with
other TS 38.212 implementations.  The project's mapper takes a symbol's I bits first,
then its Q bits; :mod:`ofdm_link.phy.label_order` converts, next to the mapper.

Soft information has two forms:

* **LLRs**, one float32 per transmitted bit: ``log(P(0)/P(1))``, natural log,
  *not* normalised per burst.
* **Soft values**, one int8 per position of the circular buffer (of each segment,
  one after another), in steps of :data:`SOFT_VALUE_STEP` LLR (0 = nothing
  received).  Their layout depends only on the
  block size and the base graph, so transmissions with another rv, rate or
  modulation add up: :meth:`BlockCodec.combine`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import ArrayLike, NDArray

MAX_BLOCK_BYTES = 1053
# Two segments of base graph 2, 3840 bits each with their CRCs.
MAX_GRAPH_2_BLOCK_BYTES = 951
SOFT_VALUE_STEP = 0.2
SOFT_VALUE_LIMIT = 120

# TS 38.212 table 5.3.2-1.
LIFTING_SIZES = tuple(
    sorted(a << j for a in (2, 3, 5, 7, 9, 11, 13, 15) for j in range(8) if a << j <= 384)
)


class BlockCodecError(ValueError):
    """Raised when blocks, LLRs, or a plan do not fit together."""


def select_base_graph(block_bytes: int, code_rate: float) -> int:
    """Base graph for a first transmission at ``code_rate`` (TS 38.212 6.2.2, 7.2.2).

    The one difference from NR: at rates up to 1/4 a block of 952 bytes or more
    would need three segments, and gets one segment of base graph 1 instead.
    """

    bits = 8 * block_bytes
    if bits <= 292 or (bits <= 3824 and code_rate <= 0.67):
        return 2
    return 2 if code_rate <= 0.25 and block_bytes <= MAX_GRAPH_2_BLOCK_BYTES else 1


@lru_cache(maxsize=256)
def _lifting_size(info_bits: int, base_graph: int) -> int:
    if base_graph == 1:
        columns = 22
    else:
        columns = 10 if info_bits > 640 else 9 if info_bits > 560 else 8 if info_bits > 192 else 6
    return next(size for size in LIFTING_SIZES if columns * size >= info_bits)


@dataclass(frozen=True, slots=True)
class BlockCodePlan:
    """What the codec has to know about the blocks of one burst.  Plain data.

    ``output_bits[r]`` is the coded bits transmitted for the whole block ``r``.  A
    retransmission keeps ``block_bytes`` and ``base_graph``; the rest may change.
    """

    block_bytes: int
    base_graph: int
    bits_per_symbol: int
    output_bits: tuple[int, ...]

    def __post_init__(self) -> None:
        if not 1 <= self.block_bytes <= MAX_BLOCK_BYTES:
            raise BlockCodecError(f"block_bytes must be 1..{MAX_BLOCK_BYTES}")
        if self.base_graph not in (1, 2):
            raise BlockCodecError("base_graph must be 1 or 2")
        if self.base_graph == 2 and self.block_bytes > MAX_GRAPH_2_BLOCK_BYTES:
            raise BlockCodecError(f"base graph 2 cannot hold a block of {self.block_bytes} bytes")
        if self.bits_per_symbol < 1 or not self.output_bits or any(
            bits < 1 or bits % self.bits_per_symbol for bits in self.output_bits
        ):
            raise BlockCodecError("output_bits must be positive multiples of bits_per_symbol")

    @classmethod
    def for_rate(
        cls,
        block_bytes: int,
        code_rate: float,
        bits_per_symbol: int,
        output_bits: Sequence[int],
        base_graph: int | None = None,
    ) -> BlockCodePlan:
        """Plan with the base graph NR takes at the nominal ``code_rate``, unless it is given."""

        graph = select_base_graph(block_bytes, code_rate) if base_graph is None else base_graph
        return cls(block_bytes, graph, bits_per_symbol, tuple(output_bits))

    @property
    def crc_bits(self) -> int:
        """Length of the block's own CRC."""

        return 24 if 8 * self.block_bytes > 3824 else 16

    @property
    def segments(self) -> int:
        """C: 2 when the block and its CRC exceed one segment of base graph 2, else 1."""

        bits = 8 * self.block_bytes + self.crc_bits
        return 2 if self.base_graph == 2 and bits > 3840 else 1

    @property
    def info_bits(self) -> int:
        """K': the bits a segment carries, with every CRC."""

        bits = 8 * self.block_bytes + self.crc_bits
        return bits if self.segments == 1 else bits // 2 + 24

    @property
    def total_info_bits(self) -> int:
        """B': the bits of a block with every CRC; the number of symbols follows from it."""

        return self.segments * self.info_bits

    @property
    def lifting_size(self) -> int:
        return _lifting_size(self.info_bits, self.base_graph)

    @property
    def soft_value_count(self) -> int:
        """Soft values of a block: the circular buffers (N each) of all its segments."""

        return self.segments * (66 if self.base_graph == 1 else 50) * self.lifting_size


@dataclass(frozen=True, slots=True)
class BlockResult:
    """One decoded block.  ``ok``: every CRC in it holds; a failed CRC is a normal result.

    ``data`` is the decoder's last decision even when it failed.
    ``iterations`` is that of the slowest segment; a segment that failed used the maximum.
    ``llr`` is the soft values of a failed block, for combining; None when ok.
    """

    ok: bool
    data: bytes
    iterations: int
    llr: NDArray[np.int8] | None


class BlockCodec:
    """Encode and decode blocks.  Stateless: safe to share between threads.

    Each call computes in the calling thread with the GIL released.
    """

    def __init__(self, *, max_iterations: int = 20) -> None:
        if max_iterations < 1:
            raise BlockCodecError("max_iterations must be positive")
        self.max_iterations = max_iterations

    def encode(
        self, blocks: Sequence[bytes], plan: BlockCodePlan, rv: int = 0
    ) -> NDArray[np.uint8]:
        """The ``sum(plan.output_bits)`` coded bits (0/1) of ``blocks``, one after another."""

        if [len(block) for block in blocks] != [plan.block_bytes] * len(plan.output_bits):
            raise BlockCodecError(
                f"the plan is for {len(plan.output_bits)} blocks of {plan.block_bytes} bytes"
            )
        bits = _native().encode(
            b"".join(blocks), *_code(plan), plan.bits_per_symbol, _output_bits(plan), rv
        )
        return np.frombuffer(bits, dtype=np.uint8)

    def decode(self, llrs: ArrayLike, plan: BlockCodePlan, rv: int = 0) -> tuple[BlockResult, ...]:
        """Decode one transmission: ``sum(plan.output_bits)`` LLRs, positive = bit 0."""

        values = np.ascontiguousarray(llrs, dtype=np.float32)
        decoded = _native().decode(
            values, *_code(plan), plan.bits_per_symbol, _output_bits(plan), rv, self.max_iterations
        )
        return tuple(
            BlockResult(ok, data, used, None if soft is None else np.frombuffer(soft, np.int8))
            for ok, data, used, soft in decoded
        )

    def decode_soft(self, llr: NDArray[np.int8], plan: BlockCodePlan) -> BlockResult:
        """Decode the (combined) soft values of one block.

        Of ``plan`` only the block size and the base graph count, so the plan of
        any transmission of the block will do.
        """

        values = np.ascontiguousarray(llr, dtype=np.int8)
        ok, data, used = _native().decode_soft(values, *_code(plan), self.max_iterations)
        return BlockResult(ok, data, used, None if ok else values)

    @staticmethod
    def combine(first: NDArray[np.int8], second: NDArray[np.int8]) -> NDArray[np.int8]:
        """Add the soft values of two transmissions of the same block, saturating."""

        total = np.add(first, second, dtype=np.int16)
        return np.clip(total, -SOFT_VALUE_LIMIT, SOFT_VALUE_LIMIT).astype(np.int8)


def _code(plan: BlockCodePlan) -> tuple[int, int, int, int]:
    return plan.block_bytes, plan.base_graph, plan.segments, plan.lifting_size


def _output_bits(plan: BlockCodePlan) -> NDArray[np.int32]:
    return np.array(plan.output_bits, dtype=np.int32)


def _native():
    """The extension, imported on first use: only the new air format needs it."""

    try:
        from . import _ldpc_native
    except ImportError as error:
        raise ImportError(
            f"the native LDPC module does not import ({error}); build it from the repository "
            "root with `python setup.py build_ext --inplace` (needs AVX2 or aarch64)"
        ) from error
    return _ldpc_native
