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
"""

from __future__ import annotations

import weakref
from collections import deque
from dataclasses import dataclass, replace

import numpy as np
from numpy.typing import NDArray

from .burst import BurstConfig, BurstDecodeError
from .burst_v6 import probe_long_burst
from .opening_long import LONG_OPENING
from .sync_long import LongCandidate, LongSyncWorker

# Samples kept for a detector that is behind: more than its own backlog and the longest burst.
_MAX_HELD_SAMPLES = 2_500_000
_SPANS_KEPT = 64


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

    def __init__(self, config: BurstConfig, detector: LongSyncWorker) -> None:
        self._config = config
        self._detector = detector
        # A receiver that is dropped without close() must not leave the thread behind.
        self._closer = weakref.finalize(self, detector.close)
        self._chunks: deque[tuple[int, NDArray[np.complex64]]] = deque()
        self._end = 0
        self._cut = 0  # candidates before it belong to a stream that ended
        self._waiting: list[LongCandidate] = []
        self._needed: int | None = None  # samples the first waiting one needs next
        self._burst_end: int | None = None  # its end, once its header decoded
        self._spans: deque[tuple[int, int]] = deque(maxlen=_SPANS_KEPT)

    @property
    def dropped_samples(self) -> int:
        """Samples the detector skipped because it was too far behind."""

        return self._detector.dropped_samples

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
        """What became complete, by start.  Raises the detector's error if it failed."""

        found, settled = self._detector.take()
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
        self._release(self._waiting[0].start if self._waiting else settled)
        return done

    def wait(self, timeout: float | None) -> bool:
        """Wait until the detector has seen every sample so far; False on timeout."""

        return self._detector.wait_idle(timeout)

    def restart(self) -> None:
        """The stream was cut: bursts not taken yet are forgotten."""

        self._detector.flush()
        self._cut = self._end
        self._chunks.clear()
        self._waiting.clear()
        self._needed = self._burst_end = None

    def close(self) -> None:
        self._closer()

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
