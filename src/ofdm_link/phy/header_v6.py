"""Wire-v6 header fields: the one place that knows where each bit of SIG and SIG2 is.

Both are 48-bit bodies in the v5 SIG's coding (:func:`.header_v5.encode_sig_body`:
CRC-16, K=7 rate 1/2, 144 BPSK symbols), told apart from v5 by the version nibble.

SIG, MSB first:

===== ==================== ===== ==========================================
Bits  Field                Width Values
===== ==================== ===== ==========================================
47:44 format version       4     1
43:38 ``mcs_index``        6     20-46
37:33 ``block_count`` - 1  5     1-32 blocks
32:22 ``block_bytes``      11    15-1053
21:15 ``scrambler_seed``   7     1-127
14:13 payload format       2     0 = subframes (A-MPDU)
12:11 ``midamble_interval`` 2    0: none, 1: 32, 2: 64, 3: 128 data symbols
10    ``has_sig2``         1     1 = a SIG2 follows (a retransmission)
9:0   ``burst_id``         10    + 1 for every v6 burst, retransmissions too
===== ==================== ===== ==========================================

SIG2, only in a retransmission:

===== ======================== ===== ======================================
Bits  Field                    Width Values
===== ======================== ===== ======================================
47:38 ``original_burst_id``    10    of the burst the blocks were first in
37:6  ``blocks``               32    bit 37 - i set: block i is here
5:4   ``rv``                   2     redundancy version
3:2   ``retransmission``       2     1-3
1     ``base_graph`` - 1       1     as in the first transmission
0     reserved                 1     0
===== ======================== ===== ======================================

These bits are sent XORed with ``SIG2_SPREAD``.
"""

from __future__ import annotations

from dataclasses import dataclass

from .header_v5 import V5HeaderDecodeError, V5HeaderError, sig_format_version

V6_FORMAT_VERSION = 1
MIDAMBLE_INTERVALS = (0, 32, 64, 128)
MAX_BLOCK_COUNT = 32
MIN_BLOCK_BYTES = 15  # a delimiter and the shortest frame
MAX_BLOCK_BYTES = 1053
BURST_ID_MODULUS = 1 << 10
# The fields of a SIG2 are nearly all zeros, and coded zeros are zeros: equal BPSK symbols on
# most carriers, whose peak is above the payload's.  Every burst is scaled by its peak, so all of
# a retransmission went out 0.7 to 1.5 dB weaker than the first one, and most were lost where one
# in five of the first ones was.  The CRC-16 is computed after the XOR, over the bits sent, and
# checked before it is undone.  This constant had about the lowest worst peak of 100 000 random
# ones, over every original burst id, either attempt and base graph, with either opening.
SIG2_SPREAD = 0x5F8F1CB8ABD1


@dataclass(frozen=True, slots=True)
class V6Header:
    """What the SIG of one v6 burst says."""

    mcs_index: int
    block_count: int
    block_bytes: int
    scrambler_seed: int
    burst_id: int
    midamble_interval: int = 64
    has_sig2: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.mcs_index < 64:
            raise V5HeaderError("mcs_index must be in [0, 63]")
        if not 1 <= self.block_count <= MAX_BLOCK_COUNT:
            raise V5HeaderError(f"block_count must be in [1, {MAX_BLOCK_COUNT}]")
        if not MIN_BLOCK_BYTES <= self.block_bytes <= MAX_BLOCK_BYTES:
            raise V5HeaderError(
                f"block_bytes must be in [{MIN_BLOCK_BYTES}, {MAX_BLOCK_BYTES}]"
            )
        if not 1 <= self.scrambler_seed <= 127:
            raise V5HeaderError("scrambler_seed must be in [1, 127]")
        if not 0 <= self.burst_id < BURST_ID_MODULUS:
            raise V5HeaderError(f"burst_id must be in [0, {BURST_ID_MODULUS - 1}]")
        if self.midamble_interval not in MIDAMBLE_INTERVALS:
            raise V5HeaderError(f"midamble_interval must be one of {MIDAMBLE_INTERVALS}")

    def to_body(self) -> int:
        return (
            V6_FORMAT_VERSION << 44
            | self.mcs_index << 38
            | (self.block_count - 1) << 33
            | self.block_bytes << 22
            | self.scrambler_seed << 15
            | MIDAMBLE_INTERVALS.index(self.midamble_interval) << 11
            | int(self.has_sig2) << 10
            | self.burst_id
        )

    @classmethod
    def from_body(cls, body: int) -> V6Header:
        """The header in a CRC-checked body; whether the MCS exists is not checked here."""

        version = sig_format_version(body)
        if version != V6_FORMAT_VERSION:
            raise V5HeaderDecodeError(f"unsupported SIG format_version {version}")
        payload_format = body >> 13 & 0x3
        if payload_format:
            raise V5HeaderDecodeError(f"unsupported SIG payload_format {payload_format}")
        try:
            return cls(
                mcs_index=body >> 38 & 0x3F,
                block_count=(body >> 33 & 0x1F) + 1,
                block_bytes=body >> 22 & 0x7FF,
                scrambler_seed=body >> 15 & 0x7F,
                burst_id=body & 0x3FF,
                midamble_interval=MIDAMBLE_INTERVALS[body >> 11 & 0x3],
                has_sig2=bool(body >> 10 & 1),
            )
        except V5HeaderError as error:
            raise V5HeaderDecodeError(f"SIG {error}") from None


@dataclass(frozen=True, slots=True)
class V6Sig2:
    """Which blocks of which earlier burst a retransmission carries, and how they are coded."""

    original_burst_id: int
    blocks: tuple[int, ...]
    rv: int
    retransmission: int
    base_graph: int

    def __post_init__(self) -> None:
        if not 0 <= self.original_burst_id < BURST_ID_MODULUS:
            raise V5HeaderError(f"original_burst_id must be in [0, {BURST_ID_MODULUS - 1}]")
        if (
            not self.blocks
            or list(self.blocks) != sorted(set(self.blocks))
            or not 0 <= self.blocks[0] <= self.blocks[-1] < MAX_BLOCK_COUNT
        ):
            raise V5HeaderError("blocks must be increasing block numbers in [0, 31]")
        if not 0 <= self.rv <= 3:
            raise V5HeaderError("rv must be in [0, 3]")
        if not 1 <= self.retransmission <= 3:
            raise V5HeaderError("retransmission must be in [1, 3]")
        if self.base_graph not in (1, 2):
            raise V5HeaderError("base_graph must be 1 or 2")

    def to_body(self) -> int:
        return (
            self.original_burst_id << 38
            | sum(1 << (37 - block) for block in self.blocks)
            | self.rv << 4
            | self.retransmission << 2
            | (self.base_graph - 1) << 1
        ) ^ SIG2_SPREAD

    @classmethod
    def from_body(cls, body: int, *, block_count: int) -> V6Sig2:
        """The SIG2 of a burst whose SIG says ``block_count`` blocks."""

        body ^= SIG2_SPREAD
        blocks = tuple(block for block in range(MAX_BLOCK_COUNT) if body >> (37 - block) & 1)
        if len(blocks) != block_count:
            raise V5HeaderDecodeError(f"SIG2 names {len(blocks)} blocks, the SIG {block_count}")
        if body & 1:
            raise V5HeaderDecodeError("the SIG2 reserved bit is not zero")
        try:
            return cls(body >> 38 & 0x3FF, blocks, body >> 4 & 0x3, body >> 2 & 0x3,
                       (body >> 1 & 1) + 1)
        except V5HeaderError as error:
            raise V5HeaderDecodeError(f"SIG2 {error}") from None
