"""The long-range opening's preamble: waveform and detector (SPEC v6.1 2.3).

The preamble is one 64-sample symbol sent 13 times without guards, each time
with the sign of a reversed Barker-13 code::

    + - + - + + - - + + + + +      832 samples, 83.2 us at 10 MS/s

The symbol carries a Zadoff-Chu sequence on the 52 active carriers, at the
power of a training symbol.

Detection, at every sample offset (:func:`scan`):

1. The energies of 13 correlations with the symbol, 64 samples apart, are added
   and compared with the energy of those 832 samples.  Nothing coherent is
   assumed between segments, so the carrier offset does not matter yet.
2. Where that passes, the signs are taken off the 13 correlations and their sum
   is maximised over +-0.2 turns per segment (+-31 kHz).  The share of the
   window's energy it holds is the metric.  A short preamble passes stage 1 and
   fails here.

The metric is also over the threshold at offsets around the true one, so a
candidate is the largest metric within +-832 samples, never the first.

:class:`LongSync` does this over a stream in chunks of any size, with the same
result for every chunking, and :class:`LongSyncWorker` runs it on a thread of its
own: the native scan holds no GIL.  Headers are not decoded here.

**Missing samples.**  Offsets are absolute.  A chunk that does not start where the
last one ended marks a gap: no window spans it, preambles complete before it are
still found, and one that the gap cut is lost.  Its pieces can give a candidate at a
wrong start, which no header follows.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray

from . import native_backend

SEGMENT_SAMPLES = 64
SEGMENT_COUNT = 13
LONG_PREAMBLE_SAMPLES = SEGMENT_SAMPLES * SEGMENT_COUNT
#: Signed carriers of the base symbol, low to high: those of a training symbol.
ACTIVE_CARRIERS = np.array([k for k in range(-26, 27) if k])
COVER = np.array([1, -1, 1, -1, 1, 1, -1, -1, 1, 1, 1, 1, 1], dtype=np.float32)
_ZC_LENGTH = 53
_ZC_ROOT = 6
_ZC_DROPPED = 26  # its middle value, which would fall on DC
# Offsets judged by one call of the scan: the correlations of 20 of its FFTs (449
# each) less the 12 x 64 that the last offset still needs.
HOP_OFFSETS = 20 * 449 - (LONG_PREAMBLE_SAMPLES - SEGMENT_SAMPLES)
_HOP_SAMPLES = HOP_OFFSETS + LONG_PREAMBLE_SAMPLES - 1

for _table in (ACTIVE_CARRIERS, COVER):
    _table.setflags(write=False)


@dataclass(frozen=True, slots=True)
class LongSyncConfig:
    """Thresholds of the two stages (SPEC v6.1 2.3).

    ``first_threshold`` is on 832 x (summed energy) / (window energy), whose mean
    in white noise is 13; 37.8 passes about ten offsets a second.
    ``second_threshold`` is on the coherent share of the window's energy, 1 for a
    clean preamble.  Windows of less mean power than ``minimum_power`` (full scale
    1.0) are skipped: exact zeros next to a burst hold only rounding.
    """

    first_threshold: float = 37.8
    second_threshold: float = 0.04
    minimum_power: float = 1e-10


@dataclass(frozen=True, slots=True)
class LongCandidate:
    """One detected long preamble.

    ``start`` is its first sample, ``cfo`` the carrier offset in 64-point
    subcarrier spacings (156.25 kHz at 10 MS/s) and ``metric`` the second stage's.
    The properties are the names :class:`~.sync_v5.V5Acquisition` uses, so code
    that corrects a frequency offset or rebases a start takes either.
    """

    start: int
    cfo: float
    metric: float
    kind: str = "long"

    @property
    def stf_start(self) -> int:
        return self.start

    @property
    def preamble_start(self) -> int:
        return self.start

    @property
    def normalized_cfo(self) -> float:
        return self.cfo

    @property
    def confidence(self) -> float:
        return self.metric


@dataclass(frozen=True, slots=True)
class LongScan:
    """What :func:`scan` found: candidates by offset, not yet thinned out.

    ``first_stage`` counts the offsets that passed stage 1 and ``rejected`` is
    the largest metric that failed stage 2: how near the rest came.
    """

    hits: tuple[LongCandidate, ...]
    first_stage: int
    rejected: float


@lru_cache(maxsize=1)
def base_symbol() -> NDArray[np.complex128]:
    """One segment, unsigned."""

    n = np.arange(_ZC_LENGTH)
    sequence = np.delete(np.exp(-1j * np.pi * _ZC_ROOT * n * (n + 1) / _ZC_LENGTH), _ZC_DROPPED)
    grid = np.zeros(SEGMENT_SAMPLES, dtype=np.complex128)
    grid[ACTIVE_CARRIERS % SEGMENT_SAMPLES] = sequence
    symbol = np.fft.ifft(grid, norm="ortho")
    symbol.setflags(write=False)
    return symbol


@lru_cache(maxsize=1)
def long_preamble() -> NDArray[np.complex64]:
    """The 832 samples of the preamble; mean power 52/64, as every training symbol."""

    preamble = np.kron(COVER, base_symbol()).astype(np.complex64)
    preamble.setflags(write=False)
    return preamble


def scan(samples: NDArray[np.complex64], config: LongSyncConfig) -> LongScan:
    """Both stages at every offset whose 832 samples lie in ``samples`` (complex64)."""

    native = native_backend.module("sync_long")
    if native is None:
        return _scan_reference(samples, config)
    hits, passed, rejected = native.scan(
        samples, _native_spectrum(), COVER,
        config.first_threshold, config.second_threshold, config.minimum_power,
    )
    return LongScan(
        tuple(LongCandidate(start, turn, metric) for start, metric, turn in hits), passed, rejected
    )


@lru_cache(maxsize=1)
def _native_spectrum() -> bytes:
    return native_backend.module("sync_long").prepare(base_symbol().astype(np.complex64))


def _scan_reference(samples: NDArray[np.complex64], config: LongSyncConfig) -> LongScan:
    """The reference in NumPy; about 2.6 cores at 10 MS/s."""

    offsets = samples.size - LONG_PREAMBLE_SAMPLES + 1
    if offsets <= 0:
        return LongScan((), 0, 0.0)
    base = base_symbol()
    size = 1 << (samples.size + SEGMENT_SAMPLES - 1).bit_length()
    correlation = np.fft.ifft(np.fft.fft(samples, size) * np.conj(np.fft.fft(base, size)))
    correlation = correlation[: samples.size - SEGMENT_SAMPLES + 1]
    correlation /= np.sqrt(np.sum(np.abs(base) ** 2))
    energy = np.abs(correlation) ** 2
    segments = SEGMENT_SAMPLES * np.arange(SEGMENT_COUNT)
    first = np.zeros(offsets)
    for shift in segments:
        first += energy[shift : shift + offsets]
    total = np.concatenate(([0.0], np.cumsum(np.abs(samples.astype(np.complex128)) ** 2)))
    power = total[LONG_PREAMBLE_SAMPLES:] - total[:offsets]
    passed = (first > config.first_threshold / LONG_PREAMBLE_SAMPLES * power) & (
        power >= config.minimum_power * LONG_PREAMBLE_SAMPLES
    )
    at = np.flatnonzero(passed)
    if not at.size:
        return LongScan((), 0, 0.0)

    level = correlation[at[:, None] + segments] * COVER
    spectrum = np.fft.fft(level, 128, axis=1)
    spectrum[:, 26:-25] = 0.0  # +-0.2 turns per segment
    best = np.argmax(np.abs(spectrum), axis=1)
    metric = np.abs(spectrum[np.arange(at.size), best]) ** 2 / SEGMENT_COUNT / power[at]
    turn = np.where(best < 64, best, best - 128) / 128.0
    rest = level * np.exp(-2j * np.pi * turn[:, None] * np.arange(SEGMENT_COUNT))
    turn += np.angle(np.sum(rest[:, 4:] * np.conj(rest[:, :-4]), axis=1)) / 4.0 / (2.0 * np.pi)
    keep = metric >= config.second_threshold
    return LongScan(
        tuple(
            LongCandidate(int(start), float(cfo), float(value))
            for start, cfo, value in zip(at[keep], turn[keep], metric[keep], strict=True)
        ),
        int(at.size),
        float(np.max(metric[~keep], initial=0.0)),
    )


class LongSync:
    """The detector over a stream.  Synchronous and single-owner; holds under 10 000 samples.

    ``settled`` is the promise the owner of the stream needs: no candidate that
    starts before it is still to come.  It trails the samples by one hop and, next
    to a preamble, by one or two preambles more: about a millisecond at 10 MS/s.
    """

    def __init__(self, config: LongSyncConfig | None = None) -> None:
        self._config = LongSyncConfig() if config is None else config
        self._buffer = np.zeros(0, dtype=np.complex64)
        self._origin = 0  # absolute offset of _buffer[0]; every offset before it is scanned
        self._undecided: list[LongCandidate] = []
        # Totals for logs and gate scripts.
        self.first_stage = 0
        self.rejected = 0.0
        self.gaps = 0

    @property
    def settled(self) -> int:
        return min((hit.start for hit in self._undecided), default=self._origin)

    def feed(
        self, samples: NDArray[np.complex64], start: int | None = None
    ) -> list[LongCandidate]:
        """The candidates that these samples decide, by start.

        ``start`` is the absolute offset of ``samples[0]``; None continues.
        """

        found: list[LongCandidate] = []
        expected = self._origin + self._buffer.size
        if start is not None and start != expected:
            if expected:
                self.gaps += 1
            found = self.flush()
            self._origin = start
        self._buffer = np.concatenate((self._buffer, samples), dtype=np.complex64)
        used = 0
        while self._buffer.size - used >= _HOP_SAMPLES:
            self._scan(self._buffer[used : used + _HOP_SAMPLES], self._origin + used)
            used += HOP_OFFSETS
        if used:
            self._buffer = self._buffer[used:]
            self._origin += used
            found += self._decide(self._origin)
        return found

    def flush(self) -> list[LongCandidate]:
        """The stream ends or is cut here: decide what is left and start afresh."""

        self._scan(self._buffer, self._origin)
        self._origin += self._buffer.size
        self._buffer = self._buffer[:0]
        return self._decide(None)

    def _scan(self, samples: NDArray[np.complex64], origin: int) -> None:
        result = scan(samples, self._config)
        self.first_stage += result.first_stage
        self.rejected = max(self.rejected, result.rejected)
        self._undecided += (
            LongCandidate(origin + hit.start, hit.cfo, hit.metric) for hit in result.hits
        )

    def _decide(self, scanned: int | None) -> list[LongCandidate]:
        """Take the hits whose fate no offset from ``scanned`` on can change (None: all).

        From the largest metric down, a hit within a preamble of a kept one is
        dropped.  A hit stays undecided while its neighbourhood is not scanned
        yet, or a larger hit next to it is undecided.
        """

        kept: list[LongCandidate] = []
        waiting: list[LongCandidate] = []
        for hit in sorted(self._undecided, key=lambda item: (-item.metric, item.start)):
            if _near(hit, kept):
                continue
            complete = scanned is None or hit.start + LONG_PREAMBLE_SAMPLES <= scanned
            (kept if complete and not _near(hit, waiting) else waiting).append(hit)
        self._undecided = waiting
        return sorted(kept, key=lambda item: item.start)


def _near(hit: LongCandidate, others: list[LongCandidate]) -> bool:
    return any(abs(hit.start - other.start) < LONG_PREAMBLE_SAMPLES for other in others)


class LongSyncWorker:
    """A :class:`LongSync` on its own thread.

    The owner of the stream calls :meth:`submit` with every chunk and
    :meth:`take` when it wants the candidates.  Neither waits for the scan.  If the
    scan falls more than ``max_backlog_samples`` behind, the oldest chunks are
    dropped (``dropped_samples``) and what follows is a gap: the short opening is
    never held up by this detector.
    """

    def __init__(
        self, config: LongSyncConfig | None = None, *, max_backlog_samples: int = 2_000_000
    ) -> None:
        self._sync = LongSync(config)
        self._max_backlog = max_backlog_samples
        self._changed = threading.Condition()
        self._chunks: deque[tuple[NDArray[np.complex64], int] | None] = deque()
        self._backlog = 0
        self._found: list[LongCandidate] = []
        self._settled = 0
        self._error: Exception | None = None
        self._closed = False
        self._busy = False
        self.dropped_samples = 0
        self._thread = threading.Thread(target=self._run, name="long-sync", daemon=True)
        self._thread.start()

    def submit(self, samples: NDArray[np.complex64], start: int) -> None:
        """Hand over a chunk that begins at absolute offset ``start``.

        The array is not copied, so it must not change afterwards.
        """

        with self._changed:
            self._chunks.append((samples, start))
            self._backlog += samples.size
            while self._backlog > self._max_backlog and len(self._chunks) > 1:
                oldest = self._chunks.popleft()
                if oldest is not None:
                    self._backlog -= oldest[0].size
                    self.dropped_samples += oldest[0].size
            self._changed.notify_all()

    def flush(self) -> None:
        """The stream ends or was cut after the chunks submitted so far (``LongSync.flush``)."""

        with self._changed:
            self._chunks.append(None)
            self._changed.notify_all()

    def take(self) -> tuple[list[LongCandidate], int]:
        """The candidates decided since the last call, by start, and :attr:`LongSync.settled`.

        Once the scan failed, and what it had found is taken, this raises its error.
        """

        with self._changed:
            if self._error is not None and not self._found:
                raise self._error
            found, self._found = self._found, []
            return sorted(found, key=lambda item: item.start), self._settled

    def wait_settled(self, offset: int, timeout: float) -> bool:
        """Wait until no candidate before ``offset`` is still to come; False on timeout.

        Also returns when the scan failed; :meth:`take` then raises its error.
        """

        with self._changed:
            return self._changed.wait_for(
                lambda: self._settled >= offset or self._error is not None, timeout
            )

    def wait_idle(self, timeout: float | None) -> bool:
        """Wait until every chunk submitted so far is scanned, or the scan failed."""

        with self._changed:
            return self._changed.wait_for(
                lambda: self._error is not None or not (self._chunks or self._busy), timeout
            )

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        # The owner may be collected as garbage on any thread, this one included.
        if threading.current_thread() is not self._thread:
            self._thread.join()

    def _run(self) -> None:
        try:
            while True:
                with self._changed:
                    self._changed.wait_for(lambda: self._chunks or self._closed)
                    if self._closed:
                        return
                    chunk = self._chunks.popleft()
                    self._busy = True
                    if chunk is not None:
                        self._backlog -= chunk[0].size
                found = self._sync.flush() if chunk is None else self._sync.feed(*chunk)
                with self._changed:
                    self._busy = False
                    self._found += found
                    self._settled = self._sync.settled
                    self._changed.notify_all()
        except Exception as error:  # the owner gets it from take()
            with self._changed:
                self._error = error
                self._changed.notify_all()


def start_long_sync(
    long_rx: bool, config: LongSyncConfig | None = None
) -> LongSyncWorker | None:
    """The detector a receiver runs, or None, and no thread: ``phy.v6.long_rx`` is off, or
    its native module is missing (the reference is too slow to stand in unasked; the app
    says so at its start, ``native_backend.long_rx_problem``)."""

    if not long_rx or native_backend.long_rx_problem() is not None:
        return None
    return LongSyncWorker(config)
