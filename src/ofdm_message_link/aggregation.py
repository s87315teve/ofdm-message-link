"""Pure planning of how many queued datagrams share one burst.

:func:`plan_aggregate` plans a v5 burst (one PSDU), :func:`plan_blocks` a v6 one
(equal blocks, each holding whole MPDUs).

The planner lives apart from ``link.py`` and from the PHY so it can be tested
with plain numbers: the burst length in samples is supplied as a callable
instead of being imported, which keeps this module independent of the PHY's
sample-count formula.

The airtime cap exists because very long bursts drift against the receiver's
timing tracker, lose mean power to per-burst peak normalization, and make
decode latency lumpy.  Bytes alone do not bound those, airtime does.  The
drift also has a hard bound in samples, whatever the sample rate:
:data:`~ofdm_link.phy.burst_v5.V5_MAX_TRACKED_BURST_SAMPLES`, the longest
burst the receiver's timing correction covers at 50 ppm (4 samples).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache

from ofdm_link.phy.ampdu import ampdu_body_length, split_into_blocks, subframe_length
from ofdm_link.phy.burst_plan import MAX_BURST_SAMPLES
from ofdm_link.phy.burst_v5 import V5_MAX_TRACKED_BURST_SAMPLES
from ofdm_link.phy.header_v6 import MAX_BLOCK_BYTES, MAX_BLOCK_COUNT

PSDU_FCS_BYTES = 4


@dataclass(frozen=True, slots=True)
class AggregationLimits:
    """Caps on one aggregate; ``enabled=False`` sends one MPDU per burst.

    ``min_burst_interval_s`` spaces bursts while the pending data fits in one
    burst: that burst is held until that long after the previous one started
    to be handed to the radio (start to start, so a long burst is never
    followed by idle air), collecting more datagrams meanwhile.  With more
    than one burst of data queued the next burst goes at once, so this is not
    a hard rate cap.  0 disables it.  The dataclass default is 0 so a bare
    ``AggregationLimits()`` keeps the plain opportunistic behaviour; the
    configuration's default (4 ms) is applied by ``options.aggregation_limits``.
    """

    enabled: bool = True
    max_wait_s: float = 0.0
    max_subframes: int = 32
    max_psdu_bytes: int = 16384
    max_burst_airtime_s: float = 0.004
    min_burst_interval_s: float = 0.0

    def __post_init__(self) -> None:
        if self.max_wait_s < 0:
            raise ValueError("max_wait_s must be non-negative")
        if self.min_burst_interval_s < 0:
            raise ValueError("min_burst_interval_s must be non-negative")
        if self.max_subframes < 1:
            raise ValueError("max_subframes must be at least 1")
        if self.max_psdu_bytes < 1:
            raise ValueError("max_psdu_bytes must be at least 1")
        if self.max_burst_airtime_s <= 0:
            raise ValueError("max_burst_airtime_s must be positive")


def plan_aggregate(
    lengths: Sequence[int],
    burst_samples: Callable[[int], int],
    sample_rate: float,
    limits: AggregationLimits,
) -> int:
    """Number of leading MPDUs (FIFO prefix) to send in the next burst.

    ``lengths`` are the queued MPDU lengths in bytes.  ``burst_samples(n)``
    returns the burst length in samples for a PSDU body of ``n`` bytes (FCS
    excluded).  The result is the longest prefix with at most
    ``max_subframes`` MPDUs, a PSDU (body plus 4-byte FCS) of at most
    ``max_psdu_bytes`` and a burst of at most ``max_burst_airtime_s`` and
    :data:`~ofdm_link.phy.burst_v5.V5_MAX_TRACKED_BURST_SAMPLES` samples.  It
    is at least 1 for a non-empty queue: a datagram that alone exceeds a cap
    is still sent, alone, because refusing it would stall the queue forever.
    Returns 0 only for an empty queue.
    """
    if not lengths:
        return 0
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    if not limits.enabled:
        return 1
    take = 1
    for count in range(2, min(len(lengths), limits.max_subframes) + 1):
        body = ampdu_body_length(lengths[:count])
        if body + PSDU_FCS_BYTES > limits.max_psdu_bytes:
            break
        samples = burst_samples(body)
        if samples / sample_rate > limits.max_burst_airtime_s:
            break
        if samples > V5_MAX_TRACKED_BURST_SAMPLES:
            break
        take = count
    return take


@dataclass(frozen=True, slots=True)
class BlockLayout:
    """How the MPDUs of one v6 burst are divided: ``counts[i]`` of them, in order, in block i."""

    block_bytes: int
    counts: tuple[int, ...]

    @property
    def mpdu_count(self) -> int:
        return sum(self.counts)


@lru_cache(maxsize=4096)
def block_layouts(
    lengths: tuple[int, ...], breaks: tuple[int, ...] = ()
) -> tuple[BlockLayout, ...]:
    """The ways worth considering to put exactly these MPDUs in equal blocks.

    A block is at least the longest subframe.  Longer blocks that hold the first
    2, 3, ... subframes are considered too: with only the longest one, the short
    CONTROL frame in front of every burst would take a whole block of its own.
    ``breaks``: see :func:`plan_blocks`.
    """

    longest = max(subframe_length(length) for length in lengths)
    if longest > MAX_BLOCK_BYTES:
        raise ValueError(
            f"a packet of {longest} bytes with its delimiter does not fit one block "
            f"({MAX_BLOCK_BYTES} bytes at most)"
        )
    sizes = {longest}
    for count in range(2, len(lengths) + 1):
        size = ampdu_body_length(lengths[:count])
        if size > MAX_BLOCK_BYTES:
            break
        sizes.add(max(size, longest))
    layouts = []
    for size in sorted(sizes):
        counts = split_into_blocks(lengths, size, breaks)
        if len(counts) <= MAX_BLOCK_COUNT:
            layouts.append(BlockLayout(size, counts))
    return tuple(layouts)


def plan_blocks(
    lengths: Sequence[int],
    burst_samples: Callable[[int, int], int],
    sample_rate: float,
    limits: AggregationLimits,
    *,
    minimum: int = 1,
    breaks: Sequence[int] = (),
) -> BlockLayout:
    """The next v6 burst: how many leading MPDUs, in which blocks.

    ``burst_samples(block_bytes, block_count)`` is the burst's length in samples.
    The caps are those of :func:`plan_aggregate`, ``max_psdu_bytes`` counting all
    blocks; of the layouts of the same MPDUs the shortest burst wins.  At least
    ``minimum`` MPDUs (the CONTROL frames and one datagram) go whatever the caps
    say.  The number is found by bisection: more MPDUs mean a longer burst.
    MPDUs whose index is in ``breaks`` open a new block.
    """

    def best(count: int) -> tuple[int, BlockLayout] | None:
        options = [
            (burst_samples(layout.block_bytes, len(layout.counts)), layout)
            for layout in block_layouts(tuple(lengths[:count]), tuple(breaks))
        ]
        return min(options, key=lambda option: option[0], default=None)

    def fits(option: tuple[int, BlockLayout] | None) -> bool:
        if option is None:
            return False
        samples, layout = option
        return (
            layout.block_bytes * len(layout.counts) <= limits.max_psdu_bytes
            and samples / sample_rate <= limits.max_burst_airtime_s
            and samples <= MAX_BURST_SAMPLES
        )

    minimum = min(minimum, len(lengths))
    chosen = best(minimum)
    if chosen is None:
        raise ValueError(f"{minimum} MPDUs do not fit {MAX_BLOCK_COUNT} blocks")
    if not limits.enabled:
        return chosen[1]
    # Everything queued usually fits, or a little less than all of it.
    low, high = minimum, max(minimum, min(len(lengths), limits.max_subframes))
    middle = high
    while low < high:
        option = best(middle)
        if fits(option):
            low, chosen = middle, option
        else:
            high = middle - 1
        middle = (low + high + 1) // 2
    return chosen[1]
