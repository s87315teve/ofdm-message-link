"""The bursts of a sample stream that have the long-range opening (SPEC v6.1 7.1).

Runs beside :class:`~.streaming.StreamingBurstDecoder`, which finds the short openings
and hands over every sample it gets::

    append(samples) -> LongSyncWorker (its own thread) -> candidates
        -> header -> all samples of the burst -> take()

The detector trails the samples by about a millisecond, more when it falls behind.
Nothing here waits for it, so the short bursts are decoded and delivered as if this were
not running; a long burst can come out after a short one that starts later.

Candidates are judged in stream order, each once every earlier one is known, so what is
found does not depend on how the stream is cut into chunks.  A candidate inside a burst
whose header decoded is dropped, and so is one whose own header fails.

An unexpected exception costs one candidate, or, on the detector's thread, the samples
that thread had not searched: a new detector goes on from there.  ``errors`` counts both.
Only :data:`MAX_FAILURES_IN_A_ROW` detectors that each failed early end it.
"""

from __future__ import annotations

import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace

import numpy as np
from numpy.typing import NDArray

from .burst import BurstConfig, BurstDecodeError
from .burst_v6 import probe_long_burst
from .opening_long import LONG_OPENING
from .sync_long import LongCandidate, LongSyncWorker, start_long_sync

# Samples kept for a detector that is behind: more than its own backlog and the longest burst.
_MAX_HELD_SAMPLES = 2_500_000
_SPANS_KEPT = 64
MAX_FAILURES_IN_A_ROW = 5
# A detector that searched this much (1 s at 10 MS/s) before it failed starts a new row.
_WORKED_SAMPLES = 10_000_000


class LongStreamError(RuntimeError):
    """The detector failed too often in a row; the stream is not searched any more."""


@dataclass(frozen=True, slots=True)
class LongBurst:
    """One long preamble at absolute offset ``start``.

    ``samples`` begin there, and ``candidate`` is rebased onto them.  With
    ``header_ok`` they are the whole burst, else only its opening.
    """

    start: int
    candidate: LongCandidate
    samples: NDArray[np.complex64]
    header_ok: bool


class LongStream:
    """Feed it the stream with :meth:`append`; :meth:`take` the bursts that are complete.

    Single-owner, apart from the detector's thread.  Offsets are absolute.
    """

    def __init__(
        self,
        config: BurstConfig,
        detector: LongSyncWorker,
        new_detector: Callable[[], LongSyncWorker | None] = lambda: start_long_sync(True),
    ) -> None:
        self._config = config
        self._new_detector = new_detector
        self._use(detector)
        self._searched = (0, 0)  # by this detector: from, to
        self.errors = 0
        self.last_error: str | None = None
        self.restarts = 0
        self._failures_in_a_row = 0
        self._dropped_before = 0  # by the detectors before this one
        self._settled = 0
        self._chunks: deque[tuple[int, NDArray[np.complex64]]] = deque()
        self._end = 0
        self._cut = 0  # candidates before it belong to a stream that ended
        self._waiting: list[LongCandidate] = []
        self._needed: int | None = None  # samples the first waiting one needs next
        self._burst_end: int | None = None  # its end, once its header decoded
        self._spans: deque[tuple[int, int]] = deque(maxlen=_SPANS_KEPT)

    @property
    def dropped_samples(self) -> int:
        """Samples not searched because the detector was too far behind, or failed."""

        return self._dropped_before + self._detector.dropped_samples

    @property
    def settled(self) -> int:
        """Every burst that starts before this offset has been taken, or never will be."""

        return max(self._settled, self._end - _MAX_HELD_SAMPLES)

    def note_error(self, error: Exception) -> None:
        self.errors += 1
        self.last_error = f"{type(error).__name__}: {error}"

    def append(self, samples: NDArray[np.complex64], start: int) -> None:
        """The stream's next samples, from absolute offset ``start``; copied once."""

        chunk = np.array(samples, dtype=np.complex64)
        self._chunks.append((start, chunk))
        self._end = start + chunk.size
        self._detector.submit(chunk, start)

    def note_burst(self, start: int, end: int) -> None:
        """A burst found elsewhere, its header decoded, covers these samples."""

        self._spans.append((start, end))

    def take(self) -> list[LongBurst]:
        """What became complete, by start.  :class:`LongStreamError` once it gives up."""

        try:
            found, settled = self._detector.take()
        except Exception as error:
            found, settled = [], self._replace_detector(error)
        settled = max(settled, self._searched[0])
        self._searched = (self._searched[0], settled)
        self._waiting += (hit for hit in found if hit.start >= self._cut)
        self._waiting.sort(key=lambda hit: hit.start)
        done: list[LongBurst] = []
        # From ``settled`` on, an earlier candidate may still come.
        while self._waiting and self._waiting[0].start < settled:
            judged, burst = self._judge(self._waiting[0])
            if not judged:
                break
            if burst is not None:
                done.append(burst)
            del self._waiting[0]
            self._needed = self._burst_end = None
        self._settled = max(self._settled, self._waiting[0].start if self._waiting else settled)
        self._release(self._settled)
        return done

    def wait(self, timeout: float | None) -> bool:
        """Wait until the detector has seen every sample so far; False on timeout."""

        return self._detector.wait_idle(timeout)

    def restart(self) -> None:
        """The stream was cut: bursts not taken yet are forgotten."""

        self._detector.flush()
        self._cut = self._settled = self._end
        self._chunks.clear()
        self._waiting.clear()
        self._spans.clear()
        self._needed = self._burst_end = None

    def close(self) -> None:
        self._closer()

    def _use(self, detector: LongSyncWorker) -> None:
        self._detector = detector
        # A receiver that is dropped without close() must not leave the thread behind.
        self._closer = weakref.finalize(self, detector.close)

    def _replace_detector(self, error: Exception) -> int:
        """Go on with a new detector from the next samples; the offset it starts at."""

        self.note_error(error)
        first, last = self._searched
        self._failures_in_a_row = (
            1 if last - first >= _WORKED_SAMPLES else self._failures_in_a_row + 1
        )
        self._dropped_before += self._end - last
        self.close()
        detector = (
            None if self._failures_in_a_row >= MAX_FAILURES_IN_A_ROW else self._new_detector()
        )
        if detector is None:
            raise LongStreamError(self.last_error) from error
        self.restarts += 1
        self._dropped_before += self._detector.dropped_samples
        self._use(detector)
        self._searched = (self._end, self._end)
        return self._end

    def _judge(self, candidate: LongCandidate) -> tuple[bool, LongBurst | None]:
        """Whether the candidate's fate is known, and its burst if it is one."""

        start = candidate.start
        if any(first < start < end for first, end in self._spans):
            return True, None
        if self._needed is None:
            self._needed = LONG_OPENING.sample_count(has_sig2=False)
        while True:
            if self._end < start + self._needed:
                return False, None
            samples = self._samples(start, self._needed)
            if samples is None:
                return True, None
            rebased = replace(candidate, start=0)
            if self._burst_end is not None:
                self.note_burst(start, self._burst_end)
                return True, LongBurst(start, rebased, samples, True)
            try:
                length = probe_long_burst(samples, rebased, self._config)
            except BurstDecodeError as error:
                more = error.required_sample_count
                if more is None or more <= samples.size:
                    return True, LongBurst(start, rebased, samples, False)
                self._needed = more  # a longer header
            except Exception as error:  # one candidate must not end the search
                self.note_error(error)
                return True, LongBurst(start, rebased, samples, False)
            else:
                self._needed = length
                self._burst_end = start + length

    def _samples(self, start: int, count: int) -> NDArray[np.complex64] | None:
        """``count`` samples from ``start``; None if the first ones are no longer held."""

        if not self._chunks or self._chunks[0][0] > start:
            return None
        parts = [
            chunk[max(0, start - first) : start + count - first]
            for first, chunk in self._chunks
            if first < start + count and first + chunk.size > start
        ]
        return parts[0] if len(parts) == 1 else np.concatenate(parts)

    def _release(self, offset: int) -> None:
        """Let go of the samples before ``offset``, and of the oldest over the limit."""

        offset = max(offset, self._end - _MAX_HELD_SAMPLES)
        while self._chunks and self._chunks[0][0] + self._chunks[0][1].size <= offset:
            self._chunks.popleft()
