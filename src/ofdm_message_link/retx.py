"""Retransmission of v6 blocks (ARQ): what to send again, what to report, what to hand up.

No I/O, no clock, no thread and no wire bytes: the caller passes ``now`` (seconds,
its own monotonic clock) with every event and carries the results out.  The two
ends are separate and know nothing of each other; a node has one of each::

    transmit side                              receive side
      on_sent(every v6 burst)                    on_burst(every v6 burst) -> packets
      on_status(STATUS from the peer)            release(now) -> packets that waited long enough
      on_report() (a link report from it)
      next_retransmission(now, mcs) -> blocks    pending_status(now) -> STATUS, on_status_sent
      wake_at(now, mcs)                          wake_at()
      drain_given_up()                           drain_forgotten()

Neither is thread-safe.  With retransmission off the caller creates neither.

How the ends agree on what is lost
----------------------------------
A STATUS speaks of the *original* burst numbers.  A block confirmed once stays
confirmed.  A block reported missing is lost only if the peer had already seen a
burst at least as new as the block's last transmission (``latest_burst_id``);
otherwise the news is older than the copy now on its way.  So a STATUS may be
repeated, late or lost without a block going out twice for one loss.

A burst that is not listed is confirmed, unless ``Status.unknown_to`` says that the
receiver cannot tell: it has just started, or heard nothing for so long that the
numbers may have gone round, or the STATUS had no room for all that is missing.
Such bursts stay buffered and their timeout runs.

A transmission nobody reports on counts as lost after a timeout.  It follows the time
STATUS really take (:meth:`RetxSender._timeout_s`): a peer too busy to decode in time
would otherwise get everything three times, and be busier still.  Once the timeout reaches
``lifetime_s`` nothing would be sent again in time.  If then no STATUS at all was quick for a
``lifetime_s``, the peer has a queue that never empties, and STATUS that go alone would only
add to it: they are a ``lifetime_s`` apart then (``peer_busy_until``).  Not longer: were that
more than the time between two packets of a sparse exchange, STATUS would wait for a report to
ride on and come late, at both ends, and each would go on taking the other for busy.

The timeout alone does not tell: it is as long when some STATUS are quick and some had to wait
for a burst to ride on, because the *other* end holds its own back; two ends that each took
that for a busy peer would keep each other there.  The verdict lapses a second after the last
STATUS that bears it out, whatever comes or does not come then: it cannot outlast the traffic
it was made from.

Missing bursts alone do not call for a STATUS, only with reliable traffic in the last
``lifetime_s``.  A STATUS whose block failed looks like any other loss, so on a bad
link two idle ends would otherwise answer each other for ever.

Order and duplicates
--------------------
Duplicates are recognised by (original burst, block).  Order comes from the
packets' own sequence numbers, which count reliable packets only.  A packet
waits for an earlier one at most ``reorder_hold_s``; one that arrives after that
is still handed up, late.

A restarted transmitter is recognised in band, by a burst number that does not
advance, or a first transmission whose packets do not.

HARQ (not implemented)
----------------------
Soft information never passes through here.  Its owner is a store in the receive
process, keyed by (original burst, block): it combines and decodes again *before*
``on_burst``, says with :attr:`BlockOutcome.soft_kept` what it holds (the STATUS
then says ``SOFT_KEPT``), and frees what :meth:`RetxReceiver.drain_forgotten` names.
"""

from __future__ import annotations

import enum
import math
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ofdm_link.phy.header_v6 import BURST_ID_MODULUS
from ofdm_link.phy.mcs_table import McsTableEntry

SEQUENCE_MODULUS = 1 << 16
WINDOW_IDS = BURST_ID_MODULUS // 2
"""A burst this many numbers back is void: further, old and new look alike."""
MAX_BUFFERED_BURSTS = 256
MAX_HELD_PACKETS = 2048
MAX_STATUS_ENTRIES = 42  # what the 255-byte body of a CONTROL PDU holds, ``unknown_to`` too
MAX_RETRANSMISSIONS = 3  # what the SIG2 can say
AIRTIME_WINDOW_S = 0.2
STATUS_WAIT_S = 0.002
"""A STATUS waits this long for a burst to ride on before it goes alone."""
STATUS_INTERVAL_S = 0.010
STATUS_INTERVAL_LONG_S = 0.030
STATUS_REPEATS = 3
UNANSWERED_BURSTS = 8
UNANSWERED_REPORTS = 3
"""So many transmissions timed out, then so many reports from the peer, and no STATUS: it does
not take part (or hears nothing).  Then a timeout repeats nothing, until a STATUS comes."""
BUSY_S = 1.0
"""For so long the peer is taken for busy.  A queue that is empty for a moment does not end it."""
LONGEST_ANSWER_LIFETIMES = 1.5
"""A STATUS that took longer counts as this long: a pause of the link is soon forgotten.  More
than 1, so that the timeout for a peer always too slow comes out well above the lifetime."""
SILENCE_LIFETIMES = 2
"""After this many ``lifetime_s`` without a burst the numbers may have gone round:
nothing sent before is still repeated, and what its numbers stood for is forgotten."""


def _behind(newer: int, older: int) -> int:
    """How many burst numbers ``older`` is behind ``newer``; WINDOW_IDS or more: it is not."""

    return (newer - older) % BURST_ID_MODULUS


@dataclass(frozen=True, slots=True)
class RetxSettings:
    """``link.retx.*`` of the configuration in seconds, and the aggregation's burst air-time cap.

    ``rto_s``: the shortest timeout.  None: from the TX lead.
    """

    max_retx: int = 2
    lifetime_s: float = 0.200
    rto_s: float | None = None
    max_airtime_share: float = 0.25
    reorder_hold_s: float = 0.150
    max_burst_airtime_s: float = 0.004

    def __post_init__(self) -> None:
        if not 1 <= self.max_retx <= MAX_RETRANSMISSIONS:
            raise ValueError(f"max_retx must be in [1, {MAX_RETRANSMISSIONS}]")

    def shortest_timeout_s(self, tx_lead_s: float, long_range: bool) -> float:
        """How long a transmission may go without any report on it, at least."""

        if self.rto_s is not None:
            return self.rto_s
        return 2.0 * tx_lead_s + (0.070 if long_range else 0.030)


# -- STATUS --------------------------------------------------------------------


class BurstState(enum.IntEnum):
    """Why a burst is listed in a STATUS."""

    NOT_SEEN = 0
    BLOCKS_FAILED = 1
    SOFT_KEPT = 2  # blocks failed, the soft information of at least one is kept


@dataclass(frozen=True, slots=True)
class StatusEntry:
    """One original burst that is not known to be complete, and its blocks that are here."""

    burst_id: int
    state: int
    received: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class Status:
    """What a receiver tells the transmitter; ``control.py`` knows its bytes.

    ``unknown_to``: no statement on this burst number and older ones, except those
    listed.  Of the others up to ``latest_burst_id``, all not listed were received.
    It takes the place of one of the :data:`MAX_STATUS_ENTRIES` entries.
    """

    latest_burst_id: int
    entries: tuple[StatusEntry, ...] = ()
    unknown_to: int | None = None


# -- transmit side -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FirstTransmission:
    """The reliable blocks of a new burst by block number.  Their data is opaque here."""

    entry: McsTableEntry
    base_graph: int
    block_bytes: int
    blocks: Mapping[int, object]


@dataclass(frozen=True, slots=True)
class Retransmission:
    """One burst to send: these blocks of ``original_burst_id``, unchanged, with a SIG2."""

    original_burst_id: int
    attempt: int  # 1 for the first retransmission
    entry: McsTableEntry
    base_graph: int
    block_bytes: int
    blocks: Mapping[int, object]
    airtime_s: float


@dataclass(frozen=True, slots=True)
class GivenUp:
    """Blocks that will not be sent again: ``max_retx``, ``expired`` or ``buffer_full``.

    The peer did not confirm them; the last copy may still have arrived.
    """

    original_burst_id: int
    blocks: tuple[int, ...]
    reason: str


def retransmission_entry(
    original: McsTableEntry, current: McsTableEntry, usable: Sequence[McsTableEntry]
) -> McsTableEntry:
    """The slower of both formats, as an entry a retransmission can use.

    ``current`` may be an old-format entry, which has no SIG2: then the fastest new
    one that is not faster, or the slowest there is.
    """

    limit = min(original.spectral_efficiency, current.spectral_efficiency)
    candidates = [entry for entry in usable if entry.family == "v6"] or [original]
    slow = [entry for entry in candidates if entry.spectral_efficiency <= limit]
    if slow:
        return max(slow, key=lambda entry: entry.spectral_efficiency)
    return min(candidates, key=lambda entry: entry.spectral_efficiency)


@dataclass(slots=True)
class _Block:
    data: object
    last_id: int  # the burst of its last transmission
    resent: int = 0
    timeouts: int = 0
    wanted: bool = False  # known or presumed lost, to be sent again


@dataclass(slots=True)
class _Burst:
    burst_id: int
    sent_at: float
    first: FirstTransmission
    blocks: dict[int, _Block]  # the unconfirmed ones


class RetxSender:
    """The transmit side: keeps reliable blocks until confirmed, resent enough, or too old.

    ``airtime_s(entry, block_bytes, block_count, base_graph)`` is the air time of a
    retransmission burst.  ``tx_lead_s`` and ``long_range`` (control bursts go out, or
    come in, with the long-range opening) may be changed at any time.
    """

    def __init__(
        self,
        settings: RetxSettings,
        airtime_s: Callable[[McsTableEntry, int, int, int], float],
        usable: Sequence[McsTableEntry],
        *,
        tx_lead_s: float,
    ) -> None:
        self._settings = settings
        self._airtime_s = airtime_s
        self._usable = tuple(usable)
        self.tx_lead_s = tx_lead_s
        self.long_range = False
        self._newest: int | None = None
        # Since the last STATUS: transmissions timed out, and reports heard after those.
        self._unanswered = self._reports = 0
        # Both in the order sent.
        self._bursts: dict[int, _Burst] = {}
        # By how often the blocks timed out before: each time they wait twice as long.
        self._flights: tuple[dict[int, tuple[float, _Burst, tuple[int, ...]]], ...] = tuple(
            {} for _ in range(settings.max_retx + 1)
        )
        # For the timeout: when each burst number was last sent, when the newest one a STATUS
        # has named was, and how long the STATUS took (mean and mean deviation).
        self._sent_at: list[float | None] = [None] * BURST_ID_MODULUS
        self._named_at = -math.inf
        self._answer_s: tuple[float, float] | None = None
        self._quick_at = -math.inf  # when the last STATUS came that was
        self.peer_busy_until = -math.inf
        """Till when STATUS of this node that go alone would only add to the peer's work."""
        self._airtimes: deque[tuple[float, float]] = deque()
        self._given_up: deque[GivenUp] = deque(maxlen=MAX_BUFFERED_BURSTS)
        self._counts: Counter[str] = Counter()

    def on_sent(
        self, burst_id: int, now: float, carried: FirstTransmission | Retransmission | None = None
    ) -> None:
        """The transport took a v6 burst.  Every one is reported, whatever it carries."""

        self._newest = burst_id
        self._sent_at[burst_id] = now
        self._advance(now)
        if isinstance(carried, FirstTransmission) and carried.blocks:
            burst = _Burst(
                burst_id,
                now,
                carried,
                {number: _Block(data, burst_id) for number, data in carried.blocks.items()},
            )
            self._bursts[burst_id] = burst
            self._flights[0][burst_id] = (now, burst, tuple(burst.blocks))
            self._counts["blocks"] += len(burst.blocks)
            if len(self._bursts) > MAX_BUFFERED_BURSTS:
                oldest = next(iter(self._bursts.values()))
                self._give_up(oldest, tuple(oldest.blocks), "buffer_full")
        elif isinstance(carried, Retransmission):
            self._airtimes.append((now, carried.airtime_s))
            self._counts["retransmitted_bursts"] += 1
            self._counts["retransmitted_blocks"] += len(carried.blocks)
            burst = self._bursts.get(carried.original_burst_id)
            if burst is None:
                return  # confirmed or given up while this was being encoded
            numbers = tuple(number for number in carried.blocks if number in burst.blocks)
            for number in numbers:
                block = burst.blocks[number]
                block.resent += 1
                block.last_id = burst_id
                block.wanted = False
            timeouts = max((burst.blocks[number].timeouts for number in numbers), default=0)
            self._flights[timeouts][burst_id] = (now, burst, numbers)

    def on_status(self, status: Status, now: float) -> None:
        """Apply one STATUS, new, repeated or late."""

        self._unanswered = self._reports = 0
        latest = status.latest_burst_id
        if self._newest is None or _behind(self._newest, latest) >= WINDOW_IDS:
            self._counts["status_ignored"] += 1  # about a burst not sent yet: before a restart
            return
        self._counts["status"] += 1
        self._measure(latest, now)
        listed = {entry.burst_id: entry for entry in status.entries}
        unknown_age = WINDOW_IDS
        if status.unknown_to is not None:
            unknown_age = _behind(latest, status.unknown_to)
        for burst in list(self._bursts.values()):
            age = _behind(latest, burst.burst_id)
            if age >= WINDOW_IDS:
                break  # this one and the rest went out after what the peer has seen
            entry = listed.get(burst.burst_id)
            if entry is None and age >= unknown_age:
                continue
            for number, block in list(burst.blocks.items()):
                if entry is None or number in entry.received:
                    self._counts["confirmed_blocks"] += 1
                    self._remove(burst, number)
                elif not block.wanted and _behind(latest, block.last_id) < WINDOW_IDS:
                    self._lost(burst, number)

    def on_report(self) -> None:
        """The peer was heard: a link report from it, which it sends with or without ARQ."""

        if self._unanswered >= UNANSWERED_BURSTS:
            self._reports += 1

    def next_retransmission(self, now: float, current: McsTableEntry) -> Retransmission | None:
        """What to send now ahead of new data, or None.  ``current``: the new data's format.

        Nothing changes until :meth:`on_sent` says it went out, so asking again gives
        the same blocks.  The oldest burst goes first.
        """

        self._advance(now)
        for burst in self._bursts.values():
            wanted = [number for number, block in burst.blocks.items() if block.wanted]
            if not wanted:
                continue
            # The SIG2 has one attempt number for all blocks.
            resent = burst.blocks[wanted[0]].resent
            numbers = sorted(n for n in wanted if burst.blocks[n].resent == resent)
            return self._fitting(now, burst, numbers, resent + 1, current)
        return None

    def wake_at(self, now: float, current: McsTableEntry) -> float | None:
        """When to ask again: ``now`` if there is something to send, None if nothing can come."""

        if self.next_retransmission(now, current) is not None:
            return now
        times = []
        if self._airtimes and any(
            block.wanted for burst in self._bursts.values() for block in burst.blocks.values()
        ):
            times.append(self._airtimes[0][0] + AIRTIME_WINDOW_S)
        for timeouts, flight in enumerate(self._flights):
            if flight:
                sent_at, _, _ = next(iter(flight.values()))
                times.append(sent_at + self._timeout_s(timeouts))
        return min(times, default=None)

    def drain_given_up(self) -> tuple[GivenUp, ...]:
        """The blocks given up since the last call (the newest ones, if nobody asked for long)."""

        drained = tuple(self._given_up)
        self._given_up.clear()
        return drained

    def snapshot(self) -> dict[str, float]:
        """Counters, the timeout, and what is kept now."""

        return {
            **self._counts,
            "timeout_ms": round(1e3 * self._timeout_s(), 1),
            "buffered_bursts": len(self._bursts),
            "buffered_blocks": sum(len(burst.blocks) for burst in self._bursts.values()),
            "in_flight": sum(len(flight) for flight in self._flights),
            "peer_silent": int(self._peer_silent()),
        }

    def _peer_silent(self) -> bool:
        return self._reports >= UNANSWERED_REPORTS

    def _measure(self, latest: int, now: float) -> None:
        """A STATUS names ``latest``.  Every transmission has a number of its own, so its time is
        certain, also of blocks sent again.  A number named before says nothing new."""

        sent_at = self._sent_at[latest]
        if sent_at is None or sent_at <= self._named_at:
            return
        self._named_at = sent_at
        lifetime = self._settings.lifetime_s
        took = min(now - sent_at, LONGEST_ANSWER_LIFETIMES * lifetime)
        if self._answer_s is None:
            self._answer_s = took, took / 2
        else:  # the smoothing of TCP (RFC 6298)
            mean, deviation = self._answer_s
            deviation += (abs(took - mean) - deviation) / 4
            self._answer_s = mean + (took - mean) / 8, deviation
        shortest = self._settings.shortest_timeout_s(self.tx_lead_s, self.long_range)
        if took <= max(shortest, lifetime / 2):
            self._quick_at = now
        if now > self._quick_at + lifetime and self._timeout_s() >= lifetime:
            self.peer_busy_until = now + BUSY_S

    def _timeout_s(self, timeouts: int = 0) -> float:
        """For a transmission of blocks that timed out ``timeouts`` times before."""

        timeout = self._settings.shortest_timeout_s(self.tx_lead_s, self.long_range)
        if self._answer_s is not None:
            mean, deviation = self._answer_s
            timeout = max(timeout, mean + 4 * deviation)
        return min(timeout * 2**timeouts, self._settings.lifetime_s)

    def _fitting(
        self, now: float, burst: _Burst, numbers: list[int], attempt: int, current: McsTableEntry
    ) -> Retransmission | None:
        """As many of the blocks as one burst and the air-time share allow, at least one."""

        first = burst.first
        entry = retransmission_entry(first.entry, current, self._usable)
        while self._airtimes and now >= self._airtimes[0][0] + AIRTIME_WINDOW_S:
            self._airtimes.popleft()
        budget = self._settings.max_airtime_share * AIRTIME_WINDOW_S - sum(
            airtime for _, airtime in self._airtimes
        )
        for count in range(len(numbers), 0, -1):
            airtime = self._airtime_s(entry, first.block_bytes, count, first.base_graph)
            short_enough = count == 1 or airtime <= self._settings.max_burst_airtime_s
            affordable = airtime <= budget or (count == 1 and not self._airtimes)
            if short_enough and affordable:
                return Retransmission(
                    burst.burst_id,
                    attempt,
                    entry,
                    first.base_graph,
                    first.block_bytes,
                    {number: burst.blocks[number].data for number in numbers[:count]},
                    airtime,
                )
        return None

    def _advance(self, now: float) -> None:
        """Give up what is too old; what nobody reported on in time counts as lost."""

        while self._bursts:
            burst = next(iter(self._bursts.values()))
            if (
                now < burst.sent_at + self._settings.lifetime_s
                and _behind(self._newest, burst.burst_id) < WINDOW_IDS
            ):
                break
            self._give_up(burst, tuple(burst.blocks), "expired")
        for timeouts, flight in enumerate(self._flights):
            timeout = self._timeout_s(timeouts)
            while flight:
                burst_id, (sent_at, burst, numbers) = next(iter(flight.items()))
                overdue = now >= sent_at + timeout
                if not overdue and _behind(self._newest, burst_id) < WINDOW_IDS:
                    break
                del flight[burst_id]
                self._timed_out(burst_id, burst, numbers)

    def _timed_out(self, burst_id: int, burst: _Burst, numbers: tuple[int, ...]) -> None:
        waiting = [
            number for number in numbers
            if number in burst.blocks
            and burst.blocks[number].last_id == burst_id
            and not burst.blocks[number].wanted
        ]
        if not waiting:
            return
        self._counts["timeouts"] += len(waiting)
        self._unanswered += 1
        if self._peer_silent():
            return  # kept until too old: a STATUS may ask for them
        for number in waiting:
            burst.blocks[number].timeouts += 1
            self._lost(burst, number)

    def _lost(self, burst: _Burst, number: int) -> None:
        if burst.blocks[number].resent >= self._settings.max_retx:
            self._give_up(burst, (number,), "max_retx")
        else:
            burst.blocks[number].wanted = True

    def _give_up(self, burst: _Burst, numbers: tuple[int, ...], reason: str) -> None:
        self._given_up.append(GivenUp(burst.burst_id, numbers, reason))
        self._counts[f"given_up_{reason}"] += len(numbers)
        for number in numbers:
            self._remove(burst, number)

    def _remove(self, burst: _Burst, number: int) -> None:
        del burst.blocks[number]
        if not burst.blocks:
            del self._bursts[burst.burst_id]


# -- receive side --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Packet:
    """One reliable packet.  ``sequence`` counts reliable packets only, modulo 2**16."""

    sequence: int
    content: object


@dataclass(frozen=True, slots=True)
class BlockOutcome:
    """One block of a received burst.

    ``decoded``: the block code's CRCs passed.  ``packets_ok``: the subframes follow
    each other from the start of the block to its fill, there is at least one, and
    every CRC-32 passed.  Only both make a block received.  ``packets`` are its
    reliable packets, in order; the caller delivers the others itself, at once.
    """

    decoded: bool
    packets_ok: bool = False
    packets: tuple[Packet, ...] = ()
    soft_kept: bool = False

    @property
    def received(self) -> bool:
        return self.decoded and self.packets_ok


@dataclass(frozen=True, slots=True)
class ReceivedBurst:
    """One v6 burst of the peer whose header was read, bursts in the order received.

    A retransmission has ``original_burst_id`` and the ``block_numbers`` of its SIG2.
    ``status_only``: it carried a STATUS and nothing else, and that was read.
    ``late``: it started before a burst that is already here.  The long-range opening
    takes longer to find, so such a burst can come after a short one sent after it.
    """

    burst_id: int
    blocks: tuple[BlockOutcome, ...]
    original_burst_id: int | None = None
    block_numbers: tuple[int, ...] = ()
    status_only: bool = False
    late: bool = False


@dataclass(slots=True)
class _Record:
    """What is here of one burst number."""

    noticed_at: float
    seen: bool = False  # its header, or a retransmission of its blocks
    count: int | None = None  # its blocks; None until its own header is read
    received: set[int] = field(default_factory=set)
    soft: set[int] = field(default_factory=set)
    reports: int = 0  # STATUS that listed it since the last bad news

    @property
    def complete(self) -> bool:
        return self.count is not None and len(self.received) >= self.count

    @property
    def state(self) -> BurstState:
        if self.soft:
            return BurstState.SOFT_KEPT
        return BurstState.BLOCKS_FAILED if self.seen else BurstState.NOT_SEEN


class RetxReceiver:
    """The receive side: drops duplicates, restores the order, and says what is missing.

    ``long_range`` (this node's control bursts use the long-range opening) and
    ``peer_busy_until`` (:attr:`RetxSender.peer_busy_until` of this node) may be changed at
    any time; STATUS that go alone are then further apart.
    """

    def __init__(self, settings: RetxSettings) -> None:
        self._settings = settings
        self.long_range = False
        self.peer_busy_until = -math.inf
        self._latest: int | None = None
        self._heard_at = -math.inf
        # The number before the first one known, and when that one came.
        self._unknown_to: int | None = None
        self._known_since = -math.inf
        self._records: dict[int, _Record] = {}  # the last WINDOW_IDS numbers, complete or not
        self._open: dict[int, _Record] = {}  # those to list, in the order noticed
        self._next_sequence: int | None = None
        self._top_sequence: int | None = None
        self._held: dict[int, tuple[Packet, float]] = {}  # in the order of arrival
        # Sequence -> number of the burst it came in first, of the newest packets taken in.
        # It outlasts ``_records``: after a silence a burst from before it may be repeated.
        self._taken: dict[int, int] = {}
        self._due_at: float | None = None
        self._last_status_at = -math.inf
        self._reliable_at = -math.inf
        self._forgotten: list[tuple[int, int]] = []
        self._counts: Counter[str] = Counter()

    def on_burst(self, burst: ReceivedBurst, now: float) -> tuple[Packet, ...]:
        """Take one burst in; the packets to hand up now, in order."""

        if now > self._heard_at + SILENCE_LIFETIMES * self._settings.lifetime_s:
            self._forget_numbers()
        self._heard_at = now
        first = burst.original_burst_id is None
        late = burst.late and self._latest is not None and (
            _behind(self._latest, burst.burst_id) < WINDOW_IDS
        )
        if late:  # its number was noted as missing
            handed_up = []
            record = self._original(burst.burst_id, now)
            record.count = len(burst.blocks) if first else 0
        else:
            handed_up = self._reset() if self._is_from_a_restarted_peer(burst) else []
            self._advance_to(burst.burst_id, now)
            record = _Record(now, seen=True, count=len(burst.blocks) if first else 0)
            self._records[burst.burst_id] = record
        target = burst.burst_id
        numbers: Sequence[int] = range(len(burst.blocks))
        if not first:
            # Nothing is owed under the retransmission's own number.
            self._open.pop(burst.burst_id, None)
            target, numbers = burst.original_burst_id, burst.block_numbers
            record = self._original(target, now)
        packets: list[Packet] = []
        reliable = False
        for number, outcome in zip(numbers, burst.blocks, strict=True):
            reliable = reliable or (outcome.received and bool(outcome.packets))
            if number in record.received:
                self._counts["duplicate_blocks"] += 1
            elif outcome.received:
                record.received.add(number)
                self._forget(target, record, (number,))
                packets.extend(self._not_taken(outcome.packets, target))
                self._counts["recovered_blocks"] += not first
            else:
                record.reports = 0
                if outcome.soft_kept:
                    record.soft.add(number)
        if record.complete:
            self._open.pop(target, None)
        elif first:
            self._open[target] = record
        self._close_old(now)
        if reliable or not first:
            self._reliable_at = now
        if not burst.status_only:
            wanted = now <= self._reliable_at + self._settings.lifetime_s
            if reliable or (
                wanted and any(record.reports == 0 for record in self._open.values())
            ):
                self._want_status(now + STATUS_WAIT_S)
        handed_up += self._in_order(packets, now)
        return tuple(handed_up) + self.release(now)

    def release(self, now: float) -> tuple[Packet, ...]:
        """The packets whose wait for an earlier one is over, with those before them."""

        released: list[Packet] = []
        while self._held:
            sequence, (_, arrived_at) = next(iter(self._held.items()))
            if now < arrived_at + self._settings.reorder_hold_s:
                break
            released += self._skip_to(sequence)
        return tuple(released)

    def pending_status(self, now: float) -> Status | None:
        """The STATUS that waits to be sent, for a burst it can ride on; None if none does.

        It has to go alone at :meth:`status_due_at`.  Report it with
        :meth:`on_status_sent`.
        """

        if self._due_at is None or self._latest is None:
            return None
        self._close_old(now)
        latest = self._latest
        missing = sorted(self._open, key=lambda burst_id: _behind(latest, burst_id))
        unknown_to = None
        # Whatever the peer sent before that burst arrived, it has given up by now.
        if now <= self._known_since + self._settings.lifetime_s:
            unknown_to = self._unknown_to
        room = MAX_STATUS_ENTRIES - (unknown_to is not None)
        if len(missing) > room:
            room = MAX_STATUS_ENTRIES - 1
            left_out = [missing[room]] + ([] if unknown_to is None else [unknown_to])
            unknown_to = min(left_out, key=lambda burst_id: _behind(latest, burst_id))
        return Status(
            latest,
            tuple(
                StatusEntry(
                    burst_id,
                    self._open[burst_id].state,
                    frozenset(self._open[burst_id].received),
                )
                for burst_id in reversed(missing[:room])
            ),
            unknown_to,
        )

    def status_due_at(self) -> float | None:
        """When the pending STATUS goes in a burst of its own; None if none is pending."""

        if self._due_at is None:
            return None
        return max(self._due_at, self._next_status_at())

    def on_status_sent(self, status: Status, now: float) -> None:
        """``status`` went out.  What it lists goes into the next ones too, against its loss."""

        self._counts["status_sent"] += 1
        self._last_status_at = now
        self._due_at = None
        for entry in status.entries:
            if entry.burst_id in self._open:
                self._open[entry.burst_id].reports += 1
        if any(record.reports < STATUS_REPEATS for record in self._open.values()):
            self._want_status(now)  # but not before the interval is over

    def wake_at(self) -> float | None:
        """When :meth:`release` or a STATUS is due next, if nothing arrives before."""

        times = []
        if self._held:
            _, arrived_at = next(iter(self._held.values()))
            times.append(arrived_at + self._settings.reorder_hold_s)
        due_at = self.status_due_at()
        if due_at is not None:
            times.append(due_at)
        return min(times, default=None)

    def drain_forgotten(self) -> tuple[tuple[int, int], ...]:
        """(original burst, block) whose soft information is of no more use."""

        drained = tuple(self._forgotten)
        self._forgotten.clear()
        return drained

    def snapshot(self) -> dict[str, int]:
        """Counters, and what is kept now."""

        return {
            **self._counts,
            "known_bursts": len(self._records),
            "open_bursts": len(self._open),
            "held_packets": len(self._held),
        }

    # -- burst numbers

    def _is_from_a_restarted_peer(self, burst: ReceivedBurst) -> bool:
        if self._latest is not None:
            if not 0 < _behind(burst.burst_id, self._latest) < WINDOW_IDS:
                return True
        if burst.original_burst_id is not None or self._top_sequence is None:
            return False
        # The packets of a first transmission are newer than any before them.
        for outcome in burst.blocks:
            if outcome.received and outcome.packets:
                return self._sequence_ahead(outcome.packets[0].sequence, self._top_sequence) <= 0
        return False

    def _reset(self) -> list[Packet]:
        """Forget the peer.  What still waited is handed up: nothing earlier will come."""

        released: list[Packet] = []
        if self._held:
            released = self._skip_to(max(self._held, key=self._distance_from_next))
        self._forget_numbers()
        self._taken.clear()
        self._next_sequence = self._top_sequence = None
        self._counts["restarts"] += 1
        return released

    def _forget_numbers(self) -> None:
        """Start afresh with the next burst: what older numbers stood for no longer holds."""

        for burst_id in list(self._open):
            self._close(burst_id)
        self._records.clear()
        self._latest = self._due_at = None

    def _advance_to(self, burst_id: int, now: float) -> None:
        """Note the numbers skipped since the last burst, and drop those out of the window."""

        if self._latest is None:
            self._unknown_to = (burst_id - 1) % BURST_ID_MODULUS
            self._known_since = now
        else:
            for step in range(1, _behind(burst_id, self._latest) + 1):
                number = (self._latest + step) % BURST_ID_MODULUS
                void = (number - WINDOW_IDS) % BURST_ID_MODULUS
                self._records.pop(void, None)
                self._close(void)
                if number != burst_id:
                    self._records[number] = self._open[number] = _Record(now)
                    self._counts["missed_bursts"] += 1
        self._latest = burst_id

    def _not_taken(self, packets: Iterable[Packet], burst_id: int) -> list[Packet]:
        """Those that did not come before.  A restarted peer has the same sequences in other
        bursts."""

        new = []
        for packet in packets:
            if self._taken.pop(packet.sequence, None) == burst_id:
                self._counts["duplicate_packets"] += 1
            else:
                new.append(packet)
            self._taken[packet.sequence] = burst_id
        while len(self._taken) > MAX_HELD_PACKETS:
            del self._taken[next(iter(self._taken))]
        return new

    def _original(self, burst_id: int, now: float) -> _Record:
        """The record of a retransmission's original, which may be from before the first contact."""

        record = self._records.get(burst_id)
        if record is None:
            record = self._records[burst_id] = self._open[burst_id] = _Record(now)
        record.seen = True
        return record

    def _close_old(self, now: float) -> None:
        """Stop listing what the peer has given up: it sent the burst before we noticed it."""

        while self._open:
            burst_id, record = next(iter(self._open.items()))
            if now <= record.noticed_at + self._settings.lifetime_s:
                break
            self._close(burst_id)

    def _close(self, burst_id: int) -> None:
        record = self._open.pop(burst_id, None)
        if record is not None:
            self._forget(burst_id, record, tuple(record.soft))

    def _forget(self, burst_id: int, record: _Record, numbers: tuple[int, ...]) -> None:
        for number in numbers:
            if number in record.soft:
                record.soft.remove(number)
                self._forgotten.append((burst_id, number))

    # -- STATUS

    def _next_status_at(self) -> float:
        """The earliest time for another STATUS that goes alone."""

        last = self._last_status_at
        usual = last + (STATUS_INTERVAL_LONG_S if self.long_range else STATUS_INTERVAL_S)
        return max(usual, min(last + self._settings.lifetime_s, self.peer_busy_until))

    def _want_status(self, at: float) -> None:
        self._due_at = at if self._due_at is None else min(self._due_at, at)

    # -- order

    @staticmethod
    def _sequence_ahead(sequence: int, reference: int) -> int:
        """Signed distance in the 16-bit sequence space."""

        half = SEQUENCE_MODULUS // 2
        return (sequence - reference + half) % SEQUENCE_MODULUS - half

    def _distance_from_next(self, sequence: int) -> int:
        return (sequence - self._next_sequence) % SEQUENCE_MODULUS

    def _in_order(self, packets: Sequence[Packet], now: float) -> list[Packet]:
        """Hold what is ahead; the packets that can go up now."""

        ready: list[Packet] = []
        for packet in packets:
            sequence = packet.sequence
            if self._next_sequence is None:
                self._next_sequence = self._top_sequence = sequence
            if self._sequence_ahead(sequence, self._top_sequence) > 0:
                self._top_sequence = sequence
            if self._sequence_ahead(sequence, self._next_sequence) < 0:
                self._counts["late_packets"] += 1
                ready.append(packet)
                continue
            self._held[sequence] = (packet, now)
            ready += self._run()
            if len(self._held) > MAX_HELD_PACKETS:
                ready += self._skip_to(next(iter(self._held)))
        return ready

    def _run(self) -> list[Packet]:
        """The held packets that follow the last one handed up without a gap."""

        run: list[Packet] = []
        while self._next_sequence in self._held:
            run.append(self._held.pop(self._next_sequence)[0])
            self._next_sequence = (self._next_sequence + 1) % SEQUENCE_MODULUS
        return run

    def _skip_to(self, sequence: int) -> list[Packet]:
        """Everything held up to ``sequence`` and what follows it; the gaps are given up."""

        reach = self._distance_from_next(sequence)
        due = sorted(
            (held for held in self._held if self._distance_from_next(held) <= reach),
            key=self._distance_from_next,
        )
        self._counts["skipped_packets"] += reach + 1 - len(due)
        released = [self._held.pop(held)[0] for held in due]
        self._next_sequence = (sequence + 1) % SEQUENCE_MODULUS
        return released + self._run()


__all__ = [
    "AIRTIME_WINDOW_S",
    "MAX_BUFFERED_BURSTS",
    "MAX_HELD_PACKETS",
    "MAX_STATUS_ENTRIES",
    "STATUS_INTERVAL_LONG_S",
    "STATUS_INTERVAL_S",
    "STATUS_REPEATS",
    "STATUS_WAIT_S",
    "WINDOW_IDS",
    "BlockOutcome",
    "BurstState",
    "FirstTransmission",
    "GivenUp",
    "Packet",
    "ReceivedBurst",
    "Retransmission",
    "RetxReceiver",
    "RetxSender",
    "RetxSettings",
    "Status",
    "StatusEntry",
    "retransmission_entry",
]
