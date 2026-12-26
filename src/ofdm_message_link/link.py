"""Message-to-waveform and waveform-to-message halves of the one-way demo.

Both halves use the PHY in :mod:`ofdm_link.phy`: its frame codec, FEC profile,
OFDM numerology, preamble, pilots, channel estimation and equalization.  There
is deliberately no MAC layer on top -- a one-way link has no return path, so
TDD slots, acknowledgements and ARQ would have nothing to run on.

The transmitter sends wire-v5 bursts, and wire-v6 ones where ``phy.v6.enabled_tx``
allows; the MCS chosen for a burst decides which.  A v5 burst carries one PSDU: an
A-MPDU of one or more serialized frames, one datagram per frame, so several
small datagrams can share one preamble and SIG.  A v6 burst carries equal blocks,
each an A-MPDU with its own CRC.  The receiver decodes v5 and
legacy v1-v4 bursts side by side, because older transmitters stay in use.

Two-way use (``node_app``) adds a link layer on top without changing what a
one-way peer sees: a node puts one CONTROL frame first in each burst (see
:mod:`.control`), numbered from a separate control sequence so DATA sequences
stay contiguous.  The hooks for that are optional and default to off, so
``tx_app`` and ``rx_app`` produce and accept exactly what they always did.

Loss is therefore real and visible.  :class:`MessageReceiver` reports it from
gaps in the PHY frame sequence number, which cannot distinguish a burst whose
preamble was never detected from one that failed its CRC; both are counted as
missing.  Only a node with ``link.retx`` recovers any: it sends blocks of its
reliable traffic again (:mod:`.retx`, :mod:`.retx_node`), and still counts loss on
first transmissions alone.  Inside a v5 burst every frame keeps its own CRC-32 and
sequence number, so a damaged subframe costs only itself and shows up as a one-frame gap.
"""

from __future__ import annotations

import enum
import itertools
import math
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from pathlib import Path
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from ofdm_link.config import LinkConfig, load_config
from ofdm_link.phy import (
    CURRENT_PROTOCOL_VERSION,
    MCS,
    Frame,
    FrameKind,
    normalized_evm,
)
from ofdm_link.phy.ampdu import (
    DELIMITER_BYTES,
    BlockContent,
    ampdu_body_length,
    pack_ampdu,
    pack_blocks,
    subframe_length,
    unpack_ampdu,
    unpack_block,
)
from ofdm_link.phy.burst import DecodedBurst
from ofdm_link.phy.burst_v5 import AnyDecodedBurst, encode_burst_v5
from ofdm_link.phy.burst_v6 import DecodedBlocksBurst, encode_burst_v6
from ofdm_link.phy.codec import (
    FrameDecodeError,
    deserialize_frame,
    map_symbols,
    serialize_frame,
)
from ofdm_link.phy.header_v6 import BURST_ID_MODULUS, MAX_BLOCK_BYTES, V6Sig2
from ofdm_link.phy.mcs_table import (
    V5_WIRE_VERSION,
    McsTableEntry,
    McsTableError,
    mcs_entry,
    mcs_index_for_wire,
    tx_entries,
    v5_entries,
    why_not_sendable,
)
from ofdm_link.phy.streaming import StreamingBurstDecoder
from ofdm_link.runtime.airtime import v5_burst_samples_with_guards, v6_burst_samples_with_guards
from ofdm_link.runtime.factory import build_burst_config, select_frame_decoder
from ofdm_link.runtime.overload import OverloadProtection
from ofdm_link.runtime.overload import from_environment as overload_from_environment
from ofdm_link.runtime.segment_decode_pool import DecodePoolError

from . import datagram
from .aggregation import AggregationLimits, BlockLayout, plan_aggregate, plan_blocks
from .burst_events import CLIPPING_LEVEL
from .control import is_status
from .datagram import Datagram, ReassembledMessage, Reassembler
from .la.api import BurstReport
from .retx import (
    BlockOutcome,
    FirstTransmission,
    Packet,
    ReceivedBurst,
    Retransmission,
    Status,
)

DEFAULT_FRAME_PAYLOAD_BYTES = 996
# Serialized frame overhead around a datagram: 7-byte header + CRC-32.
FRAME_OVERHEAD_BYTES = 11
# The streaming decoder rescans its whole buffer for each burst, so its cost
# grows with the chunk it is handed: 4 workers decoded 1139 burst/s from
# 8192-sample chunks but 751 from 65536.  Large transport chunks are split.
_DECODER_CHUNK_SAMPLES = 8192
_SEQUENCE_MODULUS = 1 << 16
# 104 of 128 (and 52 of 64) carriers are occupied.
_OCCUPIED_DB = 10.0 * math.log10(128 / 104)
# Non-zero 802.11 scrambler seeds; 0 would switch the scrambler off.
_SCRAMBLER_SEEDS = 127
DEFAULT_SEED_RANGE = (1, _SCRAMBLER_SEEDS)
_NO_SAMPLES = np.zeros(0, dtype=np.complex64)
# The duplex nodes split the seeds (design section 3.1): node 1 sends with
# 1-63, node 2 with 64-127, so the SIG alone names the sender.
NODE_SEED_RANGES = {1: (1, 63), 2: (64, _SCRAMBLER_SEEDS)}
# DATA burst reports kept between two drains.
BURST_REPORT_HISTORY = 256
DUPLEX_MAX_SEQUENCE_GAP = 1024
"""Largest DATA sequence jump a receiver with a control handler believes.

A jump beyond it is not counted as loss: it is a burst that does not belong
to the peer's sequence (the node's own leakage that escaped the drop, or a
restarted peer).  The tracker re-synchronises only when the next sequence
confirms the new position, so one stray burst leaves the count untouched.
The price: a real outage of more than 1024 consecutive DATA subframes (about
0.2 s at full aggregation) is counted as a resync, not as loss; the link
adaptation sees such an outage as missing feedback instead.
"""


def node_seed_range(node_id: int) -> tuple[int, int]:
    """The scrambler seeds duplex node ``node_id`` (1 or 2) transmits with.

    Give the same range to that node's ``MessageTransmitter(seed_range=...)``
    and, as ``own_seed_range``, to its ``MessageReceiver`` (or its control
    handler), so the receiver drops its own transmitter's leakage from the SIG.
    """

    try:
        return NODE_SEED_RANGES[int(node_id)]
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"no seed range for node {node_id!r}; nodes are 1 and 2") from None


def load_link_config(config_path: str | Path, overlays: Sequence[str | Path] = ()) -> LinkConfig:
    """Load and validate the base configuration with its overlays applied."""

    return load_config(config_path, overlays)


def default_v5_entry(modulation: MCS) -> McsTableEntry:
    """The most robust transmit-visible v5 entry of one modulation.

    The legacy ``--mcs qpsk|qam16`` option and the configuration's
    ``phy.mcs`` name only a constellation, while the transmitter needs a full
    v5 format.  The lowest rate of that constellation is the conservative
    reading: QPSK -> MCS 8 (QPSK 1/3), 16QAM -> MCS 12 (16QAM 1/2).
    """

    candidates = [
        entry for entry in v5_entries(include_hidden=True) if entry.modulation is modulation
    ]
    if not candidates:
        raise McsTableError(f"no v5 entry uses {modulation.name}")
    visible = [entry for entry in candidates if entry.tx_visible]
    return (visible or candidates)[0]


def require_tx_entry(entry: McsTableEntry, *, v6_tx: bool) -> McsTableEntry:
    """Reject formats this configuration cannot send, saying why."""

    if not isinstance(entry, McsTableEntry):
        raise TypeError("mcs_entry must be an McsTableEntry")
    reason = why_not_sendable(entry, v6_tx=v6_tx)
    if reason is not None:
        raise ValueError(reason)
    return entry


@dataclass(frozen=True, slots=True)
class PhyProfile:
    """Everything both halves need to agree on, resolved once from config."""

    config: LinkConfig
    mcs: MCS
    frame_payload_bytes: int
    guard_pre_samples: int
    guard_post_samples: int
    scrambler: bool = True

    @property
    def sample_rate(self) -> int:
        return int(self.config.phy.sample_rate)

    @property
    def center_frequency(self) -> float:
        return float(self.config.phy.center_frequency)

    @property
    def v6_tx(self) -> bool:
        """Whether bursts of the new air format (MCS 20-46) may be sent."""

        return bool(self.config.phy.v6.enabled_tx)

    @property
    def tx_entries(self) -> tuple[McsTableEntry, ...]:
        """The entries offered for transmit."""

        return tx_entries(v6_tx=self.v6_tx)

    @property
    def max_message_payload_bytes(self) -> int:
        """Application bytes that fit one frame after the datagram header."""

        return self.frame_payload_bytes - datagram.HEADER_SIZE

    def describe(self) -> dict[str, object]:
        selection = select_frame_decoder(self.config)
        return {
            "sample_rate_sps": self.sample_rate,
            "center_frequency_hz": self.center_frequency,
            "mcs": self.mcs.name,
            "wire_version": V5_WIRE_VERSION,
            "legacy_rx_wire_version": selection.wire_version,
            "fec_backend": selection.decoder_backend,
            "frame_payload_bytes": self.frame_payload_bytes,
            "max_message_payload_bytes": self.max_message_payload_bytes,
            "guard_samples": (self.guard_pre_samples, self.guard_post_samples),
        }


def build_phy_profile(
    config: LinkConfig,
    *,
    mcs: MCS | None = None,
    mcs_entry: McsTableEntry | None = None,
    frame_payload_bytes: int = DEFAULT_FRAME_PAYLOAD_BYTES,
    guard_pre_samples: int | None = None,
    guard_post_samples: int | None = None,
) -> PhyProfile:
    """Resolve the PHY working point, rejecting sizes the wire cannot carry.

    ``mcs_entry`` may be an entry this configuration cannot send, because the
    receiver takes it only as a display hint; the transmitter checks it itself.  The guards and the
    scrambler switch come from ``phy.v5`` unless the guards are given here
    (16 + 64 by default: the 160-sample STF absorbs the radio's leading
    transient, and 64 zeros after a burst flush the transmit filters).
    """

    v5 = config.phy.v5
    guard_pre_samples = v5.guard_pre_samples if guard_pre_samples is None else guard_pre_samples
    guard_post_samples = (
        v5.guard_post_samples if guard_post_samples is None else guard_post_samples
    )

    if not isinstance(config, LinkConfig):
        raise TypeError("config must be a LinkConfig")
    if type(frame_payload_bytes) is not int or frame_payload_bytes <= datagram.HEADER_SIZE:
        raise ValueError(
            f"frame_payload_bytes must exceed the {datagram.HEADER_SIZE}-byte datagram header"
        )
    for name, value in (
        ("guard_pre_samples", guard_pre_samples),
        ("guard_post_samples", guard_post_samples),
    ):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    if mcs_entry is not None and not isinstance(mcs_entry, McsTableEntry):
        raise TypeError("mcs_entry must be an McsTableEntry or None")
    if mcs is not None and mcs_entry is not None and mcs is not mcs_entry.modulation:
        raise ValueError("mcs and mcs_entry modulation disagree")
    resolved = (
        mcs_entry.modulation
        if mcs_entry is not None
        else (mcs if mcs is not None else MCS[str(config.phy.mcs).upper()])
    )
    profile = PhyProfile(
        config=config,
        mcs=resolved,
        frame_payload_bytes=frame_payload_bytes,
        guard_pre_samples=guard_pre_samples,
        guard_post_samples=guard_post_samples,
        scrambler=bool(v5.scrambler),
    )
    tx_entry = (
        mcs_entry
        if mcs_entry is not None and why_not_sendable(mcs_entry, v6_tx=profile.v6_tx) is None
        else default_v5_entry(resolved)
    )
    if profile.v6_tx:
        largest = frame_payload_bytes + FRAME_OVERHEAD_BYTES + DELIMITER_BYTES
        if largest > MAX_BLOCK_BYTES:
            raise ValueError(
                f"frame_payload_bytes {frame_payload_bytes} does not fit a v6 block: "
                f"at most {MAX_BLOCK_BYTES - FRAME_OVERHEAD_BYTES - DELIMITER_BYTES} "
                "with phy.v6.enabled_tx"
            )
    # Fail at construction rather than on the first typed message.
    MessageTransmitter(profile, mcs_entry=tx_entry).encode_message(
        b"x" * profile.max_message_payload_bytes
    )
    return profile


def mpdu_length(piece: Datagram) -> int:
    """Bytes one datagram occupies as a serialized frame, i.e. as one MPDU."""

    return FRAME_OVERHEAD_BYTES + datagram.HEADER_SIZE + len(piece.payload)


def control_mpdu_length(payload: bytes) -> int:
    """Bytes one CONTROL payload occupies as a serialized frame (one MPDU)."""

    return FRAME_OVERHEAD_BYTES + len(payload)


def aggregate_body_length(datagrams: Sequence[Datagram]) -> int:
    """A-MPDU body bytes (PSDU FCS excluded) for these datagrams as subframes."""

    return ampdu_body_length([mpdu_length(piece) for piece in datagrams])


@dataclass(frozen=True, slots=True)
class OutgoingBurst:
    """One waveform transmission carrying one or more datagrams.

    ``samples`` include the guards.  ``sequences[i]`` is the PHY frame
    sequence number of ``datagrams[i]``; they are consecutive because numbers
    are assigned when the burst is encoded, in transmission order.

    ``control_sequences`` number the CONTROL frames that precede the data
    (from their own counter); a control-only burst has no datagrams.
    """

    samples: NDArray[np.complex64]
    sequences: tuple[int, ...]
    datagrams: tuple[Datagram, ...]
    mcs_index: int
    modulation: MCS
    wire_version: int
    psdu_bytes: int
    control_sequences: tuple[int, ...] = ()
    scrambler_seed: int = 0
    # v6 bursts only: the SIG's burst number and the blocks (``psdu_bytes`` in all).
    burst_id: int | None = None
    block_count: int | None = None
    # With ``link.retx`` only.  Which of the datagrams are reliable: their
    # ``sequences`` count on their own.  What can be sent again of this burst, or what it
    # sends again (it then has no datagrams).  The STATUS among its CONTROL frames.
    reliable: tuple[int, ...] = ()
    carried: FirstTransmission | Retransmission | None = None
    status: Status | None = None

    @property
    def sequence(self) -> int | None:
        """First DATA sequence number (the control one for a control-only burst)."""

        return next(iter(self.sequences or self.control_sequences), None)

    @property
    def is_retransmission(self) -> bool:
        return isinstance(self.carried, Retransmission)

    @property
    def control_only(self) -> bool:
        return not self.datagrams and not self.is_retransmission

    @property
    def subframe_count(self) -> int:
        return len(self.datagrams)

    @property
    def payload_bytes(self) -> int:
        """Application bytes carried, datagram headers excluded."""

        return sum(len(piece.payload) for piece in self.datagrams)

    @property
    def sample_count(self) -> int:
        return int(self.samples.size)


_NO_LIMITS = AggregationLimits(enabled=False)


def _control_frame(entry: McsTableEntry, sequence: int, payload: bytes) -> bytes:
    return serialize_frame(
        Frame(
            protocol_version=CURRENT_PROTOCOL_VERSION,
            kind=FrameKind.CONTROL,
            mcs=entry.modulation,
            sequence=sequence,
            payload=payload,
        )
    )


def _class_breaks(controls: int, datagrams: int, reliable: Collection[int]) -> tuple[int, ...]:
    """The MPDUs that open a block because the one before is of the other class.

    CONTROL frames, which come first, share a block with either.
    """

    if not reliable:
        return ()
    return tuple(
        controls + index
        for index in range(1, datagrams)
        if (index in reliable) != (index - 1 in reliable)
    )


def _fits_last_block(lengths: Sequence[int], layout: BlockLayout, mpdu_bytes: int) -> bool:
    """Whether one more MPDU fits what the last block's fill takes."""

    used = ampdu_body_length(lengths[len(lengths) - layout.counts[-1] :])
    return used + -used % DELIMITER_BYTES + subframe_length(mpdu_bytes) <= layout.block_bytes


class MessageTransmitter:
    """Turn application bytes into transmittable OFDM bursts.

    Fragmenting and encoding are separate steps so that the transmit worker
    can decide, burst by burst, how many queued datagrams to aggregate; that
    depends on what else is queued and on the radio, which this class does
    not see.
    """

    def __init__(
        self,
        profile: PhyProfile,
        *,
        mcs_entry: McsTableEntry | None = None,
        scrambler: bool | None = None,
        seed_range: tuple[int, int] = DEFAULT_SEED_RANGE,
    ) -> None:
        """``seed_range`` (inclusive, within 1..127) is the scrambler seeds this
        transmitter cycles through; two nodes on one channel use disjoint
        ranges so a receiver can tell their bursts apart from the SIG alone.
        """

        if not isinstance(profile, PhyProfile):
            raise TypeError("profile must be a PhyProfile")
        low, high = seed_range
        if not (type(low) is int and type(high) is int and 1 <= low <= high <= _SCRAMBLER_SEEDS):
            raise ValueError("seed_range must be (low, high) with 1 <= low <= high <= 127")
        self._seed_low = low
        self._seed_count = high - low + 1
        entry = default_v5_entry(profile.mcs) if mcs_entry is None else mcs_entry
        self._profile = profile
        self._burst_config = build_burst_config(profile.config)
        self._mcs_entry = require_tx_entry(entry, v6_tx=profile.v6_tx)
        # ``phy.v5.scrambler: false`` (seed 0) is an experiment toggle only.
        self._scrambler = profile.scrambler if scrambler is None else bool(scrambler)
        self._codec_lock = threading.Lock()
        self._sequence = itertools.count()
        self._reliable_sequence = itertools.count()
        # The DATA sequence the next datagram gets (``next_sequence``); set
        # from the numbers each encode assigns, so it never steers them.
        self._next_sequence = 0
        self._control_sequence = itertools.count()
        self._seed_counter = itertools.count()
        self._burst_ids = itertools.count()  # v6 bursts
        self._message_ids = itertools.count(1)
        self._origin = datagram.local_origin()
        self._guard_pre = np.zeros(profile.guard_pre_samples, dtype=np.complex64)
        self._guard_post = np.zeros(profile.guard_post_samples, dtype=np.complex64)

    @property
    def profile(self) -> PhyProfile:
        return self._profile

    @property
    def origin(self) -> int:
        return self._origin

    @property
    def seed_range(self) -> tuple[int, int]:
        return (self._seed_low, self._seed_low + self._seed_count - 1)

    @property
    def active_mcs_entry(self) -> McsTableEntry:
        with self._codec_lock:
            return self._mcs_entry

    @property
    def next_sequence(self) -> int:
        """The 16-bit DATA sequence the next encoded datagram will get.

        For logs (``node_app --events``, the LA log): one attribute read, no
        lock, so it may be one encode stale on another thread.  The numbers
        themselves are assigned by :meth:`encode_datagrams` alone.
        """

        return self._next_sequence

    def select_mcs_entry(self, entry: McsTableEntry) -> None:
        """Apply one complete format atomically to the next encoded burst."""

        require_tx_entry(entry, v6_tx=self._profile.v6_tx)
        with self._codec_lock:
            self._mcs_entry = entry

    def fragment_message(self, message: bytes) -> tuple[Datagram, ...]:
        """Split one message into datagrams under a fresh message id."""

        if type(message) is not bytes:
            raise TypeError("message must be immutable bytes")
        return tuple(
            datagram.fragment(
                message,
                message_id=next(self._message_ids),
                max_payload_bytes=self._profile.max_message_payload_bytes,
                origin=self._origin,
            )
        )

    def burst_sample_count(self, entry: McsTableEntry, body_bytes: int) -> int:
        """On-air samples of a v5 burst with this A-MPDU body, guards included."""

        return v5_burst_samples_with_guards(
            entry,
            body_bytes,
            self._profile.guard_pre_samples,
            self._profile.guard_post_samples,
        )

    def _plan_blocks(
        self,
        entry: McsTableEntry,
        lengths: Sequence[int],
        limits: AggregationLimits,
        *,
        minimum: int,
        breaks: Sequence[int] = (),
    ) -> BlockLayout:
        return plan_blocks(
            lengths,
            lambda block_bytes, count: self._v6_samples(entry, block_bytes, count),
            self._profile.sample_rate,
            limits,
            minimum=minimum,
            breaks=breaks,
        )

    def _v6_samples(
        self, entry: McsTableEntry, block_bytes: int, count: int, base_graph: int | None = None
    ) -> int:
        v6 = self._burst_config.v6
        return v6_burst_samples_with_guards(
            entry,
            block_bytes,
            count,
            v6.midamble_symbols_long if entry.opening == "long" else v6.midamble_symbols,
            self._profile.guard_pre_samples,
            self._profile.guard_post_samples,
            base_graph,
        )

    def retransmission_airtime_s(
        self, entry: McsTableEntry, block_bytes: int, block_count: int, base_graph: int
    ) -> float:
        """Air time of a burst that sends blocks again, guards included."""

        return (
            self._v6_samples(entry, block_bytes, block_count, base_graph)
            / self._profile.sample_rate
        )

    def plan_burst(
        self,
        datagrams: Sequence[Datagram],
        limits: AggregationLimits,
        entry: McsTableEntry | None = None,
        *,
        extra_mpdu_lengths: Sequence[int] = (),
        reliable: Collection[int] = (),
    ) -> int:
        """How many leading ``datagrams`` the next burst should carry (FIFO).

        ``extra_mpdu_lengths`` are MPDUs that go first in the burst (CONTROL
        frames); they count against every cap.  At least one datagram is
        still taken from a non-empty queue, as without extras.  ``reliable`` as for
        :meth:`encode_datagrams`.
        """

        chosen = self.active_mcs_entry if entry is None else entry
        extras = [int(length) for length in extra_mpdu_lengths]
        if chosen.family == "v6":
            if not datagrams:
                return 0
            lengths = [*extras, *(mpdu_length(piece) for piece in datagrams)]
            layout = self._plan_blocks(
                chosen, lengths, limits, minimum=len(extras) + 1,
                breaks=_class_breaks(len(extras), len(datagrams), reliable),
            )
            return layout.mpdu_count - len(extras)
        take = plan_aggregate(
            [*extras, *(mpdu_length(piece) for piece in datagrams)],
            lambda body: self.burst_sample_count(chosen, body),
            self._profile.sample_rate,
            limits,
        )
        if not extras:
            return take
        return min(len(datagrams), max(take - len(extras), 1))

    def encode_datagrams(
        self,
        datagrams: Sequence[Datagram],
        *,
        entry: McsTableEntry | None = None,
        control_payloads: Sequence[bytes] = (),
        reliable: Collection[int] = (),
        status: tuple[Status, bytes] | None = None,
    ) -> OutgoingBurst:
        """Encode ``datagrams`` as the subframes of one burst, in order.

        ``entry`` pins the format the caller planned the aggregate with, so an
        MCS change between planning and encoding cannot stretch a burst past
        its airtime cap; by default the active format is used.  Each burst
        also takes the next scrambler seed (1..127) so that constellation
        statistics, PAPR and the level after peak scaling do not depend on
        what the application sent.

        ``control_payloads`` become CONTROL frames ahead of the data, each
        numbered from the separate control sequence; ``datagrams`` may then
        be empty (a control-only burst).

        ``reliable``: the indices of the datagrams that may have to be sent again.  In a
        v6 burst they get blocks and sequence numbers of their own; a v5 burst has no
        number to ask for it by, and carries them like the others.  ``status``, with its
        control payload, goes out if there are no datagrams, or if a v6 burst's last
        block has room for it; see :attr:`OutgoingBurst.status`.
        """

        pieces = tuple(datagrams)
        controls = tuple(control_payloads)
        if status is not None and not pieces:
            controls += (status[1],)
        if not pieces and not controls:
            raise ValueError("a burst needs at least one datagram or control payload")
        if any(type(payload) is not bytes for payload in controls):
            raise TypeError("control payloads must be bytes")
        chosen = (
            self.active_mcs_entry
            if entry is None
            else require_tx_entry(entry, v6_tx=self._profile.v6_tx)
        )
        v6 = chosen.family == "v6"
        marked = tuple(sorted(reliable)) if v6 else ()
        with self._codec_lock:
            control_sequences = tuple(
                next(self._control_sequence) % _SEQUENCE_MODULUS for _ in controls
            )
            sequences = tuple(
                next(self._reliable_sequence if index in marked else self._sequence)
                % _SEQUENCE_MODULUS
                for index in range(len(pieces))
            )
            if len(marked) < len(pieces):
                last = max(index for index in range(len(pieces)) if index not in marked)
                self._next_sequence = (sequences[last] + 1) % _SEQUENCE_MODULUS
            seed = (
                self._next_seed()
                if self._scrambler or v6  # a v6 SIG cannot say "no scrambler"
                else 0
            )
            burst_id = self._next_burst_id() if v6 else None
        mpdus = [
            _control_frame(chosen, sequence, payload)
            for sequence, payload in zip(control_sequences, controls, strict=True)
        ]
        mpdus += [
            serialize_frame(
                Frame(
                    protocol_version=CURRENT_PROTOCOL_VERSION,
                    kind=FrameKind.DATA,
                    mcs=chosen.modulation,
                    sequence=sequence,
                    payload=piece.encode(),
                )
            )
            for sequence, piece in zip(sequences, pieces, strict=True)
        ]
        carried = None
        sent_status = status is not None and not pieces
        if v6:
            layout = self._plan_blocks(
                chosen, [len(mpdu) for mpdu in mpdus], _NO_LIMITS, minimum=len(mpdus),
                breaks=_class_breaks(len(controls), len(pieces), marked),
            )
            counts = layout.counts
            if status is not None and pieces and _fits_last_block(
                [len(mpdu) for mpdu in mpdus], layout, control_mpdu_length(status[1])
            ):
                with self._codec_lock:
                    sequence = next(self._control_sequence) % _SEQUENCE_MODULUS
                mpdus.append(_control_frame(chosen, sequence, status[1]))
                control_sequences += (sequence,)
                counts = (*counts[:-1], counts[-1] + 1)
                sent_status = True
            reliable_mpdus = {len(controls) + index for index in marked}
            blocks = pack_blocks(mpdus, layout.block_bytes, counts, reliable_mpdus)
            encoded = encode_burst_v6(
                blocks,
                chosen,
                self._burst_config,
                scrambler_seed=seed,
                burst_id=burst_id,
            )
            payload_bytes = layout.block_bytes * len(counts)
            if marked:
                ends = list(itertools.accumulate(counts))
                carried = FirstTransmission(
                    chosen,
                    encoded.plan.codes.base_graph,
                    layout.block_bytes,
                    {
                        number: block
                        for number, (block, end, count) in enumerate(
                            zip(blocks, ends, counts, strict=True)
                        )
                        if reliable_mpdus & set(range(end - count, end))
                    },
                )
        else:
            encoded = encode_burst_v5(
                pack_ampdu(mpdus), chosen, self._burst_config, scrambler_seed=seed
            )
            payload_bytes = encoded.header.psdu_length
        return OutgoingBurst(
            samples=self._with_guards(encoded.samples),
            sequences=sequences,
            datagrams=pieces,
            mcs_index=chosen.index,
            modulation=chosen.modulation,
            wire_version=chosen.wire_version,
            psdu_bytes=payload_bytes,
            control_sequences=control_sequences,
            scrambler_seed=seed,
            burst_id=burst_id,
            block_count=len(layout.counts) if v6 else None,
            reliable=marked,
            carried=carried,
            status=status[0] if sent_status else None,
        )

    def encode_retransmission(self, again: Retransmission) -> OutgoingBurst:
        """The blocks of ``again``, byte for byte, in a burst with a number of its own."""

        with self._codec_lock:
            seed, burst_id = self._next_seed(), self._next_burst_id()
        encoded = encode_burst_v6(
            tuple(again.blocks.values()),
            again.entry,
            self._burst_config,
            scrambler_seed=seed,
            burst_id=burst_id,
            sig2=V6Sig2(
                original_burst_id=again.original_burst_id,
                blocks=tuple(again.blocks),
                rv=0,
                retransmission=again.attempt,
                base_graph=again.base_graph,
            ),
        )
        return OutgoingBurst(
            samples=self._with_guards(encoded.samples),
            sequences=(),
            datagrams=(),
            mcs_index=again.entry.index,
            modulation=again.entry.modulation,
            wire_version=again.entry.wire_version,
            psdu_bytes=again.block_bytes * len(again.blocks),
            scrambler_seed=seed,
            burst_id=burst_id,
            block_count=len(again.blocks),
            carried=again,
        )

    def _next_seed(self) -> int:
        return next(self._seed_counter) % self._seed_count + self._seed_low

    def _next_burst_id(self) -> int:
        return next(self._burst_ids) % BURST_ID_MODULUS

    def _with_guards(self, samples: NDArray[np.complex64]) -> NDArray[np.complex64]:
        return np.concatenate((self._guard_pre, samples, self._guard_post)).astype(
            np.complex64, copy=False
        )

    def encode_message(self, message: bytes) -> tuple[OutgoingBurst, ...]:
        """Fragment one message and encode each fragment as its own burst.

        No aggregation: this is the one-shot path for tests, offline runs and
        the profile check.  Live traffic goes through the transmit worker,
        which aggregates whatever is queued when the radio has room.
        """

        entry = self.active_mcs_entry
        return tuple(
            self.encode_datagrams((piece,), entry=entry)
            for piece in self.fragment_message(message)
        )


@dataclass(frozen=True, slots=True)
class ReceiveStats:
    """Counters the receiver can honestly derive from a one-way stream.

    ``bursts_decoded`` counts frames (datagrams), not radio bursts: a v5
    burst carries several, and loss is measured per frame from sequence
    gaps, so the loss ratio keeps one meaning for both families.

    The subframe counters describe v5 A-MPDUs only.  ``subframes_ok`` and
    ``subframes_bad`` count MPDUs whose CRC-32 passed or failed after a valid
    delimiter; ``bad_delimiters`` counts damaged stretches where no delimiter
    was found, and ``delimiter_resyncs`` those after which the parser found a
    later one.  Subframes lost inside a damaged stretch appear in none of
    them, only as sequence gaps.
    """

    samples_consumed: int = 0
    bursts_decoded: int = 0
    payload_bytes_decoded: int = 0
    messages_delivered: int = 0
    message_bytes_delivered: int = 0
    sequence_gaps: int = 0
    missing_bursts: int = 0
    foreign_bursts: int = 0
    incomplete_messages_dropped: int = 0
    psdus_received: int = 0
    psdus_fcs_failed: int = 0
    subframes_ok: int = 0
    subframes_bad: int = 0
    bad_delimiters: int = 0
    delimiter_resyncs: int = 0
    # CRC-valid CONTROL frames (link-layer PDUs, never datagrams), and bursts
    # a control handler dropped whole (a node's own leakage).
    control_frames: int = 0
    dropped_bursts: int = 0
    # Of dropped_bursts, those recognised by their SIG scrambler seed (the
    # receiver's own seed range); and DATA sequence re-synchronisations
    # after an implausible jump (see DUPLEX_MAX_SEQUENCE_GAP).
    own_seed_drops: int = 0
    sequence_resyncs: int = 0
    # Exceptions raised by the control handler; the frame is then accepted
    # and the rest of the burst delivered as if there were no handler.
    control_handler_errors: int = 0

    @property
    def expected_bursts(self) -> int:
        return self.bursts_decoded + self.missing_bursts

    @property
    def burst_loss_ratio(self) -> float:
        """Fraction of expected frames that never arrived intact.

        A frame counts as missing when the PHY sequence number skips it.  That
        covers a preamble the receiver never detected, a burst whose CRC
        failed and a v5 subframe whose own CRC failed; a one-way link cannot
        tell those apart.
        """

        expected = self.expected_bursts
        return 0.0 if expected == 0 else self.missing_bursts / expected


class RateMeter:
    """Bit rate of a growing byte counter over the most recent ``window_s``.

    The windows show this next to the lifetime average, which idle time before
    the first message keeps dragging down long after traffic has started.
    """

    def __init__(self, window_s: float = 2.0) -> None:
        self._window_s = window_s
        self._points: deque[tuple[float, int]] = deque()

    def update(self, now_s: float, total_bytes: int) -> None:
        self._points.append((now_s, total_bytes))
        # Keep one point at or before the window start so the span stays full.
        while len(self._points) > 2 and self._points[1][0] <= now_s - self._window_s:
            self._points.popleft()

    @property
    def bits_per_second(self) -> float:
        if len(self._points) < 2:
            return 0.0
        (start_s, start_bytes), (end_s, end_bytes) = self._points[0], self._points[-1]
        span = end_s - start_s
        return 0.0 if span <= 0.0 else (end_bytes - start_bytes) * 8 / span


@dataclass(frozen=True, slots=True)
class BurstObservation:
    """One decoded burst, whether or not it completed a message.

    The constellation is a property of every burst that decoded, so it must
    not wait for a message: a fragmented transfer would leave the plot frozen
    between fragments, and a burst from another application would never show
    at all even though the receiver demodulated it.

    For a v5 burst ``sequence`` is that of its first CRC-valid subframe and
    ``subframes`` the number of CRC-valid subframes; a legacy burst has one.
    ``mcs_index`` is None only for a legacy header naming no table entry.
    """

    sequence: int
    wire_version: int
    modulation: MCS
    payload_symbols: NDArray[np.complex64]
    evm: float | None
    effective_snr_db: float | None
    is_ours: bool
    mcs_index: int | None = None
    subframes: int = 1


@dataclass(frozen=True, slots=True)
class ReceivedMessage:
    """One delivered application message and its measurement context."""

    message: ReassembledMessage
    sequence: int
    wire_version: int
    modulation: MCS
    payload_symbols: NDArray[np.complex64]
    evm: float | None
    effective_snr_db: float | None
    latency_s: float | None
    same_clock_domain: bool
    mcs_index: int | None = None
    # 1: it came in its first transmission; 2, 3: in the first, second one after that.
    attempt: int = 1


@dataclass(frozen=True, slots=True)
class _BurstContext:
    """What every frame of one burst shares when it is accepted."""

    wire_version: int
    modulation: MCS
    mcs_index: int | None
    payload_symbols: NDArray[np.complex64]
    evm: float | None
    effective_snr_db: float | None
    # Absolute stream offset of the burst, the key for its preamble SNR.
    burst_start: int | None = None
    # A burst that starts later was accepted before it (a long-range one, see
    # StreamingBurstDecoder).
    late: bool = False
    attempt: int = 1


@dataclass(slots=True)
class _OpenGap:
    """``size`` sequences from ``first`` on, skipped before the burst at ``at``.

    ``came`` are those that came after all, as offsets from ``first``: one that comes
    twice is one.
    """

    at: int
    first: int
    size: int
    came: set[int] = field(default_factory=set)

    @property
    def missing(self) -> int:
        return self.size - len(self.came)


@dataclass
class _HeldReport:
    """A burst's report, and what its event line needs, until its gap is settled."""

    at: int
    report: BurstReport
    event: Callable[..., None] | None = None


@dataclass
class _SequenceTracker:
    """Track a wrapping 16-bit sequence counter across a lossy link.

    ``max_gap`` None keeps the one-way receiver's rule: any forward jump is
    loss.  With a ``max_gap``, a jump of more than ``max_gap`` (either way) is
    held as a candidate and changes nothing; if the next sequence continues
    from the candidate rather than from ``last``, the tracker re-synchronises
    there without counting loss (``resyncs``).
    """

    last: int | None = None
    gaps: int = 0
    missing: int = 0
    max_gap: int | None = None
    resyncs: int = 0
    _candidate: int | None = None
    _open: deque[_OpenGap] = field(default_factory=deque)

    def observe(self, sequence: int, *, late: bool = False, open_at: int | None = None) -> None:
        """``late``: the burst came after one that starts later on the air.

        ``open_at``: where this burst starts, if some that start before it may still come.
        A gap before ``sequence`` is then counted by :meth:`settle`, without those that came.
        """

        if self.last is None:
            self.last = sequence
            return
        if late:
            behind = (self.last - sequence) % _SEQUENCE_MODULUS
            if 0 < behind <= (self.max_gap or _SEQUENCE_MODULUS // 2):
                for gap in self._open:
                    offset = (sequence - gap.first) % _SEQUENCE_MODULUS
                    if offset < gap.size:
                        gap.came.add(offset)
                return
        forward = (sequence - self.last) % _SEQUENCE_MODULUS
        if self.max_gap is not None and forward > self.max_gap:
            candidate, self._candidate = self._candidate, sequence
            if candidate is not None and 0 < (sequence - candidate) % _SEQUENCE_MODULUS <= (
                self.max_gap
            ):
                self.last = sequence
                self.resyncs += 1
                self._candidate = None
            return
        self._candidate = None
        # A wrap-distance in the upper half means the burst arrived out of
        # order rather than that nearly 65k bursts vanished.  Reordering is
        # not expected on this link, so do not invent loss from it.
        if forward == 0 or forward > _SEQUENCE_MODULUS // 2:
            return
        if forward > 1:
            size = forward - 1
            if open_at is None:
                self.gaps += 1
                self.missing += size
            else:
                first = (self.last + 1) % _SEQUENCE_MODULUS
                self._open.append(_OpenGap(open_at, first, size))
        self.last = sequence

    def is_open(self, at: int | None) -> bool:
        """Whether the burst that starts at ``at`` was observed after a gap still open."""

        return any(gap.at == at for gap in self._open)

    def settle(self, at: int) -> int:
        """Nothing that starts before ``at`` will come any more; how many more are missing."""

        missing = 0
        while self._open and self._open[0].at <= at:
            gap = self._open.popleft()
            self.gaps += gap.missing > 0
            missing += gap.missing
        self.missing += missing
        return missing


@dataclass(frozen=True, slots=True)
class ControlContext:
    """What the receiver knows about the burst a CONTROL frame came in.

    ``link_snr_db`` is that burst's preamble SNR, None if it was not measured.
    ``device_time_s`` is the device time of the burst's first preamble sample,
    None without a device clock (:meth:`MessageReceiver.set_device_clock`).
    """

    t_s: float
    mcs_index: int | None
    link_snr_db: float | None
    control_sequence: int
    device_time_s: float | None = None


class ControlVerdict(enum.Enum):
    """A control handler's answer.  DROP_BURST counts only for the burst's
    first CRC-valid subframe: the whole PSDU is then neither tracked nor
    delivered (a node uses it for its own transmitter's leakage)."""

    ACCEPT = 0
    DROP_BURST = 1


class Retransmitter(Protocol):
    """Puts reliable packets back in order and answers for them (``retx_node.RetxNode``)."""

    def on_burst(self, burst: ReceivedBurst, now: float) -> tuple[Packet, ...]:
        """Take in one v6 burst of the peer; the packets to deliver now."""
        ...

    def release(self, now: float) -> tuple[Packet, ...]:
        """The packets that have waited long enough for an earlier one."""
        ...


@dataclass(frozen=True, slots=True)
class _Reliable:
    """``Packet.content``: a datagram, and the burst it came in."""

    datagram: Datagram
    context: _BurstContext


class ControlHandler(Protocol):
    """Receives the payload of every CRC-valid CONTROL frame, on the RX thread.

    An exception is counted in ``ReceiveStats.control_handler_errors`` and
    treated as ACCEPT, so the rest of the burst is still delivered.
    """

    def on_control(self, payload: bytes, context: ControlContext) -> ControlVerdict: ...


class MessageReceiver:
    """Recover application messages from a free-running sample stream.

    CONTROL frames are never datagrams: they are counted in
    ``ReceiveStats.control_frames`` and, if a ``control_handler`` is given,
    handed to it.  Every burst that carried at least one of our DATA frames
    is also summarised as a :class:`~ofdm_message_link.la.api.BurstReport`
    for :meth:`drain_burst_reports`.

    Duplex options, all without effect when not given (``rx_app``):

    * ``own_seed_range`` (inclusive scrambler seeds this node's own
      transmitter uses, see :func:`node_seed_range`; taken from the control
      handler's ``own_seed_range`` attribute when not passed): a v5 burst
      whose SIG seed lies in it is the node's own leakage and is dropped
      whole, even when its CONTROL subframe did not decode.
    * ``max_sequence_gap``: see :data:`DUPLEX_MAX_SEQUENCE_GAP`, the default
      when a control handler or an own seed range is set; otherwise no limit.
      It also bounds ``BurstReport.subframes_lost``.

    ``inline_decode_max_samples`` (decode workers only; 0 = off): a burst of at
    most this many samples is decoded on the calling thread when no burst is
    with the workers (:class:`SegmentDecodePool` ``inline_max_samples``); the
    results, their order and the counters are those of the workers.

    ``retx`` takes the reliable packets of v6 bursts and says which to deliver when.
    Without it they are delivered as they come and retransmissions are ignored.  Loss,
    burst reports and ``bursts_decoded`` are of first transmissions either way.
    """

    def __init__(
        self,
        profile: PhyProfile,
        *,
        max_pending_messages: int = 16,
        max_observations: int = 64,
        decode_workers: int = 1,
        control_handler: ControlHandler | None = None,
        own_seed_range: tuple[int, int] | None = None,
        max_sequence_gap: int | None = None,
        clock=time.monotonic,
        overload: OverloadProtection | None = None,
        inline_decode_max_samples: int = 0,
        retx: Retransmitter | None = None,
    ) -> None:
        if not isinstance(profile, PhyProfile):
            raise TypeError("profile must be a PhyProfile")
        if own_seed_range is None and control_handler is not None:
            offered = getattr(control_handler, "own_seed_range", None)
            own_seed_range = offered if isinstance(offered, tuple) else None
        if own_seed_range is not None:
            low, high = own_seed_range
            if not (type(low) is int and type(high) is int and 1 <= low <= high <= 127):
                raise ValueError("own_seed_range must be (low, high) with 1 <= low <= high <= 127")
            own_seed_range = (low, high)
        if max_sequence_gap is None and (
            control_handler is not None or own_seed_range is not None
        ):
            max_sequence_gap = DUPLEX_MAX_SEQUENCE_GAP
        if max_sequence_gap is not None and (
            type(max_sequence_gap) is not int or max_sequence_gap < 1
        ):
            raise ValueError("max_sequence_gap must be a positive integer")
        if type(decode_workers) is not int or decode_workers < 1:
            raise ValueError("decode_workers must be a positive integer")
        self._profile = profile
        self._selection = select_frame_decoder(profile.config)
        self._decoder = StreamingBurstDecoder(
            build_burst_config(profile.config),
            frame_decoder=self._selection.frame_decoder,
            symbol_demapper=self._selection.symbol_demapper,
        )
        self._latest_start = -1  # of the bursts accepted so far
        # Long-range bursts are handed over late.  Until the detector is past a burst
        # that follows a gap, its report and event line wait for them: a sequence that
        # still comes was not lost.  Only once the peer sent the new format, so nothing
        # waits for a peer that cannot send those.
        self._new_format_heard = False
        self._held_reports: deque[_HeldReport] = deque()
        # (bursts given to the pool, long_settled then), and how many came back.
        self._marks: deque[tuple[int, int | None]] = deque()
        self._pool_results = 0
        self._undelivered: tuple[ReceivedMessage, ...] = ()  # of a flush that timed out
        self._reassembler = Reassembler(max_pending=max_pending_messages)
        self._own_seed_range = own_seed_range
        self._tracker = _SequenceTracker(max_gap=max_sequence_gap)
        self._retx = retx
        self._reliable_tracker = _SequenceTracker(max_gap=max_sequence_gap)
        self._trackers = (self._tracker, self._reliable_tracker)
        self._reliable_seen: list[int] = []  # sequences in the burst in hand
        self._origin = datagram.local_origin()
        self._stats = ReceiveStats()
        self._observations: deque[BurstObservation] = deque(maxlen=max_observations)
        self._control_handler = control_handler
        self._clock = clock
        self._burst_reports: deque[BurstReport] = deque(maxlen=BURST_REPORT_HISTORY)
        self._peer_snrs: deque[float] = deque(maxlen=BURST_REPORT_HISTORY)
        # Why a decode worker raised, per segment (decode workers only).
        self._decode_errors: deque[str] = deque(maxlen=BURST_REPORT_HISTORY)
        # Per-burst events (node_app --events): None unless enable_burst_events.
        self._burst_recorder = None
        # Device time of a stream offset (set_device_clock), and the offset its stream began at.
        self._device_clock: Callable[[int], float | None] | None = None
        self._device_clock_base = 0
        # One worker keeps the original inline decoder untouched.  More move
        # each burst's payload decode, and its quality measurement, to worker
        # processes while acquisition and headers stay on this owner.
        # Opt-in overload protection, off unless --overload-protection set it.
        self._overload = overload_from_environment() if overload is None else overload
        self._pool = None
        if decode_workers > 1:
            from ofdm_link.runtime.segment_decode_pool import SegmentDecodePool

            self._pool = SegmentDecodePool(
                profile.config,
                workers=decode_workers,
                annotate=burst_quality,
                overload=self._overload,
                inline_max_samples=inline_decode_max_samples,
            )
        elif self._overload.give_up_after:
            from ofdm_link.phy.turbo import set_hopeless_block_give_up

            set_hopeless_block_give_up(self._overload.give_up_after)

    @property
    def profile(self) -> PhyProfile:
        return self._profile

    def enable_burst_events(self, recorder) -> None:
        """Report every acquired preamble and its outcome to ``recorder``.

        ``recorder`` is a :class:`~.burst_events.BurstEventRecorder` (or
        anything with its methods).  Off unless this is called; it costs one
        attribute test per burst stage when off.
        """

        self._burst_recorder = recorder
        self._decoder.burst_observer = recorder

    def set_device_clock(self, clock: Callable[[int], float | None] | None) -> None:
        """Device time for :class:`ControlContext`, from the stream that starts now.

        ``clock(offset)`` gives the device seconds of the sample ``offset``
        samples into the stream fed from here on (a UHD source's
        ``device_time_at``), or None; ``None`` turns device times off.
        """

        self._device_clock = clock
        self._device_clock_base = self._stats.samples_consumed

    @property
    def decode_workers(self) -> int:
        return 1 if self._pool is None else self._pool.workers

    @property
    def stats(self) -> ReceiveStats:
        return replace(
            self._stats,
            sequence_gaps=sum(tracker.gaps for tracker in self._trackers),
            missing_bursts=self._missing,
            sequence_resyncs=sum(tracker.resyncs for tracker in self._trackers),
            incomplete_messages_dropped=self._reassembler.incomplete_dropped,
        )

    @property
    def _missing(self) -> int:
        return sum(tracker.missing for tracker in self._trackers)

    def drain_observations(self) -> tuple[BurstObservation, ...]:
        """Take every burst decoded since the last call, oldest first.

        Bounded: if a caller stops draining, the oldest observations are
        dropped rather than the receiver growing without limit.
        """

        drained = tuple(self._observations)
        self._observations.clear()
        return drained

    def drain_burst_reports(self) -> tuple[BurstReport, ...]:
        """Take the report of every DATA burst accepted since the last call.

        Bounded like :meth:`drain_observations`.  ``subframes_lost`` is the
        growth of the DATA sequence-gap count at that burst, so it covers
        whole bursts missed before it as well as its own bad subframes.
        """

        drained = tuple(self._burst_reports)
        self._burst_reports.clear()
        return drained

    def drain_link_snr_db(self) -> tuple[float, ...]:
        """Preamble SNR, in dB, of every burst acquired since the last call.

        Unlike a burst's EVM, this is measured whether or not the burst then
        decoded, so it keeps describing the channel while bursts are lost.
        """

        return self._decoder.drain_link_snr_db()

    def drain_peer_snr_db(self) -> tuple[float, ...]:
        """Preamble SNR, in dB, of every burst accepted since the last call.

        Like :meth:`drain_link_snr_db` but only for bursts whose header
        decoded and that were not dropped as the node's own (by the control
        handler or the own seed range): what a node may report to its peer.
        A preamble whose header failed cannot be attributed and is left out.
        Bounded like :meth:`drain_burst_reports`.
        """

        drained = tuple(self._peer_snrs)
        self._peer_snrs.clear()
        return drained

    def drain_decode_errors(self) -> tuple[str, ...]:
        """Take the error of every burst a decode worker raised on since the last call.

        Each such burst is already counted as an undiagnosed payload failure
        and its later bursts are still delivered; this is so the error is
        surfaced, as an exception from an inline decode is.  Bounded like
        :meth:`drain_burst_reports`; always empty without decode workers.
        """

        drained = tuple(self._decode_errors)
        self._decode_errors.clear()
        return drained

    def take_long_rx_error(self) -> str | None:
        """What went wrong with listening for the long-range opening, once; else None."""

        return self._decoder.take_long_rx_error()

    def decoder_snapshot(self):
        """Return bounded acquisition/header/payload counters for observers."""

        return self._decoder.snapshot()

    def feed(
        self, samples: NDArray[np.complex64], *, assume_finite: bool = False
    ) -> tuple[ReceivedMessage, ...]:
        """Consume one sample chunk and return every message it completed.

        With decode workers, a message is returned once its burst's payload
        has been decoded, which can be a later call than the one that carried
        its samples; the order is still the stream's.  ``assume_finite`` is
        for a source that guarantees finite samples (``finite_samples``):
        a complex64 chunk then skips the decoder's finite check.
        """

        recorder = self._burst_recorder
        if recorder is not None:
            recorder.on_feed(self._stats.samples_consumed, int(np.asarray(samples).size))
        self._stats = replace(
            self._stats,
            samples_consumed=self._stats.samples_consumed + int(np.asarray(samples).size),
        )
        delivered = self._decode(np.asarray(samples), assume_finite)
        return delivered if self._retx is None else delivered + self.release_held()

    def release_held(self) -> tuple[ReceivedMessage, ...]:
        """The messages of packets that no longer wait for an earlier one.

        :meth:`feed` does this too; call it when no samples come.
        """

        if self._retx is None:
            return ()
        return tuple(self._hand_up(self._retx.release(self._clock())))

    def _decode(
        self, values: NDArray[np.complex64], assume_finite: bool
    ) -> tuple[ReceivedMessage, ...]:
        pieces = [
            values[start : start + _DECODER_CHUNK_SAMPLES]
            for start in range(0, values.size, _DECODER_CHUNK_SAMPLES)
        ] or [values]
        if self._pool is None:
            delivered: list[ReceivedMessage] = []
            for piece in pieces:
                for burst in self._decoder.feed(piece, assume_finite=assume_finite):
                    delivered.extend(self._accept(burst, None))
            self._release_reports()
            return tuple(delivered)
        # Segments go out in full batches as soon as there are enough, so the
        # workers start while later pieces are still being scanned, and the
        # remainder goes at the end of the chunk.
        results: list = []
        waiting: list = []
        try:
            for piece in pieces:
                waiting.extend(self._decoder.feed_segments(piece, assume_finite=assume_finite))
                if len(waiting) >= self._pool.max_batch:
                    results.extend(self._submit(waiting))
                    waiting.clear()
            if waiting:
                results.extend(self._submit(waiting))
            results.extend(self._pool.collect())
        except DecodePoolError as error:
            # What was decoded before the pool failed still goes out, in order.
            results.extend(self._pool.collect())
            error.delivered = self._accept_results(results)
            raise
        return self._accept_results(results)

    def _submit(self, segments: list) -> tuple:
        """Hand segments to the pool; tell the burst recorder of any it dropped (opt-in)."""

        if self._burst_recorder is None or not self._overload.drop_when_full:
            return self._pool.submit_many(segments)
        before = self._pool.snapshot().dropped_full
        ready = self._pool.submit_many(segments)
        dropped = self._pool.snapshot().dropped_full - before
        if dropped:
            self._burst_recorder.dropped(dropped)
        return ready

    def flush(self, timeout: float | None = None) -> tuple[ReceivedMessage, ...]:
        """Wait for payloads still being decoded and return their messages.

        The long-range detector finishes the samples fed so far first, and the reports
        that waited for it are complete.

        ``TimeoutError`` loses nothing: a later :meth:`flush` or :meth:`collect`
        returns those messages.  A :class:`DecodePoolError` carries the
        messages decoded before it in ``delivered``.
        """

        if self._decoder.wait_long(timeout):
            self._undelivered += self._decode(_NO_SAMPLES, True)
        delivered = (
            self._hand_over()
            if self._pool is None
            else self._take_from_pool(lambda: self._pool.drain(timeout))
        )
        self._release_reports(all_of_them=True)
        return delivered

    def collect(self) -> tuple[ReceivedMessage, ...]:
        """The messages of payloads already decoded; never waits."""

        if self._pool is None:
            return ()
        return self._take_from_pool(self._pool.collect)

    def end_of_stream(self) -> None:
        """The radio stopped: the next samples do not continue this stream."""

        self._decoder.reset_stream()
        self._release_reports()

    def give_up_decoding(self) -> tuple[tuple[ReceivedMessage, ...], int]:
        """The messages of what has finished, and how many bursts had not."""

        if self._pool is None:
            return (), 0
        try:
            unfinished = self._pool.give_up()
        except DecodePoolError as error:
            error.delivered = self._accept_results(self._pool.collect())
            raise
        delivered = self._take_from_pool(self._pool.collect)
        self._release_reports(all_of_them=True)
        return delivered, unfinished

    def interrupt_decoding(self) -> None:
        """From another thread: end a feed that is waiting on the decode workers."""

        if self._pool is not None:
            self._pool.interrupt()

    def _take_from_pool(self, take) -> tuple[ReceivedMessage, ...]:
        try:
            results = take()
        except DecodePoolError as error:
            error.delivered = self._hand_over() + self._accept_results(self._pool.collect())
            raise
        return self._hand_over() + self._accept_results(results)

    def _hand_over(self) -> tuple[ReceivedMessage, ...]:
        held, self._undelivered = self._undelivered, ()
        return held

    def decode_pool_snapshot(self):
        """Pool counters, or None when decoding inline."""

        return None if self._pool is None else self._pool.snapshot()

    def decode_worker_cpu_seconds(self) -> float | None:
        """CPU seconds used so far by the decode workers; None when inline."""

        return None if self._pool is None else self._pool.worker_cpu_seconds()

    def close(self) -> None:
        """Stop the decoder's thread and any decode workers; safe to call more than once."""

        self._decoder.close()
        if self._pool is not None:
            self._pool.close()

    def _accept_results(self, results) -> tuple[ReceivedMessage, ...]:
        delivered: list[ReceivedMessage] = []
        for result in results:
            self._pool_results += 1
            burst = result.burst
            # A v5 PSDU whose FCS failed has both a burst, for its CRC-valid
            # subframes, and a failure for the counters.
            self._decoder.record_payload_outcome(result.failure, burst)
            if result.error is not None:
                self._decode_errors.append(result.error)
            if burst is not None:
                delivered.extend(self._accept(burst, result.annotation))
        self._release_reports()
        return tuple(delivered)

    def _release_reports(self, *, all_of_them: bool = False) -> None:
        """Complete the held reports whose gap no burst can fill any more.

        Call it when every burst the decoder handed out was accepted, or is with the pool.
        """

        if not self._held_reports:
            self._marks.clear()
            return
        settled = self._decoder.long_settled
        if self._pool is not None:
            given = self._pool.snapshot().submitted
            if self._marks and self._marks[-1][0] == given:
                self._marks.pop()
            self._marks.append((given, settled))
            settled = -1
            while self._marks and self._marks[0][0] <= self._pool_results:
                settled = self._marks.popleft()[1]
        while self._held_reports and (
            all_of_them or settled is None or self._held_reports[0].at <= settled
        ):
            held = self._held_reports.popleft()
            lost = self._bounded_lost(sum(tracker.settle(held.at) for tracker in self._trackers))
            self._burst_reports.append(replace(held.report, subframes_lost=lost))
            if held.event is not None:
                held.event(lost=lost)

    def _accept(self, burst: AnyDecodedBurst, quality) -> list[ReceivedMessage]:
        """Deliver what one decoded burst carries, legacy or v5."""

        if quality is None:
            quality = burst_quality(burst)
        if self._burst_recorder is not None:
            return self._accept_recorded(burst, quality)
        if isinstance(burst, DecodedBurst):
            return self._accept_legacy(burst, quality)
        return self._accept_psdu(burst, quality)

    def _accept_recorded(self, burst: AnyDecodedBurst, quality) -> list[ReceivedMessage]:
        """:meth:`_accept`, then what the burst carried, read off the counters, to the recorder."""

        before = self._stats
        last_report = self._burst_reports[-1] if self._burst_reports else None
        last_held = self._held_reports[-1] if self._held_reports else None
        legacy = isinstance(burst, DecodedBurst)
        delivered = (self._accept_legacy(burst, quality) if legacy
                     else self._accept_psdu(burst, quality))
        after = self._stats
        report = self._burst_reports[-1] if self._burst_reports else None
        report = None if report is last_report else report
        held = self._held_reports[-1] if self._held_reports else None
        held = None if held is last_held else held
        if held is not None:
            report = held.report
        if after.dropped_bursts > before.dropped_bursts:
            kind = "own"
        elif after.bursts_decoded > before.bursts_decoded:
            kind = "data"
        elif after.control_frames > before.control_frames:
            kind = "control"
        elif after.foreign_bursts > before.foreign_bursts:
            kind = "foreign"
        elif getattr(burst, "sig2", None) is not None:
            kind = "retx"
        else:
            kind = "other"
        if legacy:
            try:
                mcs = mcs_index_for_wire(burst.frame.mcs, burst.diagnostics.wire_version)
            except McsTableError:
                mcs = None
            sf_ok, sf_bad, fcs = (1 if kind != "own" else 0), 0, None
        else:
            mcs = burst.mcs_index
            sf_ok = after.subframes_ok - before.subframes_ok
            sf_bad = after.subframes_bad - before.subframes_bad
            fcs = _payload_ok(burst)
        diagnostics = burst.diagnostics
        event = partial(
            self._burst_recorder.link,
            getattr(burst, "burst_start", None), kind, mcs,
            None if report is None else report.first_sequence, sf_ok, sf_bad, fcs=fcs,
            nv_sig=diagnostics.header_noise_variance, nv_dec=diagnostics.ltf_noise_variance,
            v6=(v6_event_fields(burst, self._reliable_seen)
                if isinstance(burst, DecodedBlocksBurst) else None),
        )
        if held is not None:
            held.event = event
        else:
            event(lost=None if report is None else report.subframes_lost)
        return delivered

    def _accept_legacy(self, burst: DecodedBurst, quality) -> list[ReceivedMessage]:
        frame = burst.frame
        wire_version = burst.diagnostics.wire_version
        try:
            index: int | None = mcs_index_for_wire(frame.mcs, wire_version)
        except McsTableError:
            index = None
        context = _BurstContext(
            wire_version=wire_version,
            modulation=frame.mcs,
            mcs_index=index,
            payload_symbols=burst.payload_symbols,
            evm=quality[0],
            effective_snr_db=quality[1],
            burst_start=getattr(burst, "burst_start", None),
            late=self._is_late(getattr(burst, "burst_start", None)),
        )
        if frame.kind == FrameKind.CONTROL:
            verdict = self._accept_control(frame, context)
            if verdict is ControlVerdict.DROP_BURST:
                self._stats = replace(self._stats, dropped_bursts=self._stats.dropped_bursts + 1)
                return []
            self._note_peer_snr(context)
            self._observe(context, frame.sequence, is_ours=False, subframes=1)
            return []
        self._note_peer_snr(context)
        missing_before = self._tracker.missing
        delivered, is_ours = self._accept_frame(frame, context)
        self._observe(context, frame.sequence, is_ours=is_ours, subframes=1)
        if is_ours:
            self._report_burst(context, frame.sequence, 1, missing_before, fcs_ok=None)
        return delivered

    def _accept_psdu(self, burst, quality) -> list[ReceivedMessage]:
        """Unpack a v5 A-MPDU or v6 blocks; deliver every subframe whose CRC-32 passed.

        Delivery does not wait for the PSDU's FCS: a failed FCS means some
        bytes are wrong, and each frame's own CRC-32 says which frames those
        were.  Dropping the whole burst would turn one damaged code block
        into the loss of every datagram it shared a burst with.  A v6 block has
        to pass its own CRC first: a short one has only 16 bits of it.
        """

        seed = getattr(burst, "scrambler_seed", None)
        own = self._own_seed_range
        if own is not None and seed is not None and own[0] <= seed <= own[1]:
            # The node's own transmitter, recognised from the SIG alone.
            self._stats = replace(
                self._stats,
                dropped_bursts=self._stats.dropped_bursts + 1,
                own_seed_drops=self._stats.own_seed_drops + 1,
            )
            return []
        v6 = isinstance(burst, DecodedBlocksBurst)
        self._new_format_heard = self._new_format_heard or v6
        # A retransmission counts for nothing that describes the link: those numbers are
        # of first transmissions.  What is not reliable in it is old, and dropped.
        again = v6 and burst.sig2 is not None
        if v6:
            blocks = [None if block is None else unpack_block(block) for block in burst.blocks]
            bad_delimiters = sum(
                block is not None and not block.complete for block in blocks
            )
            resyncs = 0
        else:
            parsed = unpack_ampdu(burst.body)
            blocks = [BlockContent(parsed.mpdus, (False,) * len(parsed.mpdus), True)]
            bad_delimiters, resyncs = parsed.bad_delimiters, parsed.resyncs
        fcs_ok = _payload_ok(burst)
        context = _BurstContext(
            wire_version=burst.diagnostics.wire_version,
            modulation=burst.modulation,
            mcs_index=burst.mcs_index,
            payload_symbols=burst.payload_symbols,
            evm=quality[0],
            effective_snr_db=quality[1],
            burst_start=getattr(burst, "burst_start", None),
            late=self._is_late(getattr(burst, "burst_start", None)),
            attempt=1 + burst.sig2.retransmission if again else 1,
        )
        delivered: list[ReceivedMessage] = []
        outcomes: list[BlockOutcome] = []
        self._reliable_seen = []
        only_status = not again
        good = bad = 0
        first_sequence: int | None = None
        first_control: int | None = None
        first_data: int | None = None
        data_ok = 0
        any_ours = False
        missing_before = self._missing
        for block in blocks:
            if block is None:
                outcomes.append(BlockOutcome(decoded=False))
                continue
            packets: list[Packet] = []
            bad_before = bad
            for mpdu, reliable in zip(block.mpdus, block.reliable, strict=True):
                try:
                    frame = deserialize_frame(mpdu)
                except FrameDecodeError:
                    bad += 1
                    continue
                good += 1
                if frame.kind == FrameKind.CONTROL:
                    if again:
                        continue
                    only_status = only_status and v6 and is_status(frame.payload)
                    verdict = self._accept_control(frame, context)
                    if good == 1 and verdict is ControlVerdict.DROP_BURST:
                        self._stats = replace(
                            self._stats, dropped_bursts=self._stats.dropped_bursts + 1
                        )
                        return []
                    if first_control is None:
                        first_control = frame.sequence
                    continue
                only_status = False
                if again and not reliable:
                    continue
                if first_sequence is None:
                    first_sequence = frame.sequence
                if reliable:
                    piece = self._accept_reliable(frame, context)
                    is_ours = piece is not None
                    if is_ours:
                        packets.append(Packet(frame.sequence, _Reliable(piece, context)))
                else:
                    messages, is_ours = self._accept_frame(frame, context)
                    delivered.extend(messages)
                if is_ours:
                    data_ok += 1
                    if first_data is None:
                        first_data = frame.sequence
                any_ours = any_ours or is_ours
            packets_ok = block.complete and bad == bad_before
            outcomes.append(BlockOutcome(True, packets_ok, tuple(packets)))
        if v6 and self._retx is not None:
            handed_up = self._retx.on_burst(
                ReceivedBurst(
                    burst_id=burst.header.burst_id,
                    blocks=tuple(outcomes),
                    original_burst_id=burst.sig2.original_burst_id if again else None,
                    block_numbers=burst.sig2.blocks if again else (),
                    status_only=only_status and all(outcome.received for outcome in outcomes),
                    late=context.late,
                ),
                self._clock(),
            )
            delivered.extend(self._hand_up(handed_up))
        elif not again:
            delivered.extend(
                self._hand_up(packet for outcome in outcomes for packet in outcome.packets)
            )
        if first_sequence is None:
            first_sequence = first_control
        self._note_peer_snr(context)
        self._stats = replace(
            self._stats,
            psdus_received=self._stats.psdus_received + 1,
            psdus_fcs_failed=self._stats.psdus_fcs_failed + (0 if fcs_ok else 1),
            subframes_ok=self._stats.subframes_ok + good,
            subframes_bad=self._stats.subframes_bad + bad,
            bad_delimiters=self._stats.bad_delimiters + bad_delimiters,
            delimiter_resyncs=self._stats.delimiter_resyncs + resyncs,
        )
        if first_sequence is not None:
            self._observe(context, first_sequence, is_ours=any_ours, subframes=good)
        # A v6 burst with failed blocks and no DATA is reported too: how it was
        # received tells the peer's link adaptation why.
        if not again and (first_data is not None or (v6 and not fcs_ok)):
            self._report_burst(
                context,
                first_data,
                data_ok,
                missing_before,
                fcs_ok=fcs_ok,
                sinr_data_db=burst.diagnostics.sinr_data_db if v6 else None,
                clipped=burst.diagnostics.peak >= CLIPPING_LEVEL if v6 else None,
            )
        return delivered

    def _accept_control(self, frame: Frame, context: _BurstContext) -> ControlVerdict:
        """Count one CRC-valid CONTROL frame and hand it to the handler."""

        self._stats = replace(self._stats, control_frames=self._stats.control_frames + 1)
        if self._control_handler is None:
            return ControlVerdict.ACCEPT
        try:
            verdict = self._control_handler.on_control(
                frame.payload,
                ControlContext(
                    t_s=self._clock(),
                    mcs_index=context.mcs_index,
                    link_snr_db=self._snr_at(context.burst_start),
                    control_sequence=frame.sequence,
                    device_time_s=self._device_time_at(context.burst_start),
                ),
            )
        except Exception:
            # A handler bug must not cost the DATA subframes behind it.
            self._stats = replace(
                self._stats, control_handler_errors=self._stats.control_handler_errors + 1
            )
            return ControlVerdict.ACCEPT
        return verdict if isinstance(verdict, ControlVerdict) else ControlVerdict.ACCEPT

    def _report_burst(
        self,
        context: _BurstContext,
        first_sequence: int | None,
        subframes_ok: int,
        missing_before: int,
        *,
        fcs_ok: bool | None,
        sinr_data_db: float | None = None,
        clipped: bool | None = None,
    ) -> None:
        report = BurstReport(
            t_s=self._clock(),
            first_sequence=first_sequence,
            mcs_index=context.mcs_index,
            snr_db=self._snr_at(context.burst_start),
            subframes_ok=subframes_ok,
            subframes_lost=self._bounded_lost(self._missing - missing_before),
            fcs_ok=fcs_ok,
            sinr_data_db=sinr_data_db,
            clipped=clipped,
        )
        if any(tracker.is_open(context.burst_start) for tracker in self._trackers):
            self._held_reports.append(_HeldReport(context.burst_start, report))
        else:
            self._burst_reports.append(report)

    def _open_at(self, burst_start: int | None) -> int | None:
        """``burst_start`` if long-range bursts before it may still come, else None."""

        if not self._new_format_heard or self._decoder.long_settled is None:
            return None
        return burst_start

    def _is_late(self, burst_start: int | None) -> bool:
        if burst_start is None or burst_start < self._latest_start:
            return burst_start is not None
        self._latest_start = burst_start
        return False

    def _note_peer_snr(self, context: _BurstContext) -> None:
        snr = self._snr_at(context.burst_start)
        if snr is not None:
            self._peer_snrs.append(snr)

    def _bounded_lost(self, lost: int) -> int:
        limit = self._tracker.max_gap
        return lost if limit is None else min(lost, limit)

    def _device_time_at(self, burst_start: int | None) -> float | None:
        clock = self._device_clock
        if clock is None or burst_start is None:
            return None
        offset = burst_start - self._device_clock_base
        return clock(offset) if offset >= 0 else None

    def _snr_at(self, burst_start: int | None) -> float | None:
        return None if burst_start is None else self._decoder.snr_at(burst_start)

    def _observe(
        self, context: _BurstContext, sequence: int, *, is_ours: bool, subframes: int
    ) -> None:
        self._observations.append(
            BurstObservation(
                sequence=sequence,
                wire_version=context.wire_version,
                modulation=context.modulation,
                payload_symbols=context.payload_symbols,
                evm=context.evm,
                effective_snr_db=context.effective_snr_db,
                is_ours=is_ours,
                mcs_index=context.mcs_index,
                subframes=subframes,
            )
        )

    def _accept_frame(
        self, frame: Frame, context: _BurstContext
    ) -> tuple[list[ReceivedMessage], bool]:
        """Account for one CRC-valid frame; returns (messages, is_ours)."""

        parsed = self._read_datagram(frame)
        if parsed is None:
            return [], False
        self._count_frame(self._tracker, frame, parsed, context)
        return self._reassemble(parsed, frame.sequence, context), True

    def _accept_reliable(self, frame: Frame, context: _BurstContext) -> Datagram | None:
        """Account for one CRC-valid reliable frame; it is delivered in its turn."""

        parsed = self._read_datagram(frame)
        if parsed is not None:
            self._reliable_seen.append(frame.sequence)
            if context.attempt == 1:
                self._count_frame(self._reliable_tracker, frame, parsed, context)
        return parsed

    def _hand_up(self, packets: Iterable[Packet]) -> list[ReceivedMessage]:
        return [
            message
            for packet in packets
            for message in self._reassemble(
                packet.content.datagram, packet.sequence, packet.content.context
            )
        ]

    def _read_datagram(self, frame: Frame) -> Datagram | None:
        try:
            return datagram.decode(frame.payload)
        except datagram.DatagramError:
            # A CRC-valid frame that is not one of ours: another
            # application on the same channel, not a link error.
            self._stats = replace(
                self._stats,
                foreign_bursts=self._stats.foreign_bursts + 1,
            )
            return None

    def _count_frame(
        self, tracker: _SequenceTracker, frame: Frame, parsed: Datagram, context: _BurstContext
    ) -> None:
        tracker.observe(
            frame.sequence, late=context.late, open_at=self._open_at(context.burst_start)
        )
        self._stats = replace(
            self._stats,
            bursts_decoded=self._stats.bursts_decoded + 1,
            payload_bytes_decoded=self._stats.payload_bytes_decoded + len(parsed.payload),
        )

    def _reassemble(
        self, parsed: Datagram, sequence: int, context: _BurstContext
    ) -> list[ReceivedMessage]:
        message = self._reassembler.accept(parsed)
        if message is None:
            return []
        self._stats = replace(
            self._stats,
            messages_delivered=self._stats.messages_delivered + 1,
            message_bytes_delivered=(
                self._stats.message_bytes_delivered + len(message.payload)
            ),
        )
        return [
            ReceivedMessage(
                message=message,
                sequence=sequence,
                wire_version=context.wire_version,
                modulation=context.modulation,
                payload_symbols=context.payload_symbols,
                evm=context.evm,
                effective_snr_db=context.effective_snr_db,
                latency_s=self._latency_for(message),
                same_clock_domain=message.origin == self._origin,
                mcs_index=context.mcs_index,
                attempt=context.attempt,
            )
        ]

    def _latency_for(self, message: ReassembledMessage) -> float | None:
        """One-way latency, or None when the clocks are not comparable.

        ``CLOCK_MONOTONIC`` is system-wide on Linux, so two processes on one
        host can be differenced.  Two hosts cannot, and this demo does not
        discipline either radio to a shared time reference, so there is no
        honest number to report across a real over-the-air hop between hosts.
        """

        if message.origin != self._origin:
            return None
        import time

        elapsed_ns = time.monotonic_ns() - message.tx_monotonic_ns
        return elapsed_ns / 1e9 if elapsed_ns >= 0 else None


def _constellation(mcs: MCS) -> NDArray[np.complex64]:
    """Return the unit-power reference constellation for one MCS."""

    bits_per_symbol = mcs.bits_per_symbol
    patterns = np.array(
        [
            [(index >> (bits_per_symbol - 1 - bit)) & 1 for bit in range(bits_per_symbol)]
            for index in range(1 << bits_per_symbol)
        ],
        dtype=np.uint8,
    ).ravel()
    return map_symbols(patterns, mcs)


def _payload_ok(burst) -> bool:
    """Whether the whole payload checked: a v5 PSDU's FCS, all of a v6 burst's blocks."""

    if isinstance(burst, DecodedBlocksBurst):
        return burst.fcs_ok
    return bool(burst.result.fcs_ok)


def sequence_runs(sequences: Iterable[int]) -> list[list[int]]:
    """``[first, count]`` of each run of consecutive 16-bit sequences."""

    runs: list[list[int]] = []
    for sequence in sequences:
        if runs and (sequence - sum(runs[-1])) % _SEQUENCE_MODULUS == 0:
            runs[-1][1] += 1
        else:
            runs.append([sequence, 1])
    return runs


def v6_event_fields(
    burst: DecodedBlocksBurst, reliable: Sequence[int] = ()
) -> dict[str, object]:
    """What a ``burst`` event line says about a v6 burst besides the common fields.

    Nothing is combined yet, so ``blk_comb`` (blocks that needed it) is 0.  ``rel``, the
    ``reliable`` sequences in it as :func:`sequence_runs`, only where there are any.
    """

    sig2 = burst.sig2
    return {
        "fmt": "v6",
        "pre": mcs_entry(burst.mcs_index).opening,
        "bid": burst.header.burst_id,
        "try": 1 if sig2 is None else 1 + sig2.retransmission,
        "orig_bid": None if sig2 is None else sig2.original_burst_id,
        "blk_n": len(burst.blocks),
        "blk_ok": burst.blocks_ok,
        "blk_comb": 0,
        "mid": burst.header.midamble_interval,
        "sinr_db": round(burst.diagnostics.sinr_data_db, 3),
        **({"rel": sequence_runs(reliable)} if reliable else {}),
    }


def burst_modulation(burst: AnyDecodedBurst) -> MCS:
    """Payload constellation of a decoded burst of either family."""

    return burst.frame.mcs if isinstance(burst, DecodedBurst) else burst.modulation


def burst_quality(burst: AnyDecodedBurst) -> tuple[float | None, float | None]:
    """:func:`measure_quality` for one decoded burst; runs in decode workers.

    A v6 burst brings only some of its equalized symbols: its effective SNR is ``sinr_data_db``
    scaled from the sample rate to the occupied carriers, and the EVM that SNR's.
    """

    if isinstance(burst, DecodedBlocksBurst):
        snr_db = burst.diagnostics.sinr_data_db + _OCCUPIED_DB
        return 10.0 ** (-snr_db / 20.0), snr_db
    return measure_quality(burst.payload_symbols, burst_modulation(burst))


def measure_quality(
    payload_symbols: NDArray[np.complex64],
    mcs: MCS,
) -> tuple[float | None, float | None]:
    """Decision-directed EVM and effective SNR for one burst's payload.

    The equalizer preserves the channel's amplitude, so the symbols are first
    scaled to the reference constellation's unit power before each is assigned
    to its nearest ideal point.  ``normalized_evm`` then removes the residual
    complex gain it estimates.  Being decision-directed, this saturates once
    errors are frequent enough to pick the wrong reference point; it describes
    a burst that decoded, not the link's behaviour at its failure threshold.
    """

    symbols = np.asarray(payload_symbols, dtype=np.complex128).ravel()
    if symbols.size == 0:
        return (None, None)
    power = float(np.mean(np.abs(symbols) ** 2))
    if not np.isfinite(power) or power <= 0.0:
        return (None, None)
    scaled = symbols / np.sqrt(power)
    return normalized_evm(_nearest_reference(scaled, mcs), scaled)


@lru_cache(maxsize=4)
def _reference_grid(
    mcs: MCS,
) -> tuple[NDArray[np.complex128], NDArray[np.float64], NDArray[np.intp]]:
    """The reference points, their axis levels, and the index of each level pair.

    Every constellation here is square (QPSK, 16QAM, 64QAM): point ``index[i, q]``
    is ``levels[i] + 1j * levels[q]``.
    """

    reference = np.asarray(_constellation(mcs), dtype=np.complex128)
    levels = np.unique(reference.real)
    if not np.array_equal(levels, np.unique(reference.imag)) or levels.size**2 != reference.size:
        raise ValueError(f"{mcs.name} is not a square constellation")
    index = np.full((levels.size, levels.size), -1, dtype=np.intp)
    index[np.searchsorted(levels, reference.real), np.searchsorted(levels, reference.imag)] = (
        np.arange(reference.size)
    )
    for array in (reference, levels, index):
        array.setflags(write=False)
    return reference, levels, index


def _nearest_reference(scaled: NDArray[np.complex128], mcs: MCS) -> NDArray[np.complex128]:
    """Each symbol's nearest reference point, exactly as an argmin over all of them.

    The nearest point of a square constellation is the nearest level on each
    axis, which rounding the coordinate in level units finds.  Only a
    coordinate within ``_TIE_BAND`` level units of a decision boundary could
    be judged differently by the complex distance a full ``argmin`` uses, so
    those few symbols take the full search and its tie rule (the lower
    reference index wins).  The result is the argmin's, at the cost of two
    roundings per symbol instead of 64 distances for 64QAM.
    """

    reference, levels, index = _reference_grid(mcs)
    step = (levels[-1] - levels[0]) / (levels.size - 1)
    u = (scaled.real - levels[0]) / step
    v = (scaled.imag - levels[0]) / step
    top = levels.size - 1
    nearest = reference[
        index[
            np.clip(np.rint(u), 0, top).astype(np.intp),
            np.clip(np.rint(v), 0, top).astype(np.intp),
        ]
    ]
    boundary = (np.abs(u - np.floor(u) - 0.5) < _TIE_BAND) | (
        np.abs(v - np.floor(v) - 0.5) < _TIE_BAND
    )
    if np.any(boundary):
        close = scaled[boundary]
        nearest[boundary] = reference[
            np.argmin(np.abs(close[:, None] - reference[None, :]), axis=1)
        ]
    return nearest


# Level units around a decision boundary inside which the full search decides.
_TIE_BAND = 1e-6


def concatenate_bursts(bursts: Iterable[OutgoingBurst]) -> NDArray[np.complex64]:
    """Join bursts into one contiguous buffer, for tests and offline runs."""

    blocks = [burst.samples for burst in bursts]
    if not blocks:
        return np.zeros(0, dtype=np.complex64)
    return np.concatenate(blocks).astype(np.complex64, copy=False)
