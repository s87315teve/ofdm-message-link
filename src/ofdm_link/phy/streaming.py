"""Bounded continuous-sample adapter around the finite burst decoder."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import numpy as np
from numpy.typing import ArrayLike, NDArray

from ._arrays import _COMPONENT_DTYPE, all_finite
from .burst import (
    BurstConfig,
    BurstDecodeError,
    BurstValidationError,
    FrameDecoder,
    SoftSymbolDemapper,
    SymbolDemapper,
    _decode_burst_with_acquisition,
)
from .burst_v5 import probe_v5_burst
from .burst_v6 import DecodedBlocksBurst
from .codec import DEFAULT_DUAL_VERSION_FRAME_DECODER, demap_symbols
from .long_stream import LongBurst, LongStream, LongStreamError
from .mcs_table import V5_WIRE_VERSION, V6_WIRE_VERSION
from .ofdm import OfdmNumerology
from .opening_long import measure_long_preamble
from .opening_sig2 import LongerHeaderError
from .sync import (
    PreambleMeasurement,
    acquire_all,
    measure_preamble,
    separated_candidates,
)
from .sync_long import LongCandidate, start_long_sync
from .sync_v5 import (
    V5_FIXED_LENGTH,
    V5_PREAMBLE_LENGTH,
    V5_RETAIN_SAMPLES,
    AnyAcquisition,
    LtfMeasurement,
    V5Acquisition,
    measure_ltf_pair,
)
from .turbo import ABANDONED_REASON

if TYPE_CHECKING:
    from .burst_v5 import AnyDecodedBurst

# Preamble SNR readings kept between two drains; a caller that stops draining
# loses the oldest rather than growing the decoder without bound.
LINK_SNR_HISTORY = 4096
# Preamble SNRs kept by stream offset for :meth:`StreamingBurstDecoder.snr_at`.
# A burst is looked up once its payload has decoded, which with decode
# workers can be several bursts after its acquisition; this is ample.
SNR_AT_HISTORY = 512
# Initial sample storage of the decoder's buffer (1 MiB of complex64), never
# more than ``max_input_samples``.  It grows when a burst outlives it and
# shrinks back once only a short idle tail is left; see
# StreamingBurstDecoder._append.
INITIAL_BUFFER_SAMPLES = 1 << 17


def peak_amplitude(samples: NDArray[np.complex64]) -> float | None:
    """Largest ``|I|`` or ``|Q|`` in ``samples`` (full scale 1.0), None if empty."""

    if samples.size == 0:
        return None
    component = _COMPONENT_DTYPE.get(samples.dtype)
    if component is not None and samples.flags.c_contiguous:
        # One contiguous pass over I and Q together, and no |x| temporaries:
        # the largest magnitude is the larger of -min and max.
        flat = samples.view(component)
        return float(max(-float(flat.min()), float(flat.max())))
    return float(max(np.max(np.abs(samples.real)), np.max(np.abs(samples.imag))))


def link_snr_db(
    measurement: PreambleMeasurement | LtfMeasurement | None,
    numerology: OfdmNumerology,
) -> float | None:
    """SNR of one burst in dB, from its preamble, or ``None`` if not measured.

    The measurement is per active carrier.  An OFDM symbol puts unit power on
    each active carrier, so it averages ``active / fft_size`` per sample;
    scaling by that ratio states the SNR of the payload samples -- the mean
    burst power over the noise variance, which is also what the udp
    transport's ``--snr-db`` sets when the noise is white.  It needs no
    successful decode, so a burst whose header or payload failed still
    reports what the channel was.  A v5 burst's LTF-pair measurement reads
    the same way, on twice the degrees of freedom.
    """

    if measurement is None:
        return None
    ratio = len(numerology.active_carriers) / numerology.fft_size
    snr = measurement.signal_power / measurement.noise_variance * ratio
    return float(10.0 * np.log10(snr))


@dataclass(frozen=True, slots=True)
class BurstSegment:
    """One burst bounded by its CRC-checked header, with the payload not decoded.

    ``samples`` start at the acquired preamble and run to the signalled end
    plus the sample-clock timing margin.  ``stream_offset`` is the absolute
    stream index of ``samples[0]``.  Decoding a segment needs no state from the
    stream that produced it, which is what lets payload decoding leave the
    single owner that keeps acquisition and burst-boundary state.
    """

    samples: NDArray[np.complex64]
    acquisition: AnyAcquisition | LongCandidate
    stream_offset: int


@dataclass(frozen=True, slots=True)
class PayloadFailure:
    """What the counters need from a failed segment decode; cheap to pickle."""

    diagnosed: bool
    crc_failed: bool
    v5: bool = False
    # A Turbo block was given up on (opt-in overload protection), so the
    # failure is not an ordinary one and has its own counter.
    abandoned: bool = False
    v6: bool = False

    @classmethod
    def from_error(cls, error: BurstDecodeError) -> PayloadFailure:
        diagnostics = error.diagnostics
        return cls(
            diagnosed=diagnostics is not None,
            crc_failed=diagnostics is not None and diagnostics.outer_crc_ok is False,
            v5=diagnostics is not None and diagnostics.wire_version == V5_WIRE_VERSION,
            abandoned=diagnostics is not None
            and ABANDONED_REASON in tuple(diagnostics.early_stop_reasons or ()),
        )

    @classmethod
    def from_burst(cls, burst: AnyDecodedBurst) -> PayloadFailure | None:
        """The failure a returned burst stands for: a v5 PSDU whose FCS failed,
        or a v6 burst with a bad block.

        Such a payload is still returned (its CRC-valid subframes, or its good
        blocks, are delivered), but it counts as a payload CRC failure.
        """

        if getattr(burst, "fcs_ok", True):
            return None
        reasons = tuple(getattr(burst.diagnostics, "early_stop_reasons", ()) or ())
        v6 = isinstance(burst, DecodedBlocksBurst)
        return cls(diagnosed=True, crc_failed=True, v5=not v6,
                   abandoned=ABANDONED_REASON in reasons, v6=v6)


@dataclass(frozen=True, slots=True)
class StreamingDecoderSnapshot:
    """Bounded stage counters from one continuous decoder owner.

    These counters deliberately retain no samples, frames, or observations.
    A header is successful once its protected contents have supplied a valid
    payload length. A payload attempt is counted only when enough samples are
    present to try the payload path, not while waiting for a later chunk.
    """

    detected_burst_candidates: int = 0
    header_decode_success: int = 0
    header_decode_failure: int = 0
    payload_decode_attempts: int = 0
    payload_decode_failure: int = 0
    crc_failures: int = 0
    valid_decoded_bursts: int = 0
    unclassified_decode_failures: int = 0
    # Per-family counts.  ``valid_decoded_bursts`` keeps counting every
    # payload that checked, of either family; a v5 PSDU whose FCS failed is
    # a ``crc_failures`` and a ``psdu_fcs_failures`` even though its burst is
    # still returned for its CRC-valid subframes.
    detected_legacy_candidates: int = 0
    detected_v5_candidates: int = 0
    bursts_legacy: int = 0
    bursts_v5: int = 0
    psdu_fcs_failures: int = 0
    # Payloads whose Turbo decoder gave up on a block (opt-in overload
    # protection).  Counted here only: not an attempt, failure or CRC failure,
    # so payload BLER keeps its meaning.  Always 0 with protection off.
    payload_abandoned: int = 0
    # The new air format: bursts whose blocks all passed (also in
    # ``valid_decoded_bursts``), and its blocks.  A burst with a bad block counts
    # in ``crc_failures`` and ``psdu_fcs_failures`` like a failed v5 PSDU.
    bursts_v6: int = 0
    v6_blocks_ok: int = 0
    v6_blocks_failed: int = 0
    # Long-range openings (MCS 20-23) judged; also in ``detected_burst_candidates``
    # and the header counts.  The samples were not searched for them where the
    # detector had fallen too far behind, or failed.
    detected_long_candidates: int = 0
    long_rx_dropped_samples: int = 0
    # Whether this decoder looks for them: ``on``, ``off`` (not asked to, or its native
    # module is missing) or ``failed`` (it gave up); and the exceptions on the way.
    long_rx: str = "off"
    long_rx_errors: int = 0
    long_rx_last_error: str | None = None


class StreamingBurstDecoder:
    """Decode bursts from arbitrary chunks while keeping bounded RX state.

    ``feed`` is single-owner and synchronous: it creates no worker threads and
    accepts only received samples.  Returned burst ranges use absolute offsets
    in the continuous stream, even after old samples have been discarded.

    With ``config.v6.long_rx`` a :class:`~.long_stream.LongStream` looks for the
    long-range opening beside this, on a thread: call :meth:`close` at the end.
    Its bursts come back from the same calls, after the short ones, once the
    detector got to them: a later call than the one that completed them, and
    possibly after a burst that starts later.
    """

    def __init__(
        self,
        config: BurstConfig | None = None,
        *,
        frame_decoder: FrameDecoder = DEFAULT_DUAL_VERSION_FRAME_DECODER,
        symbol_demapper: SymbolDemapper = demap_symbols,
        soft_symbol_demapper: SoftSymbolDemapper | None = None,
        input_noise_variance: float | None = None,
    ) -> None:
        if config is None:
            config = BurstConfig()
        if not isinstance(config, BurstConfig):
            raise BurstValidationError("config must be a BurstConfig")
        if not callable(frame_decoder):
            raise BurstValidationError("frame_decoder must be callable")
        if not callable(symbol_demapper):
            raise BurstValidationError("symbol_demapper must be callable")
        if soft_symbol_demapper is not None and not callable(soft_symbol_demapper):
            raise BurstValidationError("soft_symbol_demapper must be callable or None")
        if soft_symbol_demapper is not None and (
            isinstance(input_noise_variance, bool)
            or not isinstance(input_noise_variance, (int, float))
            or not np.isfinite(input_noise_variance)
            or input_noise_variance <= 0.0
        ):
            raise BurstValidationError(
                "soft decoding requires a positive finite input_noise_variance"
            )

        self._config = config
        self._frame_decoder = frame_decoder
        self._symbol_demapper = symbol_demapper
        self._soft_symbol_demapper = soft_symbol_demapper
        self._input_noise_variance = input_noise_variance
        # The retained samples live in ``_storage[_head:_tail]`` and
        # ``_buffer`` is always that read-only view: appending writes after
        # the tail and discarding moves the head, so neither copies the
        # samples kept.  ``_buffer_start`` is the absolute stream index of
        # ``_buffer[0]``; only _discard changes it.  A view of ``_buffer`` is
        # valid until the next _append, which may move the samples.
        self._initial_capacity = min(config.max_input_samples, INITIAL_BUFFER_SAMPLES)
        self._storage = np.empty(self._initial_capacity, dtype=np.complex64)
        self._head = 0
        self._tail = 0
        self._buffer = self._view()
        self._buffer_start = 0
        # Whether samples arrived since the last drain finished.  A drain
        # always runs until it can make no more progress on the buffer it
        # has, so draining again before new samples arrive only rescans the
        # retained tail it just judged -- a whole acquisition pass per chunk.
        self._unscanned = False
        self._pending_acquisition: AnyAcquisition | None = None
        self._required_sample_count: int | None = None
        self._next_candidate_start: int | None = None
        self._header_validated = False
        # A retransmission's opening has a second header, which the first one tells.
        self._v6_header_samples = V5_FIXED_LENGTH
        self._detected_burst_candidates = 0
        self._header_decode_success = 0
        self._header_decode_failure = 0
        self._payload_decode_attempts = 0
        self._payload_decode_failure = 0
        self._crc_failures = 0
        self._valid_decoded_bursts = 0
        self._unclassified_decode_failures = 0
        self._detected_legacy_candidates = 0
        self._detected_v5_candidates = 0
        self._bursts_legacy = 0
        self._bursts_v5 = 0
        self._psdu_fcs_failures = 0
        self._payload_abandoned = 0
        self._bursts_v6 = 0
        self._v6_blocks_ok = 0
        self._v6_blocks_failed = 0
        rx = config.v5
        self._legacy_sync = config.sync if rx.legacy_acquisition else None
        self._v5_sync = rx.acquisition if rx.v5_acquisition else None
        self._mode: str | None = None
        self._link_snrs: deque[float] = deque(maxlen=LINK_SNR_HISTORY)
        self._last_snr_start: int | None = None
        self._snr_by_start: deque[tuple[int, float]] = deque(maxlen=SNR_AT_HISTORY)
        # Optional per-burst observer (``ofdm_message_link.burst_events``):
        # None keeps every path exactly as it was, one attribute test per
        # burst stage.  It is told each new preamble (stream offset, SNR,
        # noise variance), its header outcome, the burst's peak sample and
        # its payload outcome, in stream order.
        self.burst_observer = None
        detector = start_long_sync(config.v6.long_rx)
        self._long = None if detector is None else LongStream(config, detector)
        self._detected_long_candidates = 0
        self._long_rx_dropped_samples = 0
        self._long_rx = "off" if detector is None else "on"
        self._long_rx_errors = 0
        self._long_rx_restarts = 0
        self._long_rx_last_error: str | None = None
        self._long_rx_news: str | None = None  # for take_long_rx_error

    @property
    def config(self) -> BurstConfig:
        """Return the immutable limits and receive settings."""

        return self._config

    @property
    def buffered_sample_count(self) -> int:
        """Number of samples currently retained for a future decode."""

        return int(self._buffer.size)

    def snapshot(self) -> StreamingDecoderSnapshot:
        """Return constant-size stage counters without changing decoder state."""

        return StreamingDecoderSnapshot(
            detected_burst_candidates=self._detected_burst_candidates,
            header_decode_success=self._header_decode_success,
            header_decode_failure=self._header_decode_failure,
            payload_decode_attempts=self._payload_decode_attempts,
            payload_decode_failure=self._payload_decode_failure,
            crc_failures=self._crc_failures,
            valid_decoded_bursts=self._valid_decoded_bursts,
            unclassified_decode_failures=self._unclassified_decode_failures,
            detected_legacy_candidates=self._detected_legacy_candidates,
            detected_v5_candidates=self._detected_v5_candidates,
            bursts_legacy=self._bursts_legacy,
            bursts_v5=self._bursts_v5,
            psdu_fcs_failures=self._psdu_fcs_failures,
            payload_abandoned=self._payload_abandoned,
            bursts_v6=self._bursts_v6,
            v6_blocks_ok=self._v6_blocks_ok,
            v6_blocks_failed=self._v6_blocks_failed,
            detected_long_candidates=self._detected_long_candidates,
            long_rx_dropped_samples=self._long_rx_dropped_samples,
            long_rx=self._long_rx,
            long_rx_errors=self._long_rx_errors,
            long_rx_last_error=self._long_rx_last_error,
        )

    def drain_link_snr_db(self) -> tuple[float, ...]:
        """Take the preamble SNR, in dB, of every burst acquired since the last call.

        One reading per physical preamble, whether or not the burst then
        decoded: see :func:`link_snr_db`.
        """

        drained = tuple(self._link_snrs)
        self._link_snrs.clear()
        return drained

    def snr_at(
        self, burst_start: int, *, tolerance: int = V5_PREAMBLE_LENGTH
    ) -> float | None:
        """Preamble SNR, in dB, of the burst that starts at ``burst_start``.

        ``burst_start`` is an absolute stream offset, as a decoded burst
        reports it on either path (:meth:`feed` or a decoded
        :class:`BurstSegment`).  The reading recorded nearest to it within
        ``tolerance`` samples is returned, or None if there is none: the
        burst is older than the bounded history, or its preamble could not
        be measured.  Unlike :meth:`drain_link_snr_db`, this does not consume
        anything.
        """

        best: tuple[int, float] | None = None
        for start, snr in reversed(self._snr_by_start):
            if start < burst_start - tolerance:
                break
            distance = abs(start - burst_start)
            if distance <= tolerance and (best is None or distance < best[0]):
                best = (distance, snr)
        return None if best is None else best[1]

    def _note_acquisition(self, acquisition: AnyAcquisition) -> None:
        """Count one acquisition and record its SNR, once per physical preamble.

        After a failed header the stream steps forward a sample and can find
        the same preamble again further along its cyclic prefix; those repeats
        lie within one preamble length and are not counted twice.  A v5
        preamble is measured on its LTF pair, a legacy one on its halves.
        """

        self._detected_burst_candidates += 1
        is_v5 = isinstance(acquisition, V5Acquisition)
        if is_v5:
            self._detected_v5_candidates += 1
        else:
            self._detected_legacy_candidates += 1
        start = self._buffer_start + acquisition.preamble_start
        length = V5_PREAMBLE_LENGTH if is_v5 else self._config.sync.preamble_length
        if self._last_snr_start is not None and start - self._last_snr_start < length:
            return
        self._last_snr_start = start
        numerology = self._config.numerology
        measurement: PreambleMeasurement | LtfMeasurement | None
        if is_v5:
            measurement = measure_ltf_pair(
                self._buffer,
                acquisition,
                numerology,
                backoff=self._config.v5.snr_fft_advance_samples,
                assume_finite=True,
            )
        else:
            measurement = measure_preamble(
                self._buffer,
                acquisition,
                numerology.active_carriers,
                self._config.sync,
                assume_finite=True,
            )
        snr = link_snr_db(measurement, numerology)
        if snr is not None:
            self._link_snrs.append(snr)
            self._snr_by_start.append((start, snr))
        observer = self.burst_observer
        if observer is not None:
            observer.acquired(
                start,
                snr,
                None if measurement is None else float(measurement.noise_variance),
                None if measurement is None else float(measurement.signal_power),
            )

    def feed(
        self, complex_chunk: ArrayLike, *, assume_finite: bool = False
    ) -> tuple[AnyDecodedBurst, ...]:
        """Consume one contiguous sample chunk and emit every complete burst.

        Legacy bursts come back as :class:`DecodedBurst`, v5 bursts as
        :class:`~ofdm_link.phy.burst_v5.DecodedPsduBurst` -- including one
        whose FCS failed, for its CRC-valid subframes.

        ``assume_finite=True`` skips the finite check of a complex64 chunk
        whose source guarantees finite samples (a radio's integer samples
        converted to float); any other dtype is still checked.
        """

        self._enter_mode("decode")
        values = _stream_samples(complex_chunk, assume_finite=assume_finite)
        decoded: list[AnyDecodedBurst] = []
        cursor = 0
        while cursor < values.size:
            if self._unscanned:
                decoded.extend(self._drain())
            if self._buffer.size == self._config.max_input_samples:
                self._retain_possible_preamble_prefix()

            room = self._config.max_input_samples - self._buffer.size
            take = min(room, values.size - cursor)
            self._append(values[cursor : cursor + take])
            cursor += take

        decoded.extend(self._drain())
        for segment in self._take_long():
            try:
                burst = decode_burst_segment(segment, self._config)
            except BurstDecodeError as error:
                self.record_payload_outcome(PayloadFailure.from_error(error))
            else:
                self.record_payload_outcome(PayloadFailure.from_burst(burst), burst)
                decoded.append(burst)
        return tuple(decoded)

    def _view(self) -> NDArray[np.complex64]:
        view = self._storage[self._head : self._tail]
        view.flags.writeable = False
        return view

    def _append(self, values: NDArray[np.complex64]) -> None:
        count = int(values.size)
        long = self._long  # close() may come from another thread
        if long is not None:
            long.append(values, self._buffer_start + self._buffer.size)
        if self._tail + count > self._storage.size:
            live = self._tail - self._head
            needed = live + count
            capacity = self._storage.size
            limit = self._config.max_input_samples
            if needed > limit:
                raise BurstDecodeError("buffered samples would exceed max_input_samples")
            resized = capacity
            if needed > capacity // 2 and capacity < limit:
                # Grow when even a compacted buffer would be over half full,
                # so a long burst costs a few doublings, not a compaction
                # per feed.
                resized = min(limit, max(2 * capacity, needed))
            elif capacity > 4 * self._initial_capacity and needed <= self._initial_capacity // 2:
                # A long burst grew the storage and the stream is back to
                # its short idle tail: give the memory back.
                resized = self._initial_capacity
            if resized != capacity:
                storage = np.empty(resized, dtype=np.complex64)
                storage[:live] = self._storage[self._head : self._tail]
                self._storage = storage
            else:
                # Overlapping copy; NumPy makes it as if from a temporary.
                self._storage[:live] = self._storage[self._head : self._tail]
            self._head = 0
            self._tail = live
        self._storage[self._tail : self._tail + count] = values
        self._tail += count
        self._buffer = self._view()
        self._unscanned = True

    def _drain(self) -> list[AnyDecodedBurst]:
        self._unscanned = False
        decoded: list[AnyDecodedBurst] = []
        while True:
            if self._pending_acquisition is None and not self._acquire_next():
                return decoded

            fixed_sample_count = self._fixed_sample_count
            if self._buffer.size < fixed_sample_count:
                return decoded
            timing_margin = (
                int(np.ceil(self._config.sample_clock_tracking.max_abs_timing_shift_samples)) + 1
            )
            if self._required_sample_count is not None:
                if self._buffer.size < self._required_sample_count:
                    return decoded
                segment_end = min(
                    self._buffer.size,
                    self._required_sample_count + timing_margin,
                )
            elif self._next_candidate_start is not None:
                segment_end = min(
                    self._buffer.size,
                    self._next_candidate_start + timing_margin,
                )
            else:
                # The first complete fixed header reveals the burst length.
                # Probe it once, then wait without repeatedly scanning the
                # growing payload buffer or accepting TX length metadata.
                segment_end = self._buffer.size
            if isinstance(self._pending_acquisition, V5Acquisition):
                # A later candidate never cuts a v5 burst short of its SIG.
                segment_end = max(segment_end, fixed_sample_count)
            try:
                burst = _decode_burst_with_acquisition(
                    self._buffer[:segment_end],
                    self._config,
                    self._pending_acquisition,
                    frame_decoder=self._frame_decoder,
                    symbol_demapper=self._symbol_demapper,
                    soft_symbol_demapper=self._soft_symbol_demapper,
                    input_noise_variance=self._input_noise_variance,
                    assume_finite=True,
                )
            except LongerHeaderError as error:
                self._v6_header_samples = error.required_sample_count
                continue
            except BurstDecodeError as error:
                if error.required_sample_count is not None and (
                    error.required_sample_count > segment_end
                ):
                    # The signalled length comes from a CRC-checked header, so
                    # it outranks a bare correlation peak.  A candidate that
                    # starts inside this burst is the next preamble reported
                    # early, not proof that this acquisition was false, so the
                    # length is decoded before any candidate is believed.  The
                    # loop waits above when the samples have not arrived yet,
                    # and only a strictly longer segment is retried, so this
                    # owner-thread loop always makes progress.
                    self._record_header_success()
                    self._require(error.required_sample_count)
                    continue
                observer = self.burst_observer
                if error.diagnostics is not None:
                    self._record_header_success()
                    if observer is not None:
                        observer.peak(peak_amplitude(self._buffer[:segment_end]))
                    self.record_payload_outcome(PayloadFailure.from_error(error))
                elif self._header_validated:
                    self._payload_decode_attempts += 1
                    self._payload_decode_failure += 1
                    self._unclassified_decode_failures += 1
                    if observer is not None:
                        observer.peak(peak_amplitude(self._buffer[:segment_end]))
                        observer.payload(PayloadFailure(diagnosed=False, crc_failed=False), False)
                elif str(error).startswith("fixed signaling header decode failed:") or str(
                    error
                ).startswith("signaled "):
                    self._header_decode_failure += 1
                    if observer is not None:
                        observer.header_failed(
                            "fail", peak_amplitude(self._buffer[:fixed_sample_count])
                        )
                else:
                    self._unclassified_decode_failures += 1
                    if observer is not None:
                        observer.header_failed(
                            "invalid", peak_amplitude(self._buffer[:fixed_sample_count])
                        )
                # A fixed header or complete payload that fails validation is
                # not a boundary oracle.  Advance one sample and reacquire so
                # the next real preamble can resynchronize the stream, and
                # never discard past a preamble the scan already found.
                bounds = [
                    bound
                    for bound in (self._required_sample_count, self._next_candidate_start)
                    if bound
                ]
                discard = min(bounds) if bounds else 1
                self._discard(min(discard, self._buffer.size))
                self._pending_acquisition = None
                self._required_sample_count = None
                self._next_candidate_start = None
                self._header_validated = False
                continue

            self._record_header_success()
            if self.burst_observer is not None:
                self.burst_observer.peak(peak_amplitude(self._buffer[: burst.burst_end]))
            self.record_payload_outcome(PayloadFailure.from_burst(burst), burst)
            absolute = replace(
                burst,
                burst_start=self._buffer_start + burst.burst_start,
                burst_end=self._buffer_start + burst.burst_end,
            )
            decoded.append(absolute)
            if self._long is not None:
                self._long.note_burst(absolute.burst_start, absolute.burst_end)
            self._discard(burst.burst_end)
            self._pending_acquisition = None
            self._required_sample_count = None
            self._next_candidate_start = None
            self._header_validated = False

    def feed_segments(
        self, complex_chunk: ArrayLike, *, assume_finite: bool = False
    ) -> tuple[BurstSegment, ...]:
        """Consume one chunk and emit each header-bounded burst undecoded.

        Acquisition, the fixed-header probe and the burst boundary stay here,
        on the single owner; the payload of each returned segment is decoded
        elsewhere with :func:`decode_burst_segment`, and its outcome reported
        back through :meth:`record_payload_outcome` in stream order.

        The one behavioural difference from :meth:`feed` is on a payload
        failure: the stream has already moved past the signalled burst end, so
        a failed payload is not rescanned for a preamble inside its own span.
        ``assume_finite`` is as for :meth:`feed`.
        """

        self._enter_mode("segments")
        values = _stream_samples(complex_chunk, assume_finite=assume_finite)
        segments: list[BurstSegment] = []
        cursor = 0
        while cursor < values.size:
            if self._unscanned:
                segments.extend(self._drain_segments())
            if self._buffer.size == self._config.max_input_samples:
                self._retain_possible_preamble_prefix()
            room = self._config.max_input_samples - self._buffer.size
            take = min(room, values.size - cursor)
            self._append(values[cursor : cursor + take])
            cursor += take
        segments.extend(self._drain_segments())
        segments.extend(self._take_long())
        return tuple(segments)

    def _require(self, sample_count: int) -> None:
        """The pending burst's header decoded: it ends ``sample_count`` into the buffer."""

        self._required_sample_count = sample_count
        if self._long is not None:
            self._long.note_burst(self._buffer_start, self._buffer_start + sample_count)

    def _take_long(self) -> list[BurstSegment]:
        """The long bursts that are complete, counted and measured like the short ones.

        A detector that fails is replaced, or switched off if it keeps failing, and
        :meth:`take_long_rx_error` says so; the short bursts go on.
        """

        long = self._long
        if long is None:
            return []
        found = []
        try:
            found = long.take()
        except LongStreamError as error:
            self._long_rx = "failed"
            self._long_rx_news = f"no longer listening for the long-range opening: {error}"
            self.close()
        else:
            if long.restarts > self._long_rx_restarts:
                self._long_rx_restarts = long.restarts
                self._long_rx_news = f"the long-range detector was restarted: {long.last_error}"
        segments = []
        for burst in found:
            self._note_long(burst, long)
            if burst.header_ok:
                segments.append(BurstSegment(burst.samples, burst.candidate, burst.start))
        self._long_rx_dropped_samples = long.dropped_samples
        self._long_rx_errors, self._long_rx_last_error = long.errors, long.last_error
        return segments

    def _note_long(self, burst: LongBurst, long: LongStream) -> None:
        self._detected_burst_candidates += 1
        self._detected_long_candidates += 1
        if burst.header_ok:
            self._header_decode_success += 1
        else:
            self._header_decode_failure += 1
        try:
            measurement = measure_long_preamble(burst.samples, burst.candidate)
        except Exception as error:  # its SNR stays unknown
            long.note_error(error)
            measurement = None
        snr = link_snr_db(measurement, self._config.numerology)
        if snr is not None:
            self._link_snrs.append(snr)
            # In order of start: a short burst that starts later may be there already.
            later = []
            while self._snr_by_start and self._snr_by_start[-1][0] > burst.start:
                later.append(self._snr_by_start.pop())
            self._snr_by_start.append((burst.start, snr))
            self._snr_by_start.extend(reversed(later))
        if self.burst_observer is not None:
            self.burst_observer.long_burst(
                burst.start,
                snr,
                None if measurement is None else float(measurement.noise_variance),
                None if measurement is None else float(measurement.signal_power),
                header_ok=burst.header_ok,
                peak=peak_amplitude(burst.samples),
            )

    def wait_long(self, timeout: float | None) -> bool:
        """Wait until the samples fed so far were searched for long openings.

        True: the next feed, an empty one too, brings what was found.  False on
        timeout, or when this decoder does not listen for them.
        """

        return self._long is not None and self._long.wait(timeout)

    def take_long_rx_error(self) -> str | None:
        """That the long-range detector was restarted or given up, and why; once, else None."""

        news, self._long_rx_news = self._long_rx_news, None
        return news

    @property
    def long_settled(self) -> int | None:
        """Every long burst that starts before this offset has been handed out.

        None: this decoder does not look for them, so none will come.
        """

        long = self._long
        return None if long is None else long.settled

    def close(self) -> None:
        """Stop the long-range detector's thread, if there is one; the rest goes on."""

        if self._long is not None:
            self._long.close()
            self._long = None

    def record_payload_outcome(
        self,
        failure: PayloadFailure | None,
        burst: AnyDecodedBurst | None = None,
    ) -> None:
        """Count one segment's payload result exactly as :meth:`feed` would.

        Pass the decoded ``burst`` when there is one: it names the family for
        the per-family counters.  For a v5 burst whose FCS failed, pass
        ``PayloadFailure.from_burst(burst)`` as ``failure``.
        """

        if self.burst_observer is not None:
            self.burst_observer.payload(failure, burst is not None)
        if failure is not None and failure.abandoned:
            self._payload_abandoned += 1
            return
        self._payload_decode_attempts += 1
        version = None if burst is None else burst.diagnostics.wire_version
        if version == V6_WIRE_VERSION:
            self._v6_blocks_ok += burst.blocks_ok
            self._v6_blocks_failed += len(burst.blocks) - burst.blocks_ok
        if failure is None:
            self._valid_decoded_bursts += 1
            if burst is not None:
                if version == V5_WIRE_VERSION:
                    self._bursts_v5 += 1
                elif version == V6_WIRE_VERSION:
                    self._bursts_v6 += 1
                else:
                    self._bursts_legacy += 1
            return
        self._payload_decode_failure += 1
        if not failure.diagnosed:
            self._unclassified_decode_failures += 1
        elif failure.crc_failed:
            self._crc_failures += 1
            if failure.v5 or failure.v6:
                self._psdu_fcs_failures += 1

    def reset_stream(self) -> None:
        """The sample stream was cut: forget the burst it ended inside.

        Otherwise the next stream's first samples would be taken for the rest
        of that burst.  Offsets stay absolute and the counters are kept.
        """

        self._discard(self._buffer.size)
        if self._long is not None:
            self._long.restart()
        self._unscanned = False
        self._pending_acquisition = None
        self._required_sample_count = None
        self._next_candidate_start = None
        self._header_validated = False

    def _enter_mode(self, mode: str) -> None:
        if self._mode is None:
            self._mode = mode
        elif self._mode != mode:
            raise BurstValidationError("feed and feed_segments cannot share one decoder")

    def _drain_segments(self) -> list[BurstSegment]:
        self._unscanned = False
        segments: list[BurstSegment] = []
        while True:
            if self._pending_acquisition is None and not self._acquire_next():
                return segments
            fixed_sample_count = self._fixed_sample_count
            if self._buffer.size < fixed_sample_count:
                return segments
            timing_margin = (
                int(np.ceil(self._config.sample_clock_tracking.max_abs_timing_shift_samples)) + 1
            )
            if self._required_sample_count is None:
                probe_end = fixed_sample_count
                if self._next_candidate_start is not None and not isinstance(
                    self._pending_acquisition, V5Acquisition
                ):
                    probe_end = min(probe_end, self._next_candidate_start + timing_margin)
                if isinstance(self._pending_acquisition, V5Acquisition):
                    # The native header probe, when it applies; it raises and
                    # returns exactly what the full decoder's probe would.
                    try:
                        required = probe_v5_burst(
                            self._buffer[:probe_end], self._pending_acquisition, self._config
                        )
                    except BurstDecodeError as error:
                        self._reject_acquisition(error)
                        continue
                    if required is not None and required > probe_end:
                        self._record_header_success()
                        self._require(required)
                        continue
                try:
                    _decode_burst_with_acquisition(
                        self._buffer[:probe_end],
                        self._config,
                        self._pending_acquisition,
                        frame_decoder=self._frame_decoder,
                        symbol_demapper=self._symbol_demapper,
                        soft_symbol_demapper=self._soft_symbol_demapper,
                        input_noise_variance=self._input_noise_variance,
                        assume_finite=True,
                    )
                except LongerHeaderError as error:
                    self._v6_header_samples = error.required_sample_count
                    continue
                except BurstDecodeError as error:
                    if error.required_sample_count is not None and (
                        error.required_sample_count > probe_end
                    ):
                        self._record_header_success()
                        self._require(error.required_sample_count)
                        continue
                    self._reject_acquisition(error)
                    continue
                # A payload short enough to fit the fixed probe cannot carry a
                # frame; treat it like any other unusable acquisition.
                self._reject_acquisition(BurstDecodeError("signaled payload is empty"))
                continue
            wanted = self._required_sample_count + timing_margin
            if self._buffer.size < wanted:
                return segments
            segment = BurstSegment(
                # A copy: the buffer's storage is reused, and a pool pickles
                # the segment later, on another thread.
                samples=self._buffer[:wanted].copy(),
                acquisition=self._pending_acquisition,
                stream_offset=self._buffer_start,
            )
            if self.burst_observer is not None:
                self.burst_observer.segment(
                    segment.stream_offset, peak_amplitude(segment.samples)
                )
            segments.append(segment)
            self._discard(self._required_sample_count)
            self._pending_acquisition = None
            self._required_sample_count = None
            self._next_candidate_start = None
            self._header_validated = False

    def _acquire_next(self) -> bool:
        candidates = acquire_all(
            self._buffer, self._legacy_sync, self._v5_sync, assume_finite=True
        )
        if not candidates:
            self._retain_possible_preamble_prefix()
            return False
        first = candidates[0]
        discarded = first.preamble_start
        if discarded:
            self._discard(discarded)
            # The scan ran before the discard, so rebase the result onto the
            # buffer the decoder will actually be handed.
            first = _rebased(first, discarded)
        self._next_candidate_start = (
            None if len(candidates) < 2 else candidates[1].preamble_start - discarded
        )
        self._pending_acquisition = first
        self._v6_header_samples = V5_FIXED_LENGTH
        self._header_validated = False
        self._note_acquisition(first)
        return True

    def _reject_acquisition(self, error: BurstDecodeError) -> None:
        header_failed = str(error).startswith("fixed signaling header decode failed:") or str(
            error
        ).startswith("signaled ")
        if header_failed:
            self._header_decode_failure += 1
        else:
            self._unclassified_decode_failures += 1
        if self.burst_observer is not None:
            self.burst_observer.header_failed(
                "fail" if header_failed else "invalid",
                peak_amplitude(self._buffer[: self._fixed_sample_count]),
            )
        bound = self._next_candidate_start
        self._discard(min(bound if bound else 1, self._buffer.size))
        self._pending_acquisition = None
        self._required_sample_count = None
        self._next_candidate_start = None
        self._header_validated = False

    def _record_header_success(self) -> None:
        if not self._header_validated:
            self._header_validated = True
            self._header_decode_success += 1
            if self.burst_observer is not None:
                self.burst_observer.header_ok()

    @property
    def _fixed_sample_count(self) -> int:
        if isinstance(self._pending_acquisition, V5Acquisition):
            return self._v6_header_samples
        block_length = (
            self._config.numerology.fft_size + self._config.numerology.cp_length
        )
        # Training is one OFDM symbol and the signaling header is three.
        return self._config.sync.preamble_length + 4 * block_length

    def _retain_possible_preamble_prefix(self) -> None:
        # A v5 candidate is judged only once its whole M128 run and LTF
        # search fit in the buffer, so keep enough tail for that; legacy-only
        # keeps exactly what it always kept.
        keep = self._config.sync.preamble_length - 1
        if self._v5_sync is not None:
            # Only from the first non-zero sample of that tail: exact-zero
            # idle cannot hold an STF start, so an idle stream stays as small
            # as it always was.  Capped at half the input bound so a tiny
            # configured buffer still makes progress.
            tail = self._buffer[-V5_RETAIN_SAMPLES:]
            nonzero = np.flatnonzero(tail)
            if nonzero.size:
                v5_keep = min(
                    int(tail.size - nonzero[0]),
                    self._config.max_input_samples // 2,
                )
                keep = max(keep, v5_keep)
        if self._buffer.size > keep:
            self._discard(self._buffer.size - keep)

    def _discard(self, sample_count: int) -> None:
        # As the old slice-and-copy did: a count past the end empties the
        # buffer, and the stream position still moves by the whole count.
        self._head = min(self._head + sample_count, self._tail)
        self._buffer_start += sample_count
        if self._head == self._tail:
            self._head = self._tail = 0
        self._buffer = self._view()


def decode_burst_segment(
    segment: BurstSegment,
    config: BurstConfig,
    *,
    frame_decoder: FrameDecoder = DEFAULT_DUAL_VERSION_FRAME_DECODER,
    symbol_demapper: SymbolDemapper = demap_symbols,
    soft_symbol_demapper: SoftSymbolDemapper | None = None,
    input_noise_variance: float | None = None,
) -> AnyDecodedBurst:
    """Decode one segment; burst offsets in the result are absolute."""

    if not isinstance(segment, BurstSegment):
        raise BurstValidationError("segment must be a BurstSegment")
    burst = _decode_burst_with_acquisition(
        segment.samples,
        config,
        segment.acquisition,
        frame_decoder=frame_decoder,
        symbol_demapper=symbol_demapper,
        soft_symbol_demapper=soft_symbol_demapper,
        input_noise_variance=input_noise_variance,
    )
    return replace(
        burst,
        burst_start=segment.stream_offset + burst.burst_start,
        burst_end=segment.stream_offset + burst.burst_end,
    )


def _stream_samples(
    complex_chunk: ArrayLike, *, assume_finite: bool = False
) -> NDArray[np.complex64]:
    values = np.asarray(complex_chunk)
    if values.ndim != 1:
        raise BurstDecodeError("complex_chunk must be a one-dimensional array")
    if not np.issubdtype(values.dtype, np.number):
        raise BurstDecodeError("complex_chunk must be numeric")
    # Only a chunk that already is complex64 may skip the check: narrowing a
    # finite complex128 can overflow to inf.
    trusted = assume_finite and values.dtype == np.complex64
    converted = values.astype(np.complex64, copy=False)
    if not trusted and not all_finite(converted):
        raise BurstDecodeError("complex_chunk must contain only finite values")
    return converted


def _rebased(acquisition: AnyAcquisition, discarded: int) -> AnyAcquisition:
    """The same acquisition indexed into a buffer ``discarded`` samples shorter."""

    if isinstance(acquisition, V5Acquisition):
        return replace(
            acquisition,
            stf_start=acquisition.stf_start - discarded,
            ltf_start=acquisition.ltf_start - discarded,
        )
    return replace(
        acquisition,
        preamble_start=acquisition.preamble_start - discarded,
        useful_start=acquisition.useful_start - discarded,
    )


# Kept for callers of the old private name.
_separated_candidates = separated_candidates
