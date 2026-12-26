"""Per-burst receive events: the measurement output of ``node_app --events``.

Off by default.  When it is on, every preamble the receiver acquires becomes
one ``burst`` record that pairs what the receiver measured with what became
of the burst:

* where it was: the stream offset of its preamble (``off``, samples since the
  receive stream started), the device time of that sample (``dev_t``, from
  UHD ``rx_time``; None on transports without one), and the host clocks
  (``mono`` = ``time.monotonic()``, ``wall`` = ``time.time()``) when the
  receive thread handed the chunk holding the preamble to the decoder;
* what the preamble said: SNR (dB, the same value as the ``link_snr``
  events), complex noise variance per sample and mean ``|H|^2`` on the active
  carriers (both linear, received full scale 1.0);
* whether it clipped: the largest ``|I|`` or ``|Q|`` over the burst's samples
  (``peak``, full scale 1.0; over the fixed header when the header failed) and
  ``clip`` = ``peak >= CLIPPING_LEVEL`` (1900/2048, the level rx_app uses);
* how it decoded: the header (``hdr``), the payload (``pl``) and, for a
  decoded payload, what it carried (``kind``, ``mcs``, ``seq``, ``sf_ok``,
  ``sf_bad``, ``lost``, ``fcs``);
* for a decoded v5 burst, the two noise variances the decoder already
  measured (``nv_sig``: decision-directed on the decoded SIG; ``nv_dec``:
  the LTF pair with the decoder's FFT windows), so a jump in ``noise_var``
  can be told apart from a burst that really was hit.

The transmit side adds one ``sent`` line per burst the transport accepted
(sequence range, MCS, the MCS the aggregation wait sized it with, attempt),
stamped by the transmit worker in the child when the send returned, and one
``tx_dropped`` line per burst whose encode or send failed, so a measurement
can join each transmitted burst to the receiver's ``burst`` line exactly.

The field order of a record is :data:`BURST_FIELDS`; the JSON lines written by
:class:`EventLogWriter` are documented in ``docs/07-reference.md`` section 7.11
and versioned by :data:`EVENTS_SCHEMA_VERSION`.

Two halves: :class:`BurstEventRecorder` runs in the engine child, next to the
receiver (the decoder and :class:`~.link.MessageReceiver` call it), and
:class:`EventLogWriter` runs in the parent and writes the file.  Records cross
the process boundary in batches of plain tuples, numbered so that a batch
the event queue dropped is recorded as a ``gap`` line, never silently lost.
"""

from __future__ import annotations

import json
import math
import threading
import time
from bisect import bisect_right
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Sequence
from numbers import Real
from typing import Any, NamedTuple

from .line_writer import BackgroundLineWriter

#: Version of the JSON-lines format; a consumer checks it in the ``start`` line.
EVENTS_SCHEMA_VERSION = 1
EVENTS_SCHEMA = "ofdm-message-link/events"

#: Same threshold as ``rx_app.CLIPPING_LEVEL`` (a 12-bit ADC's 1900 of 2048).
CLIPPING_LEVEL = 1900.0 / 2048.0

#: Default lock timeout: no header decoded from the peer for this much stream
#: time is a lost lock.  An idle peer still sends a control burst about every
#: 0.5 s, so 1 s does not call an idle link unlocked.
DEFAULT_LOCK_TIMEOUT_S = 1.0

# Records waiting for their outcome; more than this means the outcomes stopped
# coming (should not happen) and the oldest is written as it stands.
_MAX_OPEN = 2048
# Stream-offset tolerance when a decoded burst names its start: the decoder
# may report it a few samples off the acquired preamble start.
_MATCH_TOLERANCE = 400
# Feeds remembered for the host clocks of a long burst, which is found some feeds later.
_FEEDS_KEPT = 256

#: ``hdr``: ``ok`` (CRC-checked header), ``fail`` (header decode failed),
#: ``invalid`` (acquired, no usable header for another reason).
HEADER_OUTCOMES = ("ok", "fail", "invalid")
#: ``pl``: ``ok``, ``fcs_fail`` (v5 PSDU whose FCS failed; its CRC-valid
#: subframes were still delivered), ``fail`` (no payload), ``abandoned``
#: (overload protection gave up on it), ``dropped`` (overload protection never
#: decoded it), None (header not ok, so no payload attempt).
PAYLOAD_OUTCOMES = ("ok", "fcs_fail", "fail", "abandoned", "dropped", None)
#: ``kind`` of a decoded payload: ``data`` (at least one of our DATA frames),
#: ``control`` (control frames only), ``own`` (this node's own transmitter,
#: dropped), ``foreign`` (CRC-valid frames that are not ours), ``retx`` (a
#: retransmission), ``other``.
KINDS = ("data", "control", "own", "foreign", "retx", "other", None)


class BurstEvent(NamedTuple):
    """One acquired preamble and everything known about its burst."""

    off: int
    dev_t: float | None
    mono: float
    wall: float
    snr_db: float | None
    noise_var: float | None
    signal_power: float | None
    peak: float | None
    clip: bool | None
    hdr: str
    pl: str | None
    kind: str | None
    mcs: int | None
    seq: int | None
    sf_ok: int | None
    sf_bad: int | None
    lost: int | None
    fcs: bool | None
    nv_sig: float | None = None
    nv_dec: float | None = None
    # A decoded v6 burst's further fields by name (:data:`V6_FIELDS`), else None.
    v6: dict[str, Any] | None = None


#: The fields every ``burst`` line has.
BURST_FIELDS = BurstEvent._fields[:-1]
#: The fields a ``burst`` line has as well when the burst was a decoded one of the
#: new format (one with the long opening whose header failed has the first two):
#: ``fmt`` (``"v6"``), ``pre`` (opening: ``short`` or ``long``), ``bid`` (burst number,
#: 0-1023), ``try`` (1: first transmission), ``orig_bid`` (of a retransmission),
#: ``blk_n``, ``blk_ok``, ``blk_comb`` (blocks sent, decoded, and decoded only by combining),
#: ``mid`` (data symbols between midambles) and ``sinr_db`` (SNR over the whole burst, on
#: the scale of ``snr_db``).  One with reliable packets also has ``rel``: their sequences,
#: ``[[first, count], ...]``.  With ``link.retx`` the ``sent`` lines have ``bid``, ``try``,
#: ``orig_bid``, ``rel`` and ``status`` too, so a packet's first transmission, the one that arrived and
#: those that never did can be told apart afterwards.
V6_FIELDS = ("fmt", "pre", "bid", "try", "orig_bid", "blk_n", "blk_ok", "blk_comb", "mid",
             "sinr_db")


class _Open:
    """A record still waiting for an outcome (mutable, child side only)."""

    __slots__ = ("off", "mono", "wall", "snr_db", "noise_var", "signal_power", "peak",
                 "hdr", "pl", "link", "noise", "v6", "pending_payload")

    def __init__(self, off: int, mono: float, wall: float, snr_db, noise_var,
                 signal_power) -> None:
        self.off = off
        self.mono = mono
        self.wall = wall
        self.snr_db = snr_db
        self.noise_var = noise_var
        self.signal_power = signal_power
        self.peak: float | None = None
        self.hdr = "invalid"
        self.pl: str | None = None
        self.link: tuple | None = None
        self.noise: tuple = (None, None)
        self.v6: dict[str, Any] | None = None
        self.pending_payload = False


def _payload_outcome(failure, has_burst: bool) -> str:
    if failure is None:
        return "ok"
    if getattr(failure, "abandoned", False):
        return "abandoned"
    if has_burst:
        return "fcs_fail"
    return "fail"


class BurstEventRecorder:
    """Child-side observer that pairs each preamble with its burst's outcome.

    The streaming decoder calls :meth:`acquired`, :meth:`header_ok`,
    :meth:`header_failed`, :meth:`peak`, :meth:`segment` and :meth:`payload`
    in stream order, and :meth:`long_burst` for the long openings, which come later
    than the short ones around them; :class:`~.link.MessageReceiver` calls :meth:`on_feed`,
    :meth:`link` and :meth:`dropped`.  :meth:`drain` returns the finished
    records, the lock transitions and the new device-time anchors.  All calls
    come from the receive thread; nothing here blocks or raises into it.
    """

    def __init__(self, sample_rate: float, *, lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time) -> None:
        if not sample_rate > 0.0:
            raise ValueError("sample_rate must be positive")
        if not lock_timeout_s > 0.0:
            raise ValueError("lock_timeout_s must be positive")
        self.sample_rate = float(sample_rate)
        self.lock_timeout_samples = int(round(lock_timeout_s * self.sample_rate))
        self._clock = clock
        self._wall = wall_clock
        self._open: OrderedDict[int, _Open] = OrderedDict()
        self._current: _Open | None = None
        self._segments: deque[int] = deque()
        self._done: list[_Open] = []
        self._feed_mono = clock()
        self._feed_wall = wall_clock()
        self._feeds: deque[tuple[int, float, float]] = deque(maxlen=_FEEDS_KEPT)
        self._stream_end = 0
        # Lock: offset of the last header from the peer, and the state.
        self._last_peer_off: int | None = None
        self._last_peer_dev: float | None = None
        self._locked: bool | None = None
        self._lock_events: list[tuple] = []
        self.records = 0
        self.evicted = 0
        self.unmatched_links = 0

    # ---------------------------------------------------- receiver side

    def on_feed(self, stream_offset: int, sample_count: int) -> None:
        """A chunk of ``sample_count`` samples starting at ``stream_offset`` is being fed."""

        self._feed_mono = self._clock()
        self._feed_wall = self._wall()
        self._feeds.append((int(stream_offset), self._feed_mono, self._feed_wall))
        self._stream_end = int(stream_offset) + int(sample_count)

    def link(self, burst_start: int | None, kind: str, mcs: int | None, seq: int | None,
             sf_ok: int | None, sf_bad: int | None, lost: int | None,
             fcs: bool | None, *, nv_sig: float | None = None,
             nv_dec: float | None = None, v6: dict[str, Any] | None = None) -> None:
        """What a decoded burst carried (from :meth:`MessageReceiver._accept`).

        ``nv_sig`` and ``nv_dec`` are the decoder's SIG and LTF noise
        variances (``BurstDiagnostics.header_noise_variance`` and
        ``ltf_noise_variance``), None when the burst has none.  ``v6`` holds
        the :data:`V6_FIELDS` of a burst of the new format.
        """

        record = self._find(burst_start)
        if record is None:
            self.unmatched_links += 1
            return
        record.link = (kind, mcs, seq, sf_ok, sf_bad, lost, fcs)
        record.noise = (nv_sig, nv_dec)
        record.v6 = v6
        self._finish(record)

    def dropped(self, count: int) -> None:
        """Overload protection dropped the last ``count`` segments undecoded."""

        for _ in range(min(count, len(self._segments))):
            record = self._open.get(self._segments.pop())
            if record is not None:
                record.pl = "dropped"
                self._finish(record)

    # ---------------------------------------------------- decoder side

    def acquired(self, start: int, snr_db: float | None, noise_var: float | None,
                 signal_power: float | None) -> None:
        # A new preamble: the previous one can no longer be re-acquired, so a
        # failed header there is final.
        previous = self._current
        if previous is not None and previous.hdr != "ok" and not previous.pending_payload:
            self._finish(previous)
        record = _Open(int(start), self._feed_mono, self._feed_wall, snr_db, noise_var,
                       signal_power)
        self._add(record)
        self._current = record

    def _add(self, record: _Open) -> None:
        self._open[record.off] = record
        self.records += 1
        while len(self._open) > _MAX_OPEN:
            _, oldest = self._open.popitem(last=False)
            self.evicted += 1
            self._done.append(oldest)

    def long_burst(self, start: int, snr_db: float | None, noise_var: float | None,
                   signal_power: float | None, *, header_ok: bool,
                   peak: float | None) -> None:
        """A long opening whose fate is known: with ``header_ok`` its payload comes next."""

        mono, wall = self._feed_mono, self._feed_wall
        for offset, feed_mono, feed_wall in reversed(self._feeds):
            if offset <= start:
                mono, wall = feed_mono, feed_wall
                break
        record = _Open(int(start), mono, wall, snr_db, noise_var, signal_power)
        record.peak = peak
        record.v6 = {"fmt": "v6", "pre": "long"}
        later = [off for off in self._open if off > record.off]
        self._add(record)
        for off in later:  # the open records stay in stream order
            self._open.move_to_end(off)
        if header_ok:
            record.hdr = "ok"
            record.pending_payload = True
            self._segments.append(record.off)
        else:
            record.hdr = "fail"
            self._finish(record)

    def header_ok(self) -> None:
        record = self._current
        if record is not None:
            record.hdr = "ok"
            record.pending_payload = True

    def header_failed(self, reason: str, peak: float | None) -> None:
        record = self._current
        if record is not None and record.hdr != "ok":
            record.hdr = reason
            if peak is not None:
                record.peak = peak if record.peak is None else max(record.peak, peak)

    def peak(self, value: float | None) -> None:
        record = self._current
        if record is not None and value is not None:
            record.peak = value

    def segment(self, stream_offset: int, peak: float | None) -> None:
        record = self._current
        if record is None:
            return
        record.peak = peak
        self._segments.append(record.off)

    def payload(self, failure, has_burst: bool) -> None:
        if self._segments:
            record = self._open.get(self._segments.popleft())
        else:
            record = self._current
        if record is None:
            return
        record.pl = _payload_outcome(failure, has_burst)
        record.pending_payload = False
        if not has_burst:
            self._finish(record)
        # With a burst, link() finishes it once the receiver has unpacked it.

    # ---------------------------------------------------- output

    def _find(self, burst_start: int | None) -> _Open | None:
        if burst_start is None:
            return None
        best = None
        for off in reversed(self._open):
            if off > burst_start + _MATCH_TOLERANCE:
                continue
            if off < burst_start - _MATCH_TOLERANCE:
                break
            if best is None or abs(off - burst_start) < abs(best - burst_start):
                best = off
        return None if best is None else self._open[best]

    def _finish(self, record: _Open) -> None:
        if self._open.pop(record.off, None) is None:
            return
        if self._current is record:
            self._current = None
        self._done.append(record)

    def _device_time(self, off: int, anchors: Sequence[tuple[int, float]],
                     offsets: list[int]) -> float | None:
        """Device time of stream offset ``off`` from the last anchor at or before it."""

        i = bisect_right(offsets, off) - 1
        if i < 0:
            return None
        a_off, a_sec = anchors[i]
        return a_sec + (off - a_off) / self.sample_rate

    def _offset_at(self, seconds: float, anchors: Sequence[tuple[int, float]]) -> int | None:
        """Stream offset of device time ``seconds``; in a gap, the first sample after it."""

        for i in range(len(anchors) - 1, -1, -1):
            a_off, a_sec = anchors[i]
            if a_sec <= seconds:
                off = a_off + int(round((seconds - a_sec) * self.sample_rate))
                if i + 1 < len(anchors):
                    off = min(off, anchors[i + 1][0])
                return off
        return None

    def _timed_out(self, off: int, dev_t: float | None) -> bool:
        """Whether more than the timeout passed between the last peer header and ``off``.

        Counted on the device clock when both ends have a device time, so the
        samples a receive overflow lost count too; on the stream offsets
        otherwise (no ``rx_time``: udp, Pluto), where nothing is ever lost.
        """

        if dev_t is not None and self._last_peer_dev is not None:
            elapsed = int(round((dev_t - self._last_peer_dev) * self.sample_rate))
        else:
            elapsed = off - self._last_peer_off
        return elapsed > self.lock_timeout_samples

    def _lose(self, anchors: Sequence[tuple[int, float]], offsets: list[int],
              mono: float, wall: float) -> None:
        when_dev = None
        when = None
        if self._last_peer_dev is not None and anchors:
            when_dev = self._last_peer_dev + self.lock_timeout_samples / self.sample_rate
            when = self._offset_at(when_dev, anchors)
        if when is None:
            when = self._last_peer_off + self.lock_timeout_samples
            when_dev = self._device_time(when, anchors, offsets) if anchors else None
        self._lock_events.append(("lost", when, mono, wall, when_dev))
        self._locked = False

    def _peer_header_pending(self, anchors: Sequence[tuple[int, float]],
                             offsets: list[int]) -> bool:
        """Whether a header that would still hold the lock is waiting for its payload.

        A burst whose header decoded but whose outcome has not come back (a pool
        decode, or samples still arriving) may be the peer's; until it finishes,
        the stream end alone cannot say the peer went quiet.  Only headers within
        the timeout of the last peer header count, and only while the stream is
        less than one timeout past them, so a result that never comes cannot hold
        a lost lock back for long.
        """

        for off in reversed(self._open):
            if off <= self._last_peer_off:
                break
            if self._open[off].hdr != "ok":
                continue
            if self._stream_end - off > self.lock_timeout_samples:
                continue
            dev_t = self._device_time(off, anchors, offsets) if anchors else None
            if not self._timed_out(off, dev_t):
                return True
        return False

    def _note_lock(self, record: _Open, dev_t: float | None,
                   anchors: Sequence[tuple[int, float]], offsets: list[int]) -> None:
        if record.hdr != "ok":
            return
        kind = None if record.link is None else record.link[0]
        if kind == "own":
            return
        newer = self._last_peer_off is None or record.off > self._last_peer_off
        # A header from the peer after a silence longer than the timeout that
        # no drain saw (a receive overflow can lose it inside one chunk).
        if self._locked is True and newer and self._timed_out(record.off, dev_t):
            self._lose(anchors, offsets, record.mono, record.wall)
        if self._locked is not True:
            self._lock_events.append(("acquired", record.off, record.mono, record.wall, dev_t))
            self._locked = True
        if newer:
            self._last_peer_off = record.off
            self._last_peer_dev = dev_t

    def drain(self, anchors: Sequence[tuple[int, float]] = ()) -> tuple[
            list[BurstEvent], list[tuple]]:
        """Finished records (stream order) and lock transitions since the last call.

        ``anchors`` are the receive stream's device-time anchors, ``(offset,
        seconds)`` sorted by offset (UHD ``rx_time`` tags); a record gets the
        device time of its offset from the last anchor at or before it.  A
        lock transition is ``(state, off, mono, wall, dev_t)``; the lock
        timeout runs on device time when there is one (see :meth:`_timed_out`),
        and the stream end does not call a lock lost while a header from inside
        the timeout still waits for its payload (see :meth:`_peer_header_pending`).
        """

        done, self._done = self._done, []
        done.sort(key=lambda record: record.off)
        offsets = [anchor[0] for anchor in anchors]
        events = []
        for record in done:
            dev_t = self._device_time(record.off, anchors, offsets) if anchors else None
            self._note_lock(record, dev_t, anchors, offsets)
            peak = record.peak
            link = record.link or (None,) * 7
            events.append(BurstEvent(
                record.off, dev_t, record.mono, record.wall, record.snr_db, record.noise_var,
                record.signal_power, peak, None if peak is None else peak >= CLIPPING_LEVEL,
                record.hdr, record.pl, *link, *record.noise, record.v6,
            ))
        if self._locked is True and self._last_peer_off is not None:
            end_dev = (self._device_time(self._stream_end, anchors, offsets)
                       if anchors else None)
            if (self._timed_out(self._stream_end, end_dev)
                    and not self._peer_header_pending(anchors, offsets)):
                self._lose(anchors, offsets, self._feed_mono, self._feed_wall)
        locks, self._lock_events = self._lock_events, []
        return events, locks

    def flush(self) -> None:
        """Make every open record final as it stands (end of the run)."""

        for record in list(self._open.values()):
            self._finish(record)


def _round(value: Any, digits: int) -> Any:
    return round(value, digits) if isinstance(value, float) else value


def _significant(value: Any, digits: int) -> float | None:
    """A real ``value`` (numpy's too) to ``digits`` significant digits, a short JSON number.

    Anything else, and a value that is not finite (no JSON number for it), is None.
    """

    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    value = float(value)
    return float(f"{value:.{digits}g}") if math.isfinite(value) else None


class EventLogWriter:
    """Parent-side JSON-lines writer for ``node_app --events``.

    Chain :meth:`on_event` behind the node's event listener and call
    :meth:`status` with each stats line.  Besides the receive events it writes
    one ``sent`` line per burst the node's transmitter had accepted and one
    ``tx_dropped`` line per burst it dropped; both carry the child's clocks.
    Thread-safe.  The lines are written, in order, by a thread of its own
    (:class:`~.line_writer.BackgroundLineWriter`, flushed whenever it has
    nothing more to write), so a write that blocks on a slow disk holds up
    neither the event pump nor the parent's control loop; :meth:`stop` writes
    what is still queued and closes the file.  ``counts`` counts the lines
    queued; ``write_errors`` includes the writer thread's failures (and any
    line it had to drop).
    A failing write is counted (``write_errors``) and never raised into the
    caller, so a full disk cannot stop the radio.
    """

    def __init__(self, path: str, *, node_id: int, sample_rate: float,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self.path = str(path)
        self.node_id = int(node_id)
        self.sample_rate = float(sample_rate)
        self._clock = clock
        self._wall = wall_clock
        self._lock = threading.Lock()
        self._file = BackgroundLineWriter(
            open(self.path, "a", encoding="utf-8"),  # noqa: SIM115 - closed by stop()
            name="events-writer", close_file=True, on_error=self._writer_failed,
        )
        self._next_batch: int | None = None
        self._radio_written = False
        self._readback_written = False
        self._last_radio: dict[str, Any] = {}
        self._last_counters: dict[str, float] = {}
        self.counts: dict[str, int] = {}
        self.write_errors = 0
        self.lost_batches = 0

    # ------------------------------------------------------------ writing

    def _writer_failed(self, _error: BaseException) -> None:
        self.write_errors += 1

    def _write(self, kind: str, fields: dict[str, Any], *, mono: float | None = None,
               wall: float | None = None) -> None:
        line = {"k": kind, "node": self.node_id,
                "mono": round(self._clock() if mono is None else mono, 6),
                "wall": round(self._wall() if wall is None else wall, 6)}
        line.update(fields)
        try:
            text = json.dumps(line, separators=(",", ":"), default=str)
            with self._lock:
                if self._file.closed:
                    return
                self._file.write(text + "\n")
            self.counts[kind] = self.counts.get(kind, 0) + 1
        except Exception:
            self.write_errors += 1

    def start(self, meta: dict[str, Any]) -> None:
        self._write("start", {"schema": EVENTS_SCHEMA, "version": EVENTS_SCHEMA_VERSION,
                              "sample_rate": self.sample_rate, "burst_fields": list(BURST_FIELDS), "v6_fields": list(V6_FIELDS),
                              **meta})

    def stop(self, extra: dict[str, Any] | None = None) -> None:
        # Every line so far written (bounded), so write_errors is complete;
        # ``counts`` counts the lines queued.
        self._file.drain()
        self._write("stop", {"counts": dict(self.counts), "lost_batches": self.lost_batches,
                             "write_errors": self.write_errors, **(extra or {})})
        with self._lock:
            if not self._file.closed:
                self._file.close()

    # ------------------------------------------------------------ events

    def on_event(self, kind: str, value: Any) -> None:
        """One engine event (the listener of :class:`~.node_engine.ProcessNodeWorker`)."""

        try:
            if kind == "bursts":
                self._bursts(value)
            elif kind == "sent":
                self._sent(value)
            elif kind == "tx_dropped":
                fields = dict(value)
                mono, wall = fields.pop("mono", None), fields.pop("wall", None)
                self._write("tx_dropped", fields, mono=mono, wall=wall)
            elif kind == "gain":
                self._write("gain", {key: value.get(key) for key in (
                    "dir", "db", "readback", "old_db", "source", "off_before", "off_after")},
                            mono=value.get("t"))
            elif kind == "mark":
                self._write("mark", {"text": value.get("text")}, mono=value.get("t"))
            elif kind == "tx_lead":
                self._write("tx_lead", {"old_s": value.get("old_s"), "new_s": value.get("new_s"),
                                        "source": value.get("source")},
                            mono=value.get("t"))
            elif kind == "failed":
                self._write("failed", {"text": str(value)})
            elif kind == "stats" and not self._readback_written:
                self._readback(value)
        except Exception:
            self.write_errors += 1

    def _sent(self, record: Any) -> None:
        """One burst the transport accepted (a :class:`~.tx_app.SentRecord`).

        Written only when the child stamped it (``mono`` is set: the
        transmit worker runs with ``events``), with that time: the moment the
        transport accepted the burst, not when the record reached here.
        """

        mono = getattr(record, "mono", None)
        if mono is None:
            return
        control_only = bool(record.control_only)
        self._write("sent", {
            "n": record.n,
            "first_sequence": None if control_only else record.first_sequence,
            "subframes": record.subframe_count,
            "control_subframes": record.control_subframes,
            "control_sequence": record.control_sequence,
            "mcs": record.mcs_index,
            "planned_mcs": record.planned_mcs,
            "sample_count": record.sample_count,
            "control_only": control_only,
            "standalone": bool(record.standalone),
            "attempt": record.attempt,
            **(record.retx or {}),
        }, mono=mono, wall=record.wall)

    def _readback(self, stats: dict[str, Any]) -> None:
        """The device's own report of its settings (UHD readback), once, when it first appears."""

        readback = {}
        for direction in ("tx", "rx"):
            transport = (stats.get(direction) or {}).get("transport") or {}
            if isinstance(transport.get("readback"), dict):
                readback[direction] = transport["readback"]
        if readback:
            self._write("readback", readback)
            self._readback_written = True

    def _bursts(self, batch: dict[str, Any]) -> None:
        seq = int(batch["seq"])
        if self._next_batch is not None and seq != self._next_batch:
            missing = (seq - self._next_batch) % (1 << 31)
            self.lost_batches += missing
            self._write("gap", {"lost_batches": missing, "next_seq": seq})
        self._next_batch = seq + 1
        for off, dev_t in batch.get("anchors", ()):
            self._write("rx_time", {"off": off, "dev_t": dev_t})
        for off, dev_t, lost in batch.get("overflows", ()):
            self._write("overflow", {"source": "rx_time", "off": off, "dev_t": dev_t,
                                     "lost": lost})
        for row in batch.get("events", ()):
            *common, v6 = row
            fields = dict(zip(BURST_FIELDS, common, strict=True))
            mono, wall = fields.pop("mono"), fields.pop("wall")
            for key in ("snr_db", "peak"):
                fields[key] = _round(fields[key], 3)
            # 4 digits (within 0.005 dB) keep the two new fields to ~38 bytes a line.
            for key in ("nv_sig", "nv_dec"):
                fields[key] = _significant(fields[key], 4)
            if fields["dev_t"] is not None:
                fields["dev_t"] = round(fields["dev_t"], 9)
            fields.update(v6 or {})
            self._write("burst", fields, mono=mono, wall=wall)
        for state, off, mono, wall, *rest in batch.get("locks", ()):
            dev_t = rest[0] if rest else None
            self._write("lock", {"state": state, "off": off,
                                 "stream_t": round(off / self.sample_rate, 6),
                                 "dev_t": None if dev_t is None else round(dev_t, 9)},
                        mono=mono, wall=wall)

    def status(self, line: dict[str, Any] | None) -> None:
        """One node_app stats line: counters, and ``radio`` / ``freq`` / ``overflow`` changes."""

        if line is None:
            return
        tx, rx = line.get("tx") or {}, line.get("rx") or {}
        tx_transport = tx.get("transport") or {}
        rx_transport = rx.get("transport") or {}
        radio = {
            "tx_freq_hz": tx_transport.get("center_frequency_hz"),
            "rx_freq_hz": rx_transport.get("center_frequency_hz"),
            "tx_gain_db": tx_transport.get("tx_gain_db", tx_transport.get("gain_db")),
            "rx_gain_db": rx_transport.get("rx_gain_db"),
            "tx_bandwidth_hz": tx.get("bandwidth_hz"),
            "rx_bandwidth_hz": rx.get("bandwidth_hz"),
        }
        if not self._radio_written:
            self._write("radio", radio)
            self._radio_written = True
        else:
            changed = {key: value for key, value in radio.items()
                       if key.endswith("freq_hz") and value != self._last_radio.get(key)}
            if changed:
                self._write("freq", changed)
        self._last_radio = radio
        faults = rx_transport.get("uhd_faults") or {}
        counters = {
            "uhd_rx_overflow": faults.get("rx_overflow"),
            "chunks_dropped_overflow": rx_transport.get("chunks_dropped_overflow"),
            "rx_overflow_events": rx_transport.get("rx_overflow_events"),
        }
        for name, value in counters.items():
            if not isinstance(value, (int, float)):
                continue
            before = self._last_counters.get(name)
            if before is not None and value > before:
                self._write("overflow", {"source": "counter", "counter": name,
                                         "delta": value - before, "total": value})
            self._last_counters[name] = value
        self._write("status", {
            "elapsed_s": line.get("elapsed_s"),
            "tx": {key: tx.get(key) for key in ("bursts", "control_bursts", "subframes",
                                                "payload_bytes", "active_mcs")},
            "rx": {
                "decoder": rx.get("decoder"),
                "receiver": rx.get("receiver"),
                "rx_samples_lost": rx_transport.get("rx_samples_lost"),
                "rx_time_discontinuities": rx_transport.get("rx_time_discontinuities"),
                "uhd_faults": faults or None,
                "chunks_dropped_overflow": rx_transport.get("chunks_dropped_overflow"),
                "queue_full_backpressure_events": rx_transport.get(
                    "queue_full_backpressure_events"),
                "decode_failure": rx.get("decode_failure"),
            },
            "la": {key: (line.get("la") or {}).get(key) for key in ("mode", "mcs_index")},
            "dropped_events": line.get("dropped_events"),
            "lost_batches": self.lost_batches,
        }, mono=line.get("monotonic_s"), wall=line.get("wall_time"))


class BurstEventTap:
    """The engine child's receive observer when ``--events`` is on.

    It forwards every call to the node's own observer (the link controller)
    first, then drains the recorder and puts one numbered ``bursts`` batch on
    the event queue.  ``source`` is a callable returning the live receive
    transport, whose ``time_anchors()`` (UHD only) gives device time.
    """

    def __init__(self, inner, recorder: BurstEventRecorder, put: Callable[[str, Any], None],
                 source: Callable[[], Any]) -> None:
        self._inner = inner
        self._recorder = recorder
        self._put = put
        self._source = source
        self._seq = 0
        self._anchors_seen = 0
        self._anchors: list[tuple[int, float]] = []
        # The receive thread emits after every feed; the final flush comes from
        # the engine's control thread at detach.
        self._lock = threading.Lock()
        self.errors = 0

    def on_receive(self, now: float, **kwargs) -> None:
        if self._inner is not None:
            self._inner.on_receive(now, **kwargs)
        self.emit()

    def emit(self, *, final: bool = False) -> None:
        with self._lock:
            self._emit(final)

    def _emit(self, final: bool) -> None:
        try:
            new_anchors, overflows = self._new_anchors()
            if final:
                self._recorder.flush()
            events, locks = self._recorder.drain(self._anchors)
            if not (events or locks or new_anchors or overflows):
                return
            self._put("bursts", {"seq": self._seq, "events": [tuple(e) for e in events],
                                 "locks": locks, "anchors": new_anchors,
                                 "overflows": overflows})
            self._seq += 1
        except Exception:  # never raised into the receive thread
            self.errors += 1

    def _new_anchors(self) -> tuple[list[tuple[int, float]], list[tuple]]:
        source = self._source()
        reader = getattr(source, "time_anchors", None)
        if reader is None:
            return [], []
        total, anchors = reader()
        fresh = min(total - self._anchors_seen, len(anchors))
        self._anchors_seen = total
        if fresh <= 0:
            return [], []
        new = list(anchors[-fresh:])
        for off, seconds, _lost in new:
            self._anchors.append((off, seconds))
        del self._anchors[:-64]
        self._anchors.sort()
        return ([(off, seconds) for off, seconds, _ in new],
                [(off, seconds, lost) for off, seconds, lost in new if lost > 0])


def read_events(path: str, kinds: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Lines of an events file (a torn last line is skipped), optionally only ``kinds``."""

    wanted = None if kinds is None else set(kinds)
    rows = []
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    for i, text in enumerate(lines):
        if not text.strip():
            continue
        try:
            row = json.loads(text)
        except json.JSONDecodeError:
            if i == len(lines) - 1:
                break
            raise
        if wanted is None or row.get("k") in wanted:
            rows.append(row)
    return rows


__all__ = [
    "BURST_FIELDS",
    "V6_FIELDS",
    "CLIPPING_LEVEL",
    "DEFAULT_LOCK_TIMEOUT_S",
    "EVENTS_SCHEMA",
    "EVENTS_SCHEMA_VERSION",
    "BurstEvent",
    "BurstEventRecorder",
    "BurstEventTap",
    "EventLogWriter",
    "read_events",
]
