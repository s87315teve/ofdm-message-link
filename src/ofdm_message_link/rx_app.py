"""Receive-only demo app: watch messages arrive, or not arrive.

Run this in one terminal and ``tx_app`` in another.  Every delivered message
is also forwarded to a localhost UDP port, so any other program can consume
them without going through the window::

    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 52002))
    while True:
        data, _ = sock.recvfrom(65535)
        print(data.decode(errors="replace"))

One-way loss is reported honestly.  A gap in the PHY sequence number means a
burst did not arrive intact, and on a link with no return path there is no way
to tell a preamble that was never detected from a payload that failed its CRC.
Both are counted as missing and neither can be recovered.
"""

from __future__ import annotations

import argparse
import functools
import json
import socket
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import asdict
from typing import Protocol

import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets

from ofdm_link.phy.long_stream import LISTENING_AGAIN
from ofdm_link.phy.mcs_table import McsTableEntry, McsTableError, describe_mcs_entry, mcs_entry
from ofdm_link.phy.streaming import peak_amplitude
from ofdm_link.runtime.segment_decode_pool import (
    DECODING_STOPPED,
    DecodePoolClosed,
    DecodePoolError,
)

from . import dashboard_widgets as widgets
from . import log_limits, options, qt_runtime
from .dashboard import RxDashboard, RxView, rx_light
from .la.api import BurstReport, RxHealth
from .link import MessageReceiver, RateMeter, ReceivedMessage
from .plots import ConstellationPlot, PlotBuffers, SpectrumPlot, TrendPlot
from .radio_panel import RadioPanel
from .transport import DEFAULT_RX_RECV_FRAMES, ReceiveFeed, set_transport_gain

_LATENCY_HISTORY = 64
# |I| or |Q| at or above this fraction of full scale counts as clipping: 1900
# of the Pluto's 2048 LSB, i.e. within 0.6 dB of the ADC rails.
CLIPPING_LEVEL = 1900.0 / 2048.0


class ReceiveObserver(Protocol):
    """Sees what each received chunk produced; called on the rx-worker thread.

    ``snrs`` is the preamble SNR of every peer burst accepted in the chunk:
    the receiver's ``drain_peer_snr_db``, which leaves out the node's own
    leakage (bursts the control handler or the own seed range dropped), so
    it never reaches the report to the peer.  A receiver without that method
    gives every preamble acquired.  ``bursts`` are the reports of the DATA
    bursts accepted.  Keep it cheap: it runs between two chunks of a live
    radio.
    """

    def on_receive(
        self,
        now: float,
        *,
        snrs: tuple[float, ...],
        bursts: tuple[BurstReport, ...],
        health: RxHealth,
    ) -> None: ...


class _Bridge(QtCore.QObject):
    """Qt signal carrier for the receive worker thread."""

    message = QtCore.pyqtSignal(object)
    level = QtCore.pyqtSignal(float)
    failed = QtCore.pyqtSignal(str)
    # Preamble SNR in dB of each burst acquired, decoded or not.
    link_snr = QtCore.pyqtSignal(object)


# A receive feed is at least this many samples when the transport has them
# queued; a short chunk waits at most MAX_MERGE_WAIT_S for the rest.  The
# defaults of ReceiveFeed; --rx-min-feed-samples / --rx-max-merge-wait-ms and
# acceleration.rx_min_feed_samples / rx_max_merge_wait_ms change them.
MIN_FEED_SAMPLES = ReceiveFeed().min_samples
MAX_MERGE_WAIT_S = ReceiveFeed().max_wait_s
# How long a detach or stop waits for the bursts still being decoded, and how
# long it waits for the receive thread to have done that.  With the pool's
# own close, a stop stays inside the engine's stop timeout even if a worker hangs.
_FINISH_DECODING_S = 1.5
_FINISH_WAIT_S = _FINISH_DECODING_S + 1.0


class ReceiveWorker:
    """Pull sample chunks from the transport and decode them continuously."""

    def __init__(
        self,
        receiver: MessageReceiver,
        bridge: _Bridge,
        plot_buffers: PlotBuffers | None = None,
        *,
        egress: EgressForwarder | None = None,
        observer: ReceiveObserver | None = None,
        min_feed_samples: int = MIN_FEED_SAMPLES,
        max_merge_wait_s: float = MAX_MERGE_WAIT_S,
    ) -> None:
        if type(min_feed_samples) is not int or min_feed_samples < 0:
            raise ValueError("min_feed_samples must be a non-negative integer")
        if not 0.0 <= max_merge_wait_s <= 0.1:
            raise ValueError("max_merge_wait_s must be in [0, 0.1] s")
        self._min_feed_samples = min_feed_samples
        self._max_merge_wait_s = float(max_merge_wait_s)
        self._receiver = receiver
        self._observer = observer
        self._clipping_seen = False
        self._backpressure_waits = 0
        # Forwarded from this thread, not the window's, so a busy event loop
        # never delays an application datagram.
        self._egress = egress
        self._source = None
        self._lock = threading.Lock()
        self._bridge = bridge
        self._plot_buffers = plot_buffers if plot_buffers is not None else PlotBuffers()
        self._stop = threading.Event()
        self._attached = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_level = 0.0
        self._event_flush_reported = False
        # Set once, when the decode pool has failed: nothing is decoded after.
        self._decode_failure: str | None = None
        self._finish_wanted = threading.Event()
        self._finished = threading.Event()
        # A detach already waited its full time for this thread.
        self._finish_timed_out = False

    @property
    def stats(self):
        return self._receiver.stats

    @property
    def source(self):
        with self._lock:
            return self._source

    @property
    def egress_datagrams(self) -> int:
        return 0 if self._egress is None else self._egress.datagrams

    @property
    def decode_failure(self) -> str | None:
        """Why decoding stopped for good; None while it runs."""

        return self._decode_failure

    def decoder_snapshot(self):
        return self._receiver.decoder_snapshot()

    def set_gain(self, gain_db: float) -> float:
        """Change the running radio's receive gain; returns the readback."""

        return set_transport_gain(self.source, gain_db)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="rx-worker", daemon=True)
        self._thread.start()

    def attach(self, source) -> None:
        """Start one transport and decode from it until it is detached."""

        # A source that can batch in its own pipeline (UHD: GNU Radio groups
        # samples before the Python sink) learns the feed before it starts.
        configure = getattr(source, "set_receive_feed", None)
        if callable(configure):
            configure(ReceiveFeed(self._min_feed_samples, self._max_merge_wait_s))
        source.start()
        # Device times count from this stream's first sample (UHD only).
        set_clock = getattr(self._receiver, "set_device_clock", None)
        if callable(set_clock):
            set_clock(getattr(source, "device_time_at", None))
        self._finish_timed_out = False
        with self._lock:
            self._source = source
        # The radio is already streaming; a worker still asleep in its idle
        # poll would leave the first ~0.1 s of samples to fill every buffer.
        self._attached.set()

    def attach_from(self, factory) -> str:
        source = factory()
        self.attach(source)
        return source.description

    def detach(self) -> None:
        with self._lock:
            source, self._source = self._source, None
        if source is not None:
            source.stop()
            self._wait_for_decoding()

    def _wait_for_decoding(self) -> None:
        """Let the receive thread deliver what is still being decoded (bounded)."""

        thread = self._thread
        if thread is None or not thread.is_alive() or self._decode_failure is not None:
            return
        self._finished.clear()
        self._finish_wanted.set()
        self._attached.set()
        self._finish_timed_out = not self._finished.wait(_FINISH_WAIT_S)

    def _run(self) -> None:
        # An engine child's bridge batches its events (engine._EventSink):
        # send them once per iteration.  The flush at the top of the loop
        # ends the previous iteration, whichever ``continue`` ended it.
        flush = getattr(self._bridge, "flush_events", None) or (lambda: None)
        while not self._stop.is_set():
            try:
                flush()
            except Exception as error:
                self._event_flush_failed(error)
            # Here, on this thread, between two feeds: a detach that timed out
            # is finished before the first feed of a new session.
            if self._finish_wanted.is_set():
                self._finish_decoding()
            source = self.source
            if source is None:
                self._attached.wait(0.1)
                self._attached.clear()
                continue
            chunk = self._next_chunk(source)
            if chunk is None:
                self._deliver(getattr(self._receiver, "release_held", tuple)())
                continue
            now = time.monotonic()
            if now - self._last_level > 0.25:
                self._last_level = now
                power = float(np.mean(np.abs(chunk) ** 2))
                self._bridge.level.emit(
                    10.0 * np.log10(power) if power > 0.0 else -200.0
                )
            try:
                # A source that guarantees finite samples (finite_samples)
                # spares the decoder its finite check of every chunk.
                if getattr(source, "finite_samples", False) is True:
                    delivered = self._receiver.feed(chunk, assume_finite=True)
                else:
                    delivered = self._receiver.feed(chunk)
            except DecodePoolClosed as error:  # stop() ended the wait: no failure
                self._closed_by_stop(error)
                break
            except DecodePoolError as error:
                self._decoding_failed(error)
                self._discard_samples(flush)
                break
            except Exception as error:  # surfaced in the window, never silent
                self._bridge.failed.emit(f"{type(error).__name__}: {error}")
                continue
            self._plot_buffers.set_samples(chunk)
            drain_snr = getattr(self._receiver, "drain_link_snr_db", None)
            snrs = () if drain_snr is None else drain_snr()
            if snrs:
                self._bridge.link_snr.emit(snrs)
            observations = self._receiver.drain_observations()
            for observation in observations:
                self._plot_buffers.add_symbols(
                    observation.payload_symbols,
                    context=observation,
                )
            for message in delivered:
                if self._egress is not None:
                    self._egress.forward(message.message.payload)
                self._bridge.message.emit(message)
            drain_errors = getattr(self._receiver, "drain_decode_errors", None)
            errors = () if drain_errors is None else drain_errors()
            if errors:
                # The bursts are already counted as payload failures and the
                # stream goes on; say why, once per feed, as for an inline error.
                self._bridge.failed.emit(
                    f"decode worker raised on {len(errors)} burst(s): {errors[-1]}"
                )
            long_rx_error = getattr(self._receiver, "take_long_rx_error", lambda: None)()
            if long_rx_error is not None:
                self._bridge.failed.emit(long_rx_error)
            if self._observer is not None:
                try:
                    self._notify_observer(source, chunk, snrs)
                except Exception as error:  # surfaced in the window, never silent
                    self._bridge.failed.emit(f"observer {type(error).__name__}: {error}")
        self._finish_decoding(final=True)
        try:
            flush()
        except Exception as error:
            self._event_flush_failed(error)

    def _deliver(self, delivered) -> None:
        for message in delivered:
            if self._egress is not None:
                self._egress.forward(message.message.payload)
            self._bridge.message.emit(message)

    def _closed_by_stop(self, error: DecodePoolClosed) -> None:
        try:
            self._deliver(error.delivered)
            if error.unfinished:
                self._bridge.failed.emit(
                    f"{error.unfinished} burst(s) still decoding at stop were dropped"
                )
        except Exception as failure:
            self._event_flush_failed(failure)

    def _finish_decoding(self, *, final: bool = False) -> None:
        """On the receive thread: deliver the bursts still being decoded, bounded.

        What has not finished in time stays in flight for the next session,
        unless this is the ``final`` call: then the bursts that did finish go
        out, in stream order, past the ones that did not.
        """

        self._finish_wanted.clear()
        flush = getattr(self._receiver, "flush", None)
        try:
            if flush is not None and self._decode_failure is None:
                try:
                    self._deliver(flush(_FINISH_DECODING_S))
                except TimeoutError:
                    self._deliver(self._receiver.collect())
                    if final:
                        # What did finish goes out first: the report may fail.
                        delivered, unfinished = self._receiver.give_up_decoding()
                        self._deliver(delivered)
                        if unfinished:
                            self._bridge.failed.emit(
                                f"{unfinished} burst(s) still decoding at stop were dropped"
                            )
        except DecodePoolClosed as error:
            self._closed_by_stop(error)
        except DecodePoolError as error:
            self._decoding_failed(error)
        except Exception as error:  # surfaced in the window, never silent
            try:
                self._bridge.failed.emit(f"{type(error).__name__}: {error}")
            except Exception as failure:
                self._event_flush_failed(failure)
        finally:
            # A detach: a new radio's samples do not continue this stream.
            end_of_stream = getattr(self._receiver, "end_of_stream", None)
            if not final and end_of_stream is not None:
                end_of_stream()
            self._finish_timed_out = False
            self._finished.set()

    def _decoding_failed(self, error: DecodePoolError) -> None:
        """The pool is gone: deliver what it had decoded and say so, once."""

        first = self._decode_failure is None
        if first:
            self._decode_failure = str(error)
        try:
            self._deliver(error.delivered)
            if first:
                self._bridge.failed.emit(f"{DECODING_STOPPED}{error}")
        except Exception as failure:
            self._event_flush_failed(failure)

    def _discard_samples(self, flush) -> None:
        """After a decode failure: keep the transport's queue moving, decode nothing."""

        while not self._stop.is_set():
            try:
                flush()
            except Exception as error:
                self._event_flush_failed(error)
            source = self.source
            if source is None:
                self._attached.wait(0.1)
                self._attached.clear()
                continue
            source.recv(0.2)

    def _event_flush_failed(self, error: Exception) -> None:
        """Events that cannot be sent must not end the receive thread.

        Reported once, as an event and on stderr: the event may travel the
        very channel that is failing.
        """

        if self._event_flush_reported:
            return
        self._event_flush_reported = True
        text = f"event flush failed: {type(error).__name__}: {error}"
        print(f"[rx] {text}", file=sys.stderr, flush=True)
        try:
            self._bridge.failed.emit(text)
        except Exception:
            pass

    def _next_chunk(self, source):
        """One transport chunk, merged with the ones queued behind it up to a minimum size.

        Without batching in the transport, a B210 at 5 MS/s hands the sink a
        few thousand samples per call, and each feed pays a fixed cost (a whole
        acquisition pass, the pool handoff) whatever its size: offline,
        2560-sample feeds cost the receive owner 14% more than 8192-sample
        ones (cpp_eval phase 2, E3, n=2).  So chunks already queued are taken
        at once, and a short one waits at most ``max_merge_wait_s`` (2 ms) for
        more.  A source that already batches for this feed (``ingest_multiple``
        above 1, see :meth:`attach`) has waited for its N samples already, so
        its chunk is not waited on again; only chunks already queued are merged
        (see :meth:`_merge_wait`).  The samples and their order are unchanged; only
        the feed boundaries move.
        """

        chunk = source.recv(0.2)
        if chunk is None or self._min_feed_samples <= 0 or chunk.size >= self._min_feed_samples:
            return chunk
        parts = [chunk]
        total = int(chunk.size)
        deadline = time.monotonic() + self._merge_wait(source)
        while total < self._min_feed_samples and not self._stop.is_set():
            more = source.recv(max(0.0, deadline - time.monotonic()))
            if more is None:
                break
            parts.append(more)
            total += int(more.size)
        return parts[0] if len(parts) == 1 else np.concatenate(parts)

    def _merge_wait(self, source) -> float:
        """How long a short chunk may wait for more (after the first ``recv``).

        Without batching in the source, ``max_merge_wait_s``.  A source that
        batches (``ingest_multiple`` above 1) has already waited for its N
        samples in GNU Radio, so it is never waited on again: its feeds are N
        = min(``min_feed_samples``, ``max_merge_wait_s`` of samples, its chunk
        cap), plus whatever is already queued.  Waiting for the next N would
        take N / fs, which the rest of the wait never covers once N is set by
        the wait or the cap.
        """

        multiple = getattr(source, "ingest_multiple", 1)
        if isinstance(multiple, int) and multiple > 1:
            return 0.0
        return self._max_merge_wait_s

    def _notify_observer(self, source, chunk, snrs: tuple[float, ...]) -> None:
        assert self._observer is not None
        drain_peer = getattr(self._receiver, "drain_peer_snr_db", None)
        if drain_peer is not None:
            snrs = drain_peer()
        # Per feed, like decode_backlog: a feed is one transport chunk or several
        # merged (_next_chunk), and a sample that clips in any of them is in it.
        # The only consumer, the feedback reporter, ORs it over its window.
        peak = peak_amplitude(np.asarray(chunk))
        self._clipping_seen = peak is not None and peak >= CLIPPING_LEVEL
        self._observer.on_receive(
            time.monotonic(),
            snrs=tuple(snrs),
            bursts=self._receiver.drain_burst_reports(),
            health=self._health(source),
        )

    def _health(self, source) -> RxHealth:
        """Receiver health for the observer.

        The totals are cumulative; ``clipping_seen`` and ``decode_backlog``
        describe this feed only (one transport chunk, or the short chunks
        merged into it; see :meth:`_next_chunk`).
        """

        snapshot = self._receiver.decoder_snapshot()
        transport = source.snapshot() if hasattr(source, "snapshot") else {}
        overflow = int(transport.get("rx_overflow_events", 0) or 0) + int(
            transport.get("chunks_dropped_overflow", 0) or 0
        )
        backlog = False
        pool = getattr(self._receiver, "decode_pool_snapshot", lambda: None)()
        if pool is not None:
            backlog = (
                pool.backpressure_waits > self._backpressure_waits
                or pool.in_flight >= pool.max_in_flight
            )
            self._backpressure_waits = pool.backpressure_waits
        return RxHealth(
            overflow_total=overflow,
            header_fail_total=snapshot.header_decode_failure,
            fcs_fail_total=snapshot.psdu_fcs_failures,
            clipping_seen=self._clipping_seen,
            decode_backlog=backlog,
        )

    def stop(self) -> None:
        self._stop.set()
        self._attached.set()
        if self._thread is not None:
            self._thread.join(timeout=0.1 if self._finish_timed_out else _FINISH_WAIT_S)
            if self._thread.is_alive():
                # Still in a feed, waiting on a worker: stopping the workers
                # ends that wait, and the thread leaves on its own.
                interrupt = getattr(self._receiver, "interrupt_decoding", None)
                if interrupt is not None:
                    interrupt()
                self._thread.join(timeout=1.0)
            self._thread = None
        self.detach()
        if self._egress is not None:
            self._egress.close()
        close = getattr(self._receiver, "close", None)
        if callable(close):
            close()


class EgressForwarder:
    """Forward every delivered message to a localhost UDP consumer."""

    def __init__(self, host: str, port: int) -> None:
        self._address = (host, int(port))
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.datagrams = 0

    @property
    def address(self) -> str:
        return f"{self._address[0]}:{self._address[1]}"

    def forward(self, payload: bytes) -> None:
        try:
            self._socket.sendto(payload, self._address)
            self.datagrams += 1
        except OSError:
            # Nothing is listening yet; that is the normal case and is not an
            # error in the radio path.
            pass

    def close(self) -> None:
        self._socket.close()


class ReceiveWindow(QtWidgets.QWidget):
    """The receive demo window."""

    def __init__(
        self,
        resolved: options.ResolvedOptions,
        egress_address: tuple[str, int],
        *,
        build_source,
        radio_panel: RadioPanel | None = None,
        ui_fps: int = options.DEFAULT_UI_FPS,
        log_lines: int = options.DEFAULT_LOG_LINES,
        stats_log=None,
        process_engine: bool = False,
        decode_workers: int = 1,
        ready_file: str | None = None,
    ) -> None:
        super().__init__()
        self._log_lines = log_lines
        self._stats_log = stats_log
        self._resolved = resolved
        self._build_source = build_source
        self._panel = radio_panel
        self._ready_file = ready_file
        self._bridge = _Bridge()
        self._plot_buffers = PlotBuffers()
        self._egress_address = f"{egress_address[0]}:{egress_address[1]}"
        if process_engine:
            from .engine import ProcessReceiveWorker

            # build_source must be picklable here: it runs in the child.
            self._worker = ProcessReceiveWorker(
                resolved.profile,
                self._bridge,
                self._plot_buffers,
                egress_address=egress_address,
                ui_fps=ui_fps,
                decode_workers=decode_workers,
                cpu_cores=resolved.cpu_cores,
                receive_feed=resolved.receive_feed,
            )
        else:
            self._worker = ReceiveWorker(
                MessageReceiver(resolved.profile, decode_workers=decode_workers),
                self._bridge,
                self._plot_buffers,
                egress=EgressForwarder(*egress_address),
                min_feed_samples=resolved.receive_feed.min_samples,
                max_merge_wait_s=resolved.receive_feed.max_wait_s,
            )
        self._sample_rate = float(resolved.profile.sample_rate)
        self._started = time.monotonic()
        # elapsed_s in --stats-log counts from here and ignores Reset stats.
        self._opened = self._started
        self._goodput_now = RateMeter()
        self._latencies: deque[float] = deque(maxlen=_LATENCY_HISTORY)
        self._evms: deque[float] = deque(maxlen=_LATENCY_HISTORY)
        self._snrs: deque[float] = deque(maxlen=_LATENCY_HISTORY)
        self._same_clock_domain: bool | None = None
        self._bursts_seen = 0
        self._mcs_counts: Counter[int] = Counter()
        self._last_mcs = None
        self._last_burst_at: float | None = None
        self._level_dbfs: float | None = None
        self._level_floor_dbfs: float | None = None
        self._level_peak_dbfs: float | None = None
        self._dashboard = RxDashboard()
        self._last_view: RxView | None = None

        self.setWindowTitle("OFDM message link - receiver")
        self.resize(1120, 840)
        self._build_ui()

        self._bridge.message.connect(self._on_message)
        self._bridge.level.connect(self._on_level)
        self._bridge.failed.connect(self._on_failed)
        self._bridge.link_snr.connect(self._on_link_snr)

        self._worker.start()
        self._status.setText(f"forwarding delivered messages to {self._egress_address}")

        if self._panel is None:
            description = self._worker.attach_from(functools.partial(self._build_source, None))
            options.mark_ready(self._ready_file, description)
        else:
            self._panel.startRequested.connect(self._start_radio)
            self._panel.stopRequested.connect(self._stop_radio)
            self._panel.gainChangeRequested.connect(self._change_gain)

        self._plot_timer = QtCore.QTimer(self)
        self._plot_timer.timeout.connect(self._refresh_plots)
        self._plot_timer.start(max(1, round(1000 / ui_fps)))
        self._stats_timer = QtCore.QTimer(self)
        self._stats_timer.timeout.connect(self._refresh_stats)
        self._stats_timer.start(500)

    # -- radio lifecycle --------------------------------------------------

    def _start_radio(self, selection) -> None:
        if self._panel is None:
            return
        self._panel.set_running(True, f"starting {selection.describe()}\u2026")
        QtWidgets.QApplication.processEvents()
        try:
            description = self._worker.attach_from(
                functools.partial(self._build_source, selection)
            )
        except Exception as error:
            self._panel.set_running(False, f"{type(error).__name__}: {error}")
            self._status.setText(f"radio did not start: {error}")
            self._refresh_tab_collapse()
            return
        self._sample_rate = float(selection.sample_rate)
        self._panel.set_running(True, f"receiving on {description}")
        self._status.setText(f"RADIO ON - {selection.describe()}")
        options.mark_ready(self._ready_file, selection.describe())
        self._refresh_tab_collapse()

    def _change_gain(self, gain_db: float) -> None:
        """Apply a gain the operator changed while the radio runs."""

        try:
            self._worker.set_gain(self._panel.device_gain_db(gain_db))
        except Exception as error:
            self._panel.show_status(f"gain change failed: {error}", error=True)
            return
        self._panel.show_status(f"RX gain set to {gain_db:g} dB while receiving")

    def _stop_radio(self) -> None:
        options.clear_ready(self._ready_file)
        self._worker.detach()
        if self._panel is not None:
            self._panel.set_running(False, "radio stopped")
        self._status.setText("radio stopped")
        self._refresh_tab_collapse()

    def _build_ui(self) -> None:
        """Top: evidence line, cards, light and 60 s trend.  Below: tabs."""

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(4)
        layout.addWidget(widgets.one_line_banner(options.evidence_banner(self._resolved)))

        # In a widget, not a bare layout, so a short window can fold it.
        self._cards = QtWidgets.QWidget()
        cards = QtWidgets.QHBoxLayout(self._cards)
        cards.setContentsMargins(0, 0, 0, 0)
        self._goodput_card = widgets.Card("Goodput (2 s)")
        self._loss_card = widgets.Card("Loss (10 s)")
        self._snr_card = widgets.Card("SNR (2 s)")
        self._mcs_card = widgets.Card("MCS")
        for card in (self._goodput_card, self._loss_card, self._snr_card, self._mcs_card):
            cards.addWidget(card)
        self._light_card = widgets.LightCard("Link")
        self._light_card.set_light(
            rx_light(now=0.0, last_burst_at=None, loss_10s=None, snr_2s=None, mcs_index=None)
        )
        cards.addWidget(self._light_card, stretch=1)
        self._reset_button = widgets.reset_button()
        self._reset_button.clicked.connect(self._reset_stats)
        cards.addWidget(self._reset_button)
        layout.addWidget(self._cards)

        self._trend = TrendPlot(
            "Last 60 s (red: bursts missing)",
            primary_label="Goodput",
            primary_scale=1e6,
            primary_unit="Mbit/s",
            secondary_label="SNR",
            secondary_unit="dB",
        )
        layout.addWidget(self._trend, stretch=1)

        self._tabs = widgets.tab_area()
        layout.addWidget(self._tabs, stretch=3)

        signal = QtWidgets.QWidget()
        signal_layout = QtWidgets.QVBoxLayout(signal)
        plots = QtWidgets.QHBoxLayout()
        self._constellation = ConstellationPlot("Post-equalization payload symbols (live)")
        plots.addWidget(self._constellation, stretch=1)
        self._spectrum = SpectrumPlot("Received spectrum")
        plots.addWidget(self._spectrum, stretch=1)
        signal_layout.addLayout(plots, stretch=1)
        self._level_text = QtWidgets.QLabel()
        self._level_text.setFont(QtGui.QFont("Monospace", 9))
        signal_layout.addWidget(self._level_text)
        self._tabs.addTab(signal, "Signal")

        self._decode_text = widgets.monospace_view()
        self._tabs.addTab(self._decode_text, "Decode")

        hardware = QtWidgets.QWidget()
        hardware_layout = QtWidgets.QVBoxLayout(hardware)
        hardware_layout.addWidget(_profile_label(self._resolved))
        if self._panel is not None:
            hardware_layout.addWidget(self._panel)
        self._hardware_text = widgets.monospace_view()
        hardware_layout.addWidget(self._hardware_text, stretch=1)
        self._hardware_text.setMinimumHeight(200)
        hardware_page = widgets.scroll_page(hardware)
        self._tabs.addTab(hardware_page, "Hardware")

        self._log = widgets.monospace_view()
        self._log.setMaximumBlockCount(self._log_lines)
        self._tabs.addTab(self._log, "Log")
        if self._panel is not None and not self._panel_auto_starts():
            # Nothing runs until a device is chosen, and that is on this tab.
            self._tabs.setCurrentWidget(hardware_page)

        self._status = QtWidgets.QLabel()
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

    def _panel_auto_starts(self) -> bool:
        return bool(getattr(self._panel, "_auto_start", False))

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(event)
        self._refresh_tab_collapse()

    def _refresh_tab_collapse(self) -> None:
        widgets.apply_tab_collapse(
            self,
            self._tabs,
            choosing_radio=widgets.choosing_radio(self._panel),
            live_view=(self._cards, self._trend),
        )

    def _record_burst(self, observation) -> None:
        """Record the quality and actual header-selected MCS of one burst."""

        self._bursts_seen += 1
        self._last_burst_at = time.monotonic()
        self._dashboard.observe_burst(self._last_burst_at)
        entry = _entry_or_none(observation.mcs_index)
        if entry is not None:
            self._mcs_counts[entry.index] += 1
            self._last_mcs = entry
        if observation.evm is not None:
            self._evms.append(observation.evm)

    def _on_link_snr(self, values) -> None:
        """Record the preamble SNR of bursts acquired, including lost ones."""

        now = time.monotonic()
        for value in values:
            self._dashboard.observe_snr(now, value)
            self._snrs.append(value)

    def _on_message(self, received: ReceivedMessage) -> None:
        if received.latency_s is not None:
            self._latencies.append(received.latency_s)
        self._same_clock_domain = received.same_clock_domain

        stamp = time.strftime("%H:%M:%S")
        latency = (
            f"{received.latency_s * 1000:7.1f} ms"
            if received.latency_s is not None
            else "      n/a"
        )
        index = "?" if received.mcs_index is None else str(received.mcs_index)
        qt_runtime.append_line_following_tail(
            self._log,

            f"{stamp}  seq {received.sequence:5d}  "
            f"MCS {index} wire v{received.wire_version}  "
            f"{len(received.message.payload):6d} B  "
            f"{received.message.fragment_count} frag  "
            f"lat {latency}  {qt_runtime.preview_payload(received.message.payload)}"
        )

    def _on_level(self, dbfs: float) -> None:
        """Track the received level, and the quietest and loudest seen.

        The spread between them is what tells an operator whether this antenna
        port hears the transmitter at all: a port with nothing connected sits
        at its noise floor and never moves.  Finding that out by reading a
        number beats finding it out by wondering why nothing decodes.
        """

        self._level_dbfs = dbfs
        self._level_floor_dbfs = (
            dbfs if self._level_floor_dbfs is None else min(self._level_floor_dbfs, dbfs)
        )
        self._level_peak_dbfs = (
            dbfs if self._level_peak_dbfs is None else max(self._level_peak_dbfs, dbfs)
        )

    def _refresh_plots(self) -> None:
        snapshot = self._plot_buffers.snapshot()
        if snapshot.samples is not None:
            self._spectrum.set_samples(snapshot.samples, sample_rate=self._sample_rate)
        for batch in snapshot.symbols:
            self._constellation.add_symbols(
                batch.values,
                modulation=batch.context.modulation,
            )
            self._record_burst(batch.context)
        self._spectrum.refresh()
        self._constellation.refresh()

    def _on_failed(self, message: str) -> None:
        again = message == LISTENING_AGAIN
        self._status.setText(message if again else f"receive error: {message}")

    def _decode_failure_text(self) -> str | None:
        return getattr(self._worker, "decode_failure", None)

    def _counters(self, stats) -> dict[str, int]:
        """Every cumulative counter the dashboard windows over."""

        counters = {key: int(value) for key, value in asdict(stats).items()}
        decoder = self._worker.decoder_snapshot()
        if decoder is not None:
            counters.update({key: value for key, value in asdict(decoder).items()
                             if isinstance(value, int)})
        return counters

    def _refresh_stats(self) -> None:
        stats = self._worker.stats
        source = self._worker.source
        now = time.monotonic()
        self._goodput_now.update(now, stats.message_bytes_delivered)
        view = self._dashboard.refresh(
            now,
            self._counters(stats),
            mcs_index=None if self._last_mcs is None else self._last_mcs.index,
        )
        self._last_view = view
        self._show_cards(view)
        self._trend.set_points(view.trend)
        snapshot = None if source is None else source.snapshot()
        if self._tabs.isVisible():
            self._level_text.setText(self._level_rows())
            qt_runtime.set_text_preserving_scroll(
                self._decode_text,
                follow_tail=False,
                text=self._decode_rows(stats, view, now),
            )
            qt_runtime.set_text_preserving_scroll(
                self._hardware_text,
                follow_tail=False,
                text=self._hardware_rows(source, snapshot),
            )
        failure = self._decode_failure_text()
        if failure is not None:
            # Stays up: receiving has stopped until the program is restarted.
            self._status.setText(f"decoding stopped: {failure}; restart to receive again")
        if self._stats_log is not None:
            self._write_stats_log(stats, snapshot, view)

    def _show_cards(self, view: RxView) -> None:
        self._goodput_card.set_value(
            f"{view.goodput_bps / 1e6:.3f}", "Mbit/s delivered to UDP"
        )
        if view.loss_10s is None:
            self._loss_card.set_value("\u2014", "no bursts expected")
        else:
            missing = view.recent.get("missing_bursts", 0)
            self._loss_card.set_value(f"{view.loss_10s * 100:.2f} %", f"{missing} bursts missing")
        if view.snr_2s is None:
            self._snr_card.set_value("\u2014", "no burst in 2 s")
        else:
            self._snr_card.set_value(f"{view.snr_2s:.1f} dB", "every burst, lost ones too")
        if self._last_mcs is None:
            self._mcs_card.set_value("\u2014", "from burst header")
        else:
            self._mcs_card.set_value(
                f"MCS {self._last_mcs.index}",
                describe_mcs_entry(self._last_mcs).split(" \u2014 ", 1)[-1],
            )
        self._light_card.set_light(view.light)

    def _reset_stats(self) -> None:
        """Zero what this window shows; the radio and the log are untouched."""

        stats = self._worker.stats
        now = time.monotonic()
        self._dashboard.reset(now, self._counters(stats))
        self._goodput_now = RateMeter()
        self._started = now
        self._latencies.clear()
        self._evms.clear()
        self._snrs.clear()
        self._mcs_counts.clear()
        self._level_floor_dbfs = self._level_dbfs
        self._level_peak_dbfs = self._level_dbfs
        self._trend.set_points(())
        self._status.setText("stats reset; the radio kept running")
        if self._stats_log is not None:
            self._stats_log.write(
                json.dumps(
                    {
                        "event": "reset",
                        "monotonic_s": now,
                        "receiver": asdict(stats),
                    }
                )
                + "\n"
            )
            self._stats_log.flush()

    def _decode_rows(self, stats, view: RxView, now: float) -> str:
        recent, totals = view.recent, view.totals
        elapsed = max(now - self._started, 1e-9)

        def row(label: str, key: str, note: str = "") -> str:
            return f"{label:<22}{recent.get(key, 0):>12d}{totals.get(key, 0):>14d}   {note}"

        rows = [
            f"{'':<22}{'last 10 s':>12}{'since reset':>14}",
            "decode funnel:",
            row("  detected", "detected_burst_candidates"),
            row("  header OK", "header_decode_success"),
            row("  header failed", "header_decode_failure"),
            row("  payload attempts", "payload_decode_attempts"),
            row("  CRC failures", "crc_failures"),
            row("  valid", "valid_decoded_bursts"),
            "",
            "v5 aggregates:",
            row("  PSDUs received", "psdus_received"),
            row("  PSDU FCS failed", "psdus_fcs_failed", "good subframes still delivered"),
            row("  subframes OK", "subframes_ok"),
            row("  subframes CRC bad", "subframes_bad", "each one a sequence gap"),
            row("  bad delimiters", "bad_delimiters"),
            row("  delimiter resyncs", "delimiter_resyncs"),
            "",
            row("frames decoded", "bursts_decoded", "one per datagram; a v5 burst carries several"),
            row("frames missing", "missing_bursts",
                "undetected preamble or failed CRC; indistinguishable one-way"),
            row("sequence gaps", "sequence_gaps"),
            row("foreign bursts", "foreign_bursts", "valid CRC, not this demo's format"),
            row("incomplete messages", "incomplete_messages_dropped", "dropped, never repaired"),
            row("messages delivered", "messages_delivered"),
            row("application bytes", "message_bytes_delivered"),
            "",
            f"burst loss ratio     {stats.burst_loss_ratio * 100:10.2f} %"
            "   (since start, cumulative)",
            f"delivered goodput    {totals.get('message_bytes_delivered', 0) * 8 / elapsed:10.0f}"
            " bit/s   (average since reset)",
            f"mean EVM             {_mean(self._evms, '{:10.4f}')}",
            f"mean SNR             {_mean(self._snrs, '{:10.1f}')} dB"
            "   (preamble, last 64 bursts, lost ones included)",
            f"mean one-way latency {self._latency_text()}",
            f"last burst           {self._last_burst_text()}",
            f"last burst MCS       {self._last_mcs_text()}",
            *self._mcs_count_rows(),
        ]
        return "\n".join(rows)

    def _level_rows(self) -> str:
        return (
            f"rx level now {_dbfs(self._level_dbfs).strip()}   "
            f"quietest {_dbfs(self._level_floor_dbfs).strip()}   "
            f"loudest {_dbfs(self._level_peak_dbfs).strip()}   "
            f"spread {self._level_spread_text().strip()}"
        )

    def _hardware_rows(self, source, snapshot) -> str:
        if source is None or snapshot is None:
            return "radio        off (no radio started)"
        faults = snapshot.get("uhd_faults")
        rows = ["radio        ON", ""]
        if isinstance(faults, dict):
            rows.append("UHD faults:")
            rows += [
                f"  {key:<28} {value}" for key, value in faults.items() if key != "events"
            ]
        else:
            rows.append("UHD faults:  n/a for this transport")
        highlighted = (
            "rx_samples_lost",
            "rx_time_discontinuities",
            "queue_full_backpressure_events",
            "chunks_dropped_overflow",
            "engine_max_lag_ms",
            "engine_lag_spikes_over_20ms",
            "engine_dropped_display_events",
            "decode_pool",
        )
        rows += ["", "host path:"]
        rows += [f"  {key:<28} {snapshot[key]}" for key in highlighted if key in snapshot]
        rows.append(f"  {'udp egress datagrams':<28} {self._worker.egress_datagrams}")
        rows += ["", "transport:"]
        rows += [
            f"  {key:<28} {value}"
            for key, value in snapshot.items()
            if key not in highlighted and key != "uhd_faults"
        ]
        return "\n".join(rows)

    def _write_stats_log(self, stats, snapshot, view: RxView) -> None:
        """Append one JSON line so a scripted run can be measured headlessly."""

        transport = None
        if snapshot is not None:
            transport = {key: value for key, value in snapshot.items() if key != "readback"}
            faults = transport.get("uhd_faults")
            if isinstance(faults, dict):
                transport["uhd_faults"] = {k: v for k, v in faults.items() if k != "events"}
        decoder = self._worker.decoder_snapshot()
        record = {
            "monotonic_s": time.monotonic(),
            "elapsed_s": time.monotonic() - self._opened,
            "receiver": asdict(stats),
            "goodput_now_bps": self._goodput_now.bits_per_second,
            "decoder": None if decoder is None else asdict(decoder),
            "snr_method": "preamble",
            "mean_effective_snr_db": _mean_or_none(self._snrs),
            "egress_datagrams": self._worker.egress_datagrams,
            "decode_failure": self._decode_failure_text(),
            "transport": transport,
            # Dashboard view, added for the GUI; the fields above keep their
            # cumulative meaning even after Reset stats.
            "link_state": view.light.state,
            "link_reason": view.light.reason,
            "loss_10s": view.loss_10s,
            "snr_2s": view.snr_2s,
            "mcs_index": None if self._last_mcs is None else self._last_mcs.index,
        }
        self._stats_log.write(json.dumps(record, default=str) + "\n")
        self._stats_log.flush()

    def _last_burst_text(self) -> str:
        if self._last_burst_at is None:
            return "       none decoded yet"
        return f"{time.monotonic() - self._last_burst_at:10.1f} s ago"

    def _last_mcs_text(self) -> str:
        return "       none decoded yet" if self._last_mcs is None else describe_mcs_entry(
            self._last_mcs
        )

    def _mcs_count_rows(self) -> list[str]:
        if not self._mcs_counts:
            return ["decoded by MCS       none yet"]
        rows = ["decoded by MCS:"]
        for index, count in sorted(self._mcs_counts.items()):
            rows.append(f"  MCS {index:<2d} bursts {count:10d}")
        return rows

    def _level_spread_text(self) -> str:
        """How far the level moves, which is how you find the live antenna port."""

        if self._level_floor_dbfs is None or self._level_peak_dbfs is None:
            return "       n/a"
        spread = self._level_peak_dbfs - self._level_floor_dbfs
        verdict = "signal present" if spread >= 6.0 else "nothing heard yet on this port"
        return f"{spread:10.1f} dB  ({verdict})"

    def _latency_text(self) -> str:
        if self._same_clock_domain is False:
            return "       n/a   (transmitter is on another host; no shared clock)"
        if not self._latencies:
            return "       n/a"
        mean = sum(self._latencies) / len(self._latencies)
        return f"{mean * 1000:10.1f} ms  (same host, CLOCK_MONOTONIC)"

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # noqa: N802 (Qt override)
        self._plot_timer.stop()
        self._stats_timer.stop()
        self._worker.stop()
        options.clear_ready(self._ready_file)
        # Dropped, not only closed: a refresh already queued when the window
        # closes, or a second close, must find no log rather than a shut one.
        stats_log, self._stats_log = self._stats_log, None
        if stats_log is not None:
            stats_log.close()
        super().closeEvent(event)


def _entry_or_none(index: int | None) -> McsTableEntry | None:
    """Table entry of a decoded burst, or None when its header named none."""

    if index is None:
        return None
    try:
        return mcs_entry(index)
    except McsTableError:
        return None


def _dbfs(value: float | None) -> str:
    return "       n/a" if value is None else f"{value:10.1f} dBFS"


def _mean_or_none(values) -> float | None:
    return sum(values) / len(values) if values else None


def _mean(values, template: str) -> str:
    if not values:
        return "       n/a"
    return template.format(sum(values) / len(values))


def _profile_label(resolved: options.ResolvedOptions) -> QtWidgets.QLabel:
    described = resolved.profile.describe()
    text = (
        f"display hint only: {describe_mcs_entry(resolved.mcs_entry)} | "
        f"frame payload {described['frame_payload_bytes']} B | "
        "RX reads actual MCS/FEC/wire v1-v5 from each protected burst header; "
        f"only sample rate {resolved.profile.sample_rate / 1e6:g} MS/s must match"
    )
    label = QtWidgets.QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color:#9fb3c8; padding:2px;")
    return label


# Payload decode workers when neither --decode-workers nor
# acceleration.decode_workers gives a count.
DEFAULT_DECODE_WORKERS = 4


def _stats_log_max_mb(value: str) -> float:
    parsed = float(value)
    if not 0.0 <= parsed <= 1_000_000.0:
        raise argparse.ArgumentTypeError("must be 0 (no cap) or a positive size in MiB")
    return parsed


def _stats_log_backups(value: str) -> int:
    parsed = int(value)
    if not 0 <= parsed <= 100:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return parsed


def open_stats_log(args: argparse.Namespace) -> log_limits.RotatingLog | None:
    """The ``--stats-log`` file, capped at ``--stats-log-max-mb`` by rotation.

    Every line carries cumulative counters, so the newest line still gives the
    totals since the window opened after older lines have been rotated away.
    """

    if args.stats_log is None:
        return None
    return log_limits.RotatingLog(
        args.stats_log,
        max_bytes=log_limits.max_bytes_from_mb(args.stats_log_max_mb),
        backups=args.stats_log_backups,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ofdm-message-rx",
        description="One-way OFDM message receiver with a Qt demo window.",
    )
    options.add_common_arguments(parser, receiver_display_only=True)
    options.add_overload_argument(parser)
    app = parser.add_argument_group("receiver")
    app.add_argument(
        "--egress-host",
        default="127.0.0.1",
        help="forward delivered messages to this address (default: 127.0.0.1)",
    )
    app.add_argument(
        "--egress-port",
        type=int,
        default=options.DEFAULT_EGRESS_PORT,
        help=f"forward delivered messages to this port (default: {options.DEFAULT_EGRESS_PORT})",
    )
    app.add_argument(
        "--rx-recv-frames",
        type=options.rx_recv_frames,
        default=None,
        help=(
            "uhd transport only: UHD num_recv_frames, the USB receive buffer that "
            "absorbs host stalls; 0 keeps the UHD default of 16 (default: "
            f"{DEFAULT_RX_RECV_FRAMES} per 5 MS/s of sample rate, about 0.1 s)"
        ),
    )
    app.add_argument(
        "--engine",
        choices=("process", "thread"),
        default="process",
        help=(
            "process runs the radio, decoder and UDP egress in a child process so "
            "the GUI cannot stall them; thread keeps them in this process "
            "(default: process)"
        ),
    )
    app.add_argument(
        "--decode-workers",
        type=options.decode_workers_argument,
        default=None,
        metavar="N",
        help=(
            "payload decode worker processes, 1-64 (default: acceleration.decode_workers "
            f"in the configuration, else {DEFAULT_DECODE_WORKERS}); acquisition and "
            "headers stay on one owner. 1 keeps the original inline decoder"
        ),
    )
    options.add_receive_feed_arguments(app)
    app.add_argument(
        "--stats-log",
        default=None,
        metavar="PATH",
        help="append one JSON line of receiver and transport counters per stats refresh",
    )
    app.add_argument(
        "--stats-log-max-mb",
        type=_stats_log_max_mb,
        default=log_limits.DEFAULT_MAX_MB,
        metavar="MB",
        help=(
            "rotate the stats log to PATH.1 when it would pass this many MiB, so a "
            "long run cannot fill the disk; 0 lets it grow without limit "
            f"(default: {log_limits.DEFAULT_MAX_MB:g})"
        ),
    )
    app.add_argument(
        "--stats-log-backups",
        type=_stats_log_backups,
        default=log_limits.DEFAULT_BACKUPS,
        metavar="N",
        help=f"rotated stats logs to keep (default: {log_limits.DEFAULT_BACKUPS})",
    )
    app.add_argument(
        "--snr-db",
        type=float,
        default=None,
        help=(
            "udp transport only: add AWGN at this SNR so the demo shows a "
            "realistic constellation without a radio"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # With --engine thread the receive path runs here, so keep freed buffers.
    from ofdm_link.runtime.allocator import keep_freed_memory

    keep_freed_memory()
    resolved = options.resolve(args)
    options.resolve_decode_workers(args, resolved.config, DEFAULT_DECODE_WORKERS)
    if args.snr_db is not None and resolved.uses_radio:
        raise SystemExit("--snr-db applies to the udp transport only; the radio has a real channel")
    options.apply_performance_options(args)
    options.check_new_format(resolved)
    # After --cpu-affinity, so cpu_cores 0 counts the pinned CPUs.  Plots use
    # NumPy too; keep its BLAS pool from spinning idle cores.
    options.apply_cpu_budget(resolved, args)

    # The QApplication must stay referenced: collecting it before the first
    # QWidget is constructed aborts the process.
    application = qt_runtime.create_application()
    panel = (
        RadioPanel(
            direction="rx",
            center_frequency_hz=resolved.config.phy.center_frequency,
            sample_rate=resolved.config.phy.sample_rate,
            backend=resolved.transport,
            preferred_serial=args.serial,
            preferred_antenna=args.antenna or resolved.config.radio.rx_antenna,
            preferred_channel=args.channel,
            preferred_gain_db=args.gain,
            auto_start=args.auto_start,
        )
        if resolved.uses_radio
        else None
    )
    window = ReceiveWindow(
        resolved,
        (args.egress_host, args.egress_port),
        build_source=functools.partial(options.build_source, args, resolved),
        process_engine=args.engine == "process",
        decode_workers=args.decode_workers,
        radio_panel=panel,
        ui_fps=args.ui_fps,
        log_lines=args.log_lines,
        stats_log=open_stats_log(args),
        ready_file=args.ready_file,
    )
    return qt_runtime.run_window(window, application, args.geometry)


if __name__ == "__main__":
    raise SystemExit(main())
