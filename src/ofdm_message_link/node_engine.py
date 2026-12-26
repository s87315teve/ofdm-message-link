"""The radio side of ``node_app``: one child process transmits and receives at once.

A Pluto opens in one libiio context per process (a second one fails with
EBUSY), so both directions of a node live in one engine child.  The child
reuses everything the one-way apps run: :class:`~.tx_app.TransmitWorker`
and :class:`~.rx_app.ReceiveWorker`, the decode pool, UDP ingress and
egress, and :func:`~.engine._serve`.  What is new here:

* :class:`PlutoDuplexFactory` / :class:`UhdDuplexFactory` /
  :class:`UdpDuplexFactory`, picklable, build the sink and source in the
  child: on one :class:`~.pluto.SharedPlutoContext`, on the two front ends of
  one USRP B210, or as two UDP sample sockets (a radio-free duplex link on
  one PC);
* :class:`DutyCappedSink` keeps a Pluto's transmit duty at or below
  ``--tx-duty-cap`` (default 0.7), so USB 2.0 still carries the receive stream;
* :class:`NodeWorker` starts transmit first and receive second, and stops in
  the same order, so the TX attenuator is back at minimum output before the
  context goes away;
* the link controller (:class:`~.la.controller.LinkController`) is the
  transmit worker's burst policy, the receiver's control handler and the
  receive worker's observer;
* :class:`ProcessNodeWorker` is the parent's handle on the child.

engine.py itself does not change.
"""

from __future__ import annotations

import functools
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from ofdm_link.config import RetxConfig
from ofdm_link.runtime.gc_tuning import settle_after_startup

from .engine import (
    _ATTACH_TIMEOUT_S,
    _DETACH_TIMEOUT_S,
    _bound_numeric_threads,
    _EngineProcess,
    _EventSink,
    _serve,
    _Signal,
)
from .iq_record import NODE_EXIT, IqRecorder, IqRefused
from .la.control_mode import ControlModeSelector, ControlModeSettings
from .transport import ReceiveFeed, TransportError
from .tx_health import tx_health

SWITCH_INTERVAL_S = 0.002
_GAIN_TIMEOUT_S = 5.0
_IQ_START_TIMEOUT_S = 15.0
# How long a detach may wait, from its start, for a recording's last JSON.
_IQ_FINISH_S = 1.0
_SUBMIT_FAILURE_EVERY_S = 1.0


# --------------------------------------------------------------------------
# endpoints (built in the child)
# --------------------------------------------------------------------------


class DuplexEndpoint:
    """One node's sink and source, and the shared context under them if any."""

    def __init__(self, sink, source, *, shared=None, sample_rate: int | None = None,
                 description: str = "") -> None:
        self.sink = sink
        self.source = source
        self.shared = shared
        self._sample_rate = sample_rate
        self.description = description

    def open(self) -> None:
        """Set the shared sample rate once, before either transport starts."""

        if self.shared is not None:
            self.shared.configure(self._sample_rate)

    def close(self) -> None:
        if self.shared is not None:
            self.shared.close()

    def snapshot(self) -> dict[str, object] | None:
        return None if self.shared is None else self.shared.snapshot()


#: Highest TX duty at which a Pluto still receives 5 MS/s without overflows
#: (M0, experiments/duplex_fdd/results/usb*: 0.7 clean on both, 0.8 asked ->
#: TX reached 0.78 and one Pluto overflowed ~220 times a minute).
DEFAULT_PLUTO_DUTY_CAP = 0.7


class DutyCappedSink:
    """A sink that keeps its transmit duty at or below ``cap``.

    A Pluto's USB 2.0 link carries its 20 MB/s receive stream and transmit
    pushes up to a duty of about 0.7; above that the receiver overflows.  A
    burst may start no earlier than the previous start plus its airtime /
    ``cap``.  Idle time banks at most ``credit_s`` of earlier starts, so a
    short run of bursts after a pause is not held back.

    ``retry_failed_send`` (TransmitWorker) is the wrapped sink's, through
    ``__getattr__``: this send raises only when the wrapped one does.
    """

    def __init__(self, sink, cap: float, sample_rate: float, *, credit_s: float = 0.05,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not 0.0 < cap <= 1.0:
            raise ValueError("the duty cap must be in (0, 1]")
        self._sink = sink
        self._cap = float(cap)
        self._rate = float(sample_rate)
        self._credit_s = float(credit_s)
        self._clock = clock
        self._sleep = sleep
        self._next_allowed = -1e18
        self.waits = 0
        self.waited_s = 0.0
        # What the cap sees: burst airtime handed down, and wall time spent inside the
        # wrapped send (a Pluto push blocks while its kernel buffers are full).
        self.sends = 0
        self.airtime_s = 0.0
        self.inner_send_s = 0.0
        self.started_t: float | None = None

    def __getattr__(self, name: str):
        return getattr(self._sink, name)

    def send(self, samples) -> bool:
        now = self._clock()
        start = max(self._next_allowed, now - self._credit_s)
        if start > now:
            self.waits += 1
            self.waited_s += start - now
            self._sleep(start - now)
        if self.started_t is None:
            self.started_t = self._clock()
        entered = self._clock()
        accepted = self._sink.send(samples)
        self.inner_send_s += self._clock() - entered
        if accepted:
            self.sends += 1
            self.airtime_s += len(samples) / self._rate
            self._next_allowed = start + len(samples) / self._rate / self._cap
        return accepted

    def snapshot(self) -> dict[str, object]:
        return {
            **self._sink.snapshot(),
            "tx_duty_cap": self._cap,
            "duty_cap_waits": self.waits,
            "duty_cap_waited_s": round(self.waited_s, 3),
            "duty_cap_sends": self.sends,
            "duty_cap_airtime_s": round(self.airtime_s, 3),
            "duty_cap_inner_send_s": round(self.inner_send_s, 3),
            "duty_cap_span_s": None
            if self.started_t is None
            else round(self._clock() - self.started_t, 3),
        }


@dataclass(frozen=True)
class PlutoDuplexFactory:
    """Builds a node's Pluto sink and source on one shared context, in the child."""

    uri: str
    serial: str
    sample_rate: int
    tx_frequency: float
    rx_frequency: float
    tx_gain_db: float
    rx_gain_db: float
    acknowledgement: str
    rx_bandwidth: float | None = None
    rx_kernel_buffers: int = 4
    peak_amplitude: float = 0.7
    tx_duty_cap: float | None = DEFAULT_PLUTO_DUTY_CAP

    def __call__(self) -> DuplexEndpoint:
        from ofdm_link.radio import acknowledge_rf_transmission

        from . import pluto

        token = acknowledge_rf_transmission(self.acknowledgement)
        shared = pluto.SharedPlutoContext(
            self.uri, self.serial, rx_kernel_buffers=self.rx_kernel_buffers
        )
        sink = pluto.PlutoSampleSink(
            pluto.PlutoSettings(
                self.uri, self.serial, self.sample_rate, self.tx_frequency, self.tx_gain_db
            ),
            token,
            peak_amplitude=self.peak_amplitude,
            open_context=shared.factory(),
        )
        source = pluto.PlutoSampleSource(
            pluto.PlutoSettings(
                self.uri,
                self.serial,
                self.sample_rate,
                self.rx_frequency,
                self.rx_gain_db,
                rf_bandwidth=self.rx_bandwidth,
            ),
            open_context=shared.factory(),
        )
        if self.tx_duty_cap is not None and self.tx_duty_cap < 1.0:
            sink = DutyCappedSink(sink, self.tx_duty_cap, self.sample_rate)
        return DuplexEndpoint(
            sink,
            source,
            shared=shared,
            sample_rate=self.sample_rate,
            description=(
                f"pluto {self.serial[-6:]} TX {self.tx_frequency / 1e6:.3f} MHz "
                f"RX {self.rx_frequency / 1e6:.3f} MHz"
            ),
        )


#: B210 node defaults (experiments/duplex_fdd/README.md, 4.6):
#: the TX LO 8 MHz off its carrier, and a TX analog filter of at least 25 MHz
#: (wider at 10 MS/s and up, see default_uhd_tx_bandwidth).  Without the
#: offset a node's TX LO leakage lands about 2.4 kHz from the peer's RX centre
#: and floods its acquisition.
DEFAULT_UHD_TX_LO_OFFSET_HZ = 8_000_000.0
DEFAULT_UHD_TX_BANDWIDTH_HZ = 25_000_000.0
#: Margin over the band the shifted signal spans, for the AD9361 filter's
#: roll-off; the widest TX analog filter is 56 MHz.
UHD_TX_BANDWIDTH_MARGIN = 1.1
_MAX_UHD_TX_BANDWIDTH_HZ = 56_000_000.0


def default_uhd_tx_bandwidth(
    sample_rate: float, lo_offset: float = DEFAULT_UHD_TX_LO_OFFSET_HZ
) -> float:
    """The node's default TX analog filter: wide enough for the LO-shifted signal.

    With the LO ``lo_offset`` from the carrier, the sampled band reaches
    ``|lo_offset| + sample_rate / 2`` from the LO, and the filter's half-width
    must cover that: bandwidth >= 2 |lo_offset| + sample_rate, times
    ``UHD_TX_BANDWIDTH_MARGIN``, rounded up to a whole MHz, never below the
    measured 25 MHz.  With the 8 MHz offset: 5 MS/s 25 MHz (unchanged),
    10 MS/s 29 MHz, 15.36 MS/s 35 MHz, 20 MS/s 40 MHz; before 2026-11-11 every
    rate used 25 MHz, which cut the band edge at 10 and 20 MS/s
    (``--tx-analog-bw 25e6`` reproduces it).
    """

    needed = (2.0 * abs(float(lo_offset)) + float(sample_rate)) * UHD_TX_BANDWIDTH_MARGIN
    rounded = math.ceil(needed / 1e6) * 1e6
    return min(max(rounded, DEFAULT_UHD_TX_BANDWIDTH_HZ), _MAX_UHD_TX_BANDWIDTH_HZ)
#: RX on RF B, TX on RF A: device B's RF A received about 13 dB weaker at 2420 MHz.
DEFAULT_UHD_RX_CHANNEL = 1


@dataclass(frozen=True)
class UhdDuplexFactory:
    """Builds a node's sink and source on the two front ends of one USRP B210, in the child.

    TX is a :class:`~.transport.UhdSampleSink` on the front end that is not
    ``rx_channel`` (TX/RX port), tuned with ``tx_lo_offset``; RX is a
    :class:`~.transport.UhdSampleSource` on ``rx_channel``.  Both select the
    device by ``serial=``, and each opens its block under
    :func:`~.devices.uhd_access_lock` (inside ``start()``), sink first.  The
    sink needs the RF acknowledgement, exactly like the one-way apps.
    """

    serial: str
    sample_rate: int
    tx_frequency: float
    rx_frequency: float
    tx_gain_db: float
    rx_gain_db: float
    acknowledgement: str
    rx_channel: int = DEFAULT_UHD_RX_CHANNEL
    rx_antenna: str = "TX/RX"
    rx_bandwidth: float | None = None
    tx_lo_offset: float = DEFAULT_UHD_TX_LO_OFFSET_HZ
    tx_bandwidth: float = DEFAULT_UHD_TX_BANDWIDTH_HZ
    peak_amplitude: float = 0.7
    recv_frames: int | None = None
    # Zeros before every keyed burst, in seconds; None keeps the sink's own
    # default (UhdSinkLimits.tx_settle_guard_seconds, 250 us).
    tx_settle_guard_s: float | None = None
    # How far past the device clock each burst is timed, in seconds; None
    # keeps the sink's own default (UhdSinkLimits.tx_lead_seconds, 50 ms).
    tx_lead_s: float | None = None
    # --tx-auto-lead-ms: the auto lead's ceiling in seconds (None: auto lead off).
    tx_auto_lead_max_s: float | None = None
    # --tx-max-scheduled-ms: the sink's timed-air cap in seconds (None: none).
    tx_max_scheduled_s: float | None = None
    # --tx-usb-tail-pad on|off (None: the sink's default, on).
    tx_usb_tail_pad: bool | None = None
    # --tx-keyed-runs on|off (None: the sink's default, on).
    tx_keyed_runs: bool | None = None

    def sink_limits(self):
        """The sink's :class:`~.transport.UhdSinkLimits`, or None for its own defaults.

        None when none of the optional fields is set, so the sink is then built
        exactly as before any existed.  Raises ValueError for a lead (or cap)
        that is not a finite positive number.
        """

        from .transport import UhdSinkLimits

        given = {}
        if self.tx_settle_guard_s is not None:
            given["tx_settle_guard_seconds"] = self.tx_settle_guard_s
        if self.tx_lead_s is not None:
            given["tx_lead_seconds"] = self.tx_lead_s
        if self.tx_auto_lead_max_s is not None:
            given["tx_auto_lead"] = True
            given["tx_auto_lead_max_seconds"] = self.tx_auto_lead_max_s
        if self.tx_max_scheduled_s is not None:
            given["max_scheduled_seconds"] = self.tx_max_scheduled_s
        if self.tx_usb_tail_pad is not None:
            given["usb_tail_pad"] = bool(self.tx_usb_tail_pad)
        if self.tx_keyed_runs is not None:
            given["keyed_runs"] = bool(self.tx_keyed_runs)
        return UhdSinkLimits(**given) if given else None

    def settings(self):
        """(TX, RX) :class:`~ofdm_link.radio.uhd.B210Settings`; validated, no device touched."""

        from ofdm_link.radio.uhd import B210Settings

        if self.rx_channel not in (0, 1):
            raise ValueError("rx_channel must be 0 (RF A) or 1 (RF B)")
        self.sink_limits()
        device_args = f"serial={self.serial}"
        rx_bandwidth = float(self.rx_bandwidth or max(float(self.sample_rate), 200_000.0))
        tx = B210Settings(
            device_args=device_args,
            sample_rate=int(self.sample_rate),
            center_frequency=float(self.tx_frequency),
            rx_gain=float(self.rx_gain_db),
            tx_gain=float(self.tx_gain_db),
            bandwidth=float(self.tx_bandwidth),
            rx_antenna=self.rx_antenna,
            tx_antenna="TX/RX",
            channel=1 - self.rx_channel,
            lo_offset=float(self.tx_lo_offset),
        )
        rx = B210Settings(
            device_args=device_args,
            sample_rate=int(self.sample_rate),
            center_frequency=float(self.rx_frequency),
            rx_gain=float(self.rx_gain_db),
            tx_gain=0.0,
            bandwidth=rx_bandwidth,
            rx_antenna=self.rx_antenna,
            tx_antenna="TX/RX",
            channel=self.rx_channel,
        )
        return tx, rx

    def __call__(self) -> DuplexEndpoint:
        from ofdm_link.radio import acknowledge_rf_transmission

        from . import transport
        from .devices import ensure_images_dir

        token = acknowledge_rf_transmission(self.acknowledgement)
        tx, rx = self.settings()
        ensure_images_dir()
        limits = self.sink_limits()
        if limits is None:
            sink = transport.UhdSampleSink(tx, token, peak_amplitude=self.peak_amplitude)
        else:
            sink = transport.UhdSampleSink(tx, token, peak_amplitude=self.peak_amplitude,
                                           limits=limits)
        source = transport.UhdSampleSource(rx, recv_frames=self.recv_frames)
        front = ("RF A", "RF B")
        return DuplexEndpoint(
            sink,
            source,
            description=(
                f"uhd {self.serial} TX {self.tx_frequency / 1e6:.3f} MHz ({front[tx.channel]}, "
                f"LO offset {self.tx_lo_offset / 1e6:g} MHz) RX {self.rx_frequency / 1e6:.3f} MHz "
                f"({front[rx.channel]} {self.rx_antenna})"
            ),
        )


@dataclass(frozen=True)
class UdpDuplexFactory:
    """Two UDP sample sockets: send to the peer's port, listen on our own."""

    host: str
    tx_port: int
    rx_port: int
    peak_amplitude: float = 0.7
    snr_db: float | None = None
    # Of our own socket; the kernel grants at most net.core.rmem_max.  None: the source's default.
    receive_buffer_bytes: int | None = None

    def __call__(self) -> DuplexEndpoint:
        from .transport import DEFAULT_RECEIVE_BUFFER_BYTES, UdpSampleSink, UdpSampleSource

        sink = UdpSampleSink(host=self.host, port=self.tx_port, peak_amplitude=self.peak_amplitude)
        source = UdpSampleSource(
            bind_host=self.host, port=self.rx_port, snr_db=self.snr_db,
            receive_buffer_bytes=self.receive_buffer_bytes or DEFAULT_RECEIVE_BUFFER_BYTES,
        )
        return DuplexEndpoint(
            sink, source, description=f"udp TX :{self.tx_port} RX :{self.rx_port}"
        )


# --------------------------------------------------------------------------
# what the child runs
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeSpec:
    """Everything the child needs that is not the PHY profile; picklable."""

    node_id: int
    peer_id: int
    mcs_index: int
    control_mcs_index: int
    seed_range: tuple[int, int]
    ingress_port: int
    egress: tuple[str, int]
    la_spec: str = "fixed"
    la_args: tuple[str, ...] = ()
    reporter_spec: str = "default"
    reporter_args: tuple[str, ...] = ()
    thresholds_path: str | None = None
    la_log_path: str | None = None
    tx_gain_db: float | None = None
    mode: str = "fdd"
    ingress_host: str = "127.0.0.1"
    # Per-burst receive events (node_app --events); off by default.
    burst_events: bool = False
    lock_timeout_s: float = 1.0
    # Receive feed batching (--rx-min-feed-samples, --rx-max-merge-wait-ms).
    receive_feed: ReceiveFeed = ReceiveFeed()
    # --rx-inline-decode-samples (MessageReceiver inline_decode_max_samples); 0 = off.
    rx_inline_decode_samples: int = 0
    # --tx-queue-max-wait-ms, in seconds: TransmitWorker.max_queue_wait_s.
    tx_queue_max_wait_s: float | None = None
    # phy.v6.enabled_tx, la.robust_mcs, la.robust_mcs_long and la.control of the
    # configuration.  With v6_tx the control bursts go at control_mcs_index or, at
    # long range, robust_mcs_long.
    v6_tx: bool = False
    robust_mcs: int = 8
    robust_mcs_long: int = 20
    control_mode: ControlModeSettings = ControlModeSettings()
    # link.retx of the configuration, and the UDP port of the packets it is for; both are
    # used only when its mode is not off.
    retx: RetxConfig = RetxConfig()
    reliable_ingress_port: int = 0


def la_context(spec: NodeSpec, sample_rate: float):
    """The :class:`~.la.api.LaContext` both the parent check and the child use."""

    from ofdm_link.phy.mcs_table import tx_entries

    from .la.api import LaContext
    from .la.thresholds import build_ladder, load_thresholds

    thresholds = load_thresholds(spec.thresholds_path)
    return LaContext(
        ladder=build_ladder(thresholds, tx_entries(v6_tx=spec.v6_tx)),
        thresholds_db=thresholds,
        initial_mcs_index=spec.mcs_index,
        sample_rate=float(sample_rate),
        node_id=spec.node_id,
        v6_tx=spec.v6_tx,
    )


def build_algorithms(spec: NodeSpec, sample_rate: float):
    """(la, reporter, ladder): built from the spec strings; SystemExit on a bad spec."""

    from .la.api import ReporterContext
    from .la.loader import build_link_adaptation, build_reporter

    context = la_context(spec, sample_rate)
    la = build_link_adaptation(spec.la_spec, context, spec.la_args)
    reporter = build_reporter(
        spec.reporter_spec,
        ReporterContext(node_id=spec.node_id, peer_node_id=spec.peer_id),
        spec.reporter_args,
    )
    return la, reporter, context.ladder


class _NullPlots:
    """The transmit worker's plot buffers: a node shows the receive spectrum only."""

    def set_samples(self, samples) -> None:
        pass

    def add_symbols(self, symbols, *, context) -> None:
        pass


@dataclass
class TxCounters:
    bursts: int = 0
    control_bursts: int = 0
    subframes: int = 0
    payload_bytes: int = 0
    messages: int = 0
    samples: int = 0
    last_mcs: int | None = None


class _CountingSent:
    """``bridge.sent`` that counts every burst before the display event may drop."""

    def __init__(self, sink: _EventSink, counters: TxCounters, lock: threading.Lock) -> None:
        self._signal = _Signal(sink, "sent")
        self._counters = counters
        self._lock = lock

    def emit(self, record) -> None:
        with self._lock:
            counters = self._counters
            counters.bursts += 1
            counters.samples += int(record.sample_count)
            counters.last_mcs = int(record.mcs_index)
            if getattr(record, "control_only", False):
                counters.control_bursts += 1
            else:
                counters.subframes += int(record.subframe_count)
                counters.payload_bytes += int(record.byte_count)
                counters.messages += int(record.message_count)
        self._signal.emit(record)


class _TxBridge:
    def __init__(self, sink: _EventSink, counters: TxCounters, lock: threading.Lock) -> None:
        self.sent = _CountingSent(sink, counters, lock)
        self.failed = sink.failed
        self.flush_events = sink.flush_events


class NodeWorker:
    """Both directions of one node behind the one worker surface ``_serve`` drives."""

    def __init__(self, tx_worker, rx_worker, *, controller=None, ingress_error: str | None = None,
                 failed: Callable[[str], None] | None = None) -> None:
        self.tx = tx_worker
        self.rx = rx_worker
        self.controller = controller
        self.ingress_error = ingress_error
        self.endpoint: DuplexEndpoint | None = None
        self.lag_monitor = None
        self._failed = failed or (lambda message: None)
        # The IQ recording (control socket iq_start); a detach ends it.
        self.iq: IqRecorder | None = None
        # Called after every attach, with the sink.
        self.after_attach: Callable[[Any], None] | None = None
        # Called after every detach (node_app --events flushes its last records).
        self.after_detach: Callable[[], None] | None = None

    def start(self) -> None:
        self.tx.start()
        self.rx.start()

    def attach(self, endpoint: DuplexEndpoint) -> None:
        """Transmit first (attenuator quiet, TX LO), then receive."""

        if self.ingress_error is not None:
            raise TransportError(self.ingress_error)
        endpoint.open()
        try:
            self.tx.attach(endpoint.sink)
            self.rx.attach(endpoint.source)
        except BaseException:
            self.tx.detach()
            self.rx.detach()
            endpoint.close()
            raise
        self.endpoint = endpoint
        if self.after_attach is not None:
            self.after_attach(endpoint.sink)
        snapshot = endpoint.snapshot()
        if snapshot is not None and snapshot.get("ensm_mode") not in (None, "", "fdd"):
            self._failed(f"the Pluto's ensm_mode is {snapshot['ensm_mode']!r}, not 'fdd'")

    def detach(self) -> None:
        """Transmit first, so its attenuator returns to minimum output, then receive."""

        endpoint, self.endpoint = self.endpoint, None
        self.tx.detach()
        finish_by = time.monotonic() + _IQ_FINISH_S
        self.recording("stop", NODE_EXIT)  # its writer finishes while the receiver stops
        self.rx.detach()
        if endpoint is not None:
            endpoint.close()
        self.recording("finish", max(0.0, finish_by - time.monotonic()), leave=True)
        if self.after_detach is not None:
            self.after_detach()

    def recording(self, method: str, *arguments, **options) -> None:
        """Call the IQ recorder; its failure is shown and never keeps the radio from stopping."""

        if self.iq is None:
            return
        try:
            getattr(self.iq, method)(*arguments, **options)
        except Exception as error:
            self._failed(f"IQ recording: {type(error).__name__}: {error}")

    def set_gain(self, direction: str, gain_db: float) -> float:
        if direction == "tx":
            readback = float(self.tx.set_gain(gain_db))
            if self.controller is not None:
                self.controller.set_tx_gain(readback)
            return readback
        if direction == "rx":
            return float(self.rx.set_gain(gain_db))
        raise ValueError("direction must be 'tx' or 'rx'")

    def change_gain(self, direction: str, gain_db: float, source: str = "") -> dict[str, Any]:
        """:meth:`set_gain`, and the ``gain`` event that records it.

        ``off_before`` and ``off_after`` are offsets of the receive stream (a burst's
        ``off``): an RX gain takes effect between them, before ``off_before`` the old
        one holds, from ``off_after`` on the new one.  A TX gain has no sample number
        of its own: they are where the receive stream was at the same moments.  None
        where the receiver cannot tell (only the B210's can).
        """

        receiver = self.rx.source
        transport = self.tx.sink if direction == "tx" else receiver
        old_db = None if transport is None else transport.snapshot().get(f"{direction}_gain_db")
        off_before = _receive_offset(receiver, "offset_received")
        readback = self.set_gain(direction, gain_db)
        changed_at = time.monotonic()
        return {"dir": direction, "db": float(gain_db), "readback": readback, "old_db": old_db,
                "source": source, "off_before": off_before,
                "off_after": _receive_offset(receiver, "offset_now"), "t": changed_at}

    def set_tx_lead(self, seconds: float) -> tuple[float, float]:
        """The transmitter's TX lead: (before, now), seconds."""

        return self.tx.set_tx_lead(seconds)

    def stop(self) -> None:
        self.tx.stop()
        self.rx.stop()


def _receive_offset(receiver: Any, name: str) -> int | None:
    reader = getattr(receiver, name, None)
    return reader() if callable(reader) else None


def _node_main(profile, spec: NodeSpec, ui_fps, decode_workers, aggregation, cpu_cores,
               events, control, replies) -> None:
    _bound_numeric_threads(cpu_cores)
    from ofdm_link.phy.mcs_table import mcs_entry

    from .la.controller import LinkController
    from .link import MessageReceiver, MessageTransmitter
    from .rx_app import EgressForwarder, ReceiveWorker
    from .tx_app import IngressListener, TransmitWorker

    sink = _EventSink(events, samples_per_second=ui_fps)
    la_log = open(spec.la_log_path, "a", encoding="utf-8") if spec.la_log_path else None  # noqa: SIM115
    la, reporter, ladder = build_algorithms(spec, profile.sample_rate)
    transmitter = MessageTransmitter(
        profile, mcs_entry=mcs_entry(spec.mcs_index), seed_range=tuple(spec.seed_range)
    )
    retx = None
    if spec.retx.mode != "off":
        from .aggregation import AggregationLimits
        from .retx_node import RetxNode, retx_settings

        limits = aggregation or AggregationLimits()
        retx = RetxNode(
            retx_settings(spec.retx, limits.max_burst_airtime_s),
            transmitter,
            node_id=spec.node_id,
            peer_id=spec.peer_id,
        )
    controller = LinkController(
        node_id=spec.node_id,
        peer_id=spec.peer_id,
        la=la,
        reporter=reporter,
        ladder=ladder,
        control_entry=mcs_entry(spec.control_mcs_index),
        mode="auto",
        la_log=la_log,
        # The LA log is written by a thread of its own: a write that blocks on
        # a slow disk (SD card: 80-190 ms every ~5 s) must not stop TX or RX.
        la_log_background=True,
        sample_rate=float(profile.sample_rate),
        on_event=lambda kind, record: sink.put(kind, dict(record)),
        # The node's own leakage is recognised by its scrambler seeds (node_app only:
        # rx_app's peer is a tx_app that uses every seed).
        own_seed_range=tuple(spec.seed_range),
        # The LA log's "la" lines name the DATA sequence the new MCS starts at.
        next_sequence=lambda: transmitter.next_sequence,
        robust_mcs=spec.robust_mcs,
        v6_tx=spec.v6_tx,
        control_mode=ControlModeSelector(spec.control_mode) if spec.v6_tx else None,
        long_control_entry=mcs_entry(spec.robust_mcs_long) if spec.v6_tx else None,
        retx=retx,
    )
    controller.set_tx_gain(spec.tx_gain_db)
    counters = TxCounters()
    counters_lock = threading.Lock()
    tx_worker = TransmitWorker(
        transmitter,
        _TxBridge(sink, counters, counters_lock),
        _NullPlots(),
        aggregation=aggregation,
        policy=controller,
        # --events: "sent" records stamped where the transport accepted the
        # burst (here, in the child), and "tx_dropped" for lost datagrams.
        events=sink.put if spec.burst_events else None,
        max_queue_wait_s=spec.tx_queue_max_wait_s,
        retx=retx,
    )
    receiver = MessageReceiver(
        profile,
        decode_workers=decode_workers,
        control_handler=controller,
        own_seed_range=tuple(spec.seed_range),
        inline_decode_max_samples=spec.rx_inline_decode_samples,
        retx=retx,
    )
    egress = EgressForwarder(*spec.egress)
    observer = controller
    tap = None
    if spec.burst_events:
        from .burst_events import BurstEventRecorder, BurstEventTap

        recorder = BurstEventRecorder(profile.sample_rate, lock_timeout_s=spec.lock_timeout_s)
        receiver.enable_burst_events(recorder)
        workers: dict[str, Any] = {}
        tap = BurstEventTap(controller, recorder, sink.put,
                            lambda: getattr(workers.get("rx"), "source", None))
        observer = tap
    rx_worker = ReceiveWorker(
        receiver,
        sink,
        sink,
        egress=egress,
        observer=observer,
        min_feed_samples=spec.receive_feed.min_samples,
        max_merge_wait_s=spec.receive_feed.max_wait_s,
    )
    if tap is not None:
        workers["rx"] = rx_worker
    submit_failures = {"count": 0, "last_report": 0.0}

    def submit_counted(source: str, payload: bytes, *, reliable: bool = False) -> bool:
        """The ingress path: a full send queue drops the datagram, and that is counted."""

        accepted = tx_worker.submit(source, payload, reliable=reliable)
        if not accepted:
            submit_failures["count"] += 1
        return accepted

    ingress = IngressListener(
        spec.ingress_host, spec.ingress_port, submit_counted, reuse_address=False
    )
    listeners = {spec.ingress_port: ingress}
    if retx is not None:
        listeners[spec.reliable_ingress_port] = IngressListener(
            spec.ingress_host, spec.reliable_ingress_port,
            functools.partial(submit_counted, reliable=True), reuse_address=False,
        )
    ingress_error = None
    for port, listener in listeners.items():
        try:
            listener.start()
        except OSError as error:
            ingress_error = f"cannot open UDP ingress port {port}: {error}"
            sink.failed.emit(ingress_error)
    worker = NodeWorker(tx_worker, rx_worker, controller=controller,
                        ingress_error=ingress_error, failed=sink.failed.emit)
    worker.iq = IqRecorder(profile.sample_rate)
    if tap is not None:
        worker.after_detach = lambda: tap.emit(final=True)

    def follow_tx_lead(tx_sink) -> None:
        """The retransmission timeout counts from the transport's lead (UHD only has one)."""

        lead_s = None if retx is None else tx_sink.snapshot().get("tx_lead_s")
        if lead_s is not None:
            retx.set_tx_lead(float(lead_s))

    worker.after_attach = follow_tx_lead
    worker.start()

    def apply_gain(direction: str, gain_db: float, source: str = "") -> float:
        event = worker.change_gain(direction, gain_db, source)
        sink.put("gain", event)
        return event["readback"]

    def handle(command: tuple) -> None:
        kind = command[0]
        try:
            if kind == "submit":
                if not tx_worker.submit(command[1], command[2]):
                    submit_failures["count"] += 1
                    now = time.monotonic()
                    if now - submit_failures["last_report"] >= _SUBMIT_FAILURE_EVERY_S:
                        submit_failures["last_report"] = now
                        sink.failed.emit("send queue is full; the transport is not keeping up")
            elif kind == "gain":
                apply_gain(command[1], float(command[2]))
            elif kind == "gain_sync":
                try:
                    readback = apply_gain(command[1], float(command[2]), command[3])
                except Exception as error:
                    sink.flush_events()
                    replies.put(("error", f"{type(error).__name__}: {error}"))
                else:
                    # The gain event goes before the reply that answers it.
                    sink.flush_events()
                    replies.put(("ok", readback))
            elif kind == "tx_lead_sync":
                try:
                    before, now = worker.set_tx_lead(command[1])
                except Exception as error:
                    sink.flush_events()
                    replies.put(("error", f"{type(error).__name__}: {error}"))
                else:
                    # The event goes before the reply that answers it, as for the gain.
                    sink.put("tx_lead", {"old_s": before, "new_s": now, "source": command[2],
                                         "t": time.monotonic()})
                    sink.flush_events()
                    replies.put(("ok", (before, now)))
            elif kind == "iq_start":
                try:
                    worker.iq.start(command[1], command[2], rx_worker.source)
                except Exception as error:
                    reason = error.reason if isinstance(error, IqRefused) else None
                    replies.put(("error", (str(error) or type(error).__name__, reason)))
                else:
                    replies.put(("ok", None))
            elif kind == "iq_stop":
                worker.recording("stop")
                replies.put(("ok", None))
            elif kind == "mcs":
                controller.set_fixed(command[1])
            elif kind == "la":
                controller.set_la_mode(command[1])
            elif kind == "mark":
                controller.mark(command[1])
                sink.put("mark", {"t": time.monotonic(), "text": command[1]})
        except Exception as error:  # shown, never swallowed
            sink.failed.emit(f"{kind} failed: {type(error).__name__}: {error}")

    started_cpu = os.times()

    def tick() -> None:
        worker.recording("poll")
        tx_sink = tx_worker.sink
        rx_source = rx_worker.source
        endpoint = worker.endpoint
        with counters_lock:
            tx_counts = asdict(counters)
        times = os.times()
        lag = worker.lag_monitor
        tx_snapshot = None if tx_sink is None else tx_sink.snapshot()
        pending = tx_worker.pending
        if tx_sink is not None:
            follow_tx_lead(tx_sink)  # the auto lead moves by itself
        sink.put(
            "stats",
            {
                "tx": {
                    **tx_counts,
                    "pending": pending,
                    "ingress_datagrams": sum(item.datagrams for item in listeners.values()),
                    "ingress_dropped_queue_full": submit_failures["count"],
                    "transport": tx_snapshot,
                    "health": tx_health(
                        tx_snapshot,
                        queue_datagrams=pending,
                        ingress_dropped_queue_full=submit_failures["count"],
                        send_failures=tx_worker.send_failures,
                        dropped_send_failed=tx_worker.dropped_send_failed,
                        dropped_encode_failed=tx_worker.dropped_encode_datagrams,
                    ),
                },
                "rx": {
                    "receiver": receiver.stats,
                    "decoder": receiver.decoder_snapshot(),
                    "egress_datagrams": egress.datagrams,
                    "transport": None if rx_source is None else rx_source.snapshot(),
                    "decode_pool": receiver.decode_pool_snapshot(),
                    "decode_failure": rx_worker.decode_failure,
                },
                "la": controller.snapshot(),
                **({} if retx is None else {"retx": {"mode": spec.retx.mode, **retx.snapshot()}}),
                "device": None if endpoint is None else endpoint.snapshot(),
                "cpu": {
                    "engine_pid": os.getpid(),
                    "engine_cpu_s": round(
                        (times.user - started_cpu.user) + (times.system - started_cpu.system), 2
                    ),
                    "decode_worker_cpu_s": receiver.decode_worker_cpu_seconds(),
                    "max_lag_ms": None if lag is None else round(lag.max_lag_s * 1e3, 1),
                },
                "dropped_display_events": sink.dropped,
            },
        )

    # Everything long-lived exists now: out of the collector's full passes.
    settle_after_startup()
    try:
        # _serve applies an opt-in --realtime request (ofdm_link.runtime.realtime)
        # to every thread started above, and to the radio's after each attach.
        _serve(worker, control, replies, tick, handle, switch_interval_s=SWITCH_INTERVAL_S,
               flush=sink.flush_events)
    finally:
        try:
            worker.detach()
            for listener in listeners.values():
                listener.stop()
            worker.stop()
        finally:
            try:
                # The last records (after_detach) and the threads' last
                # events, even when detaching or stopping raised.
                sink.flush_events()
            finally:
                # The LA log's queued lines; its file is closed only once the
                # writer thread is done with it (else at process exit).
                if controller.close() and la_log is not None:
                    la_log.close()


# --------------------------------------------------------------------------
# the parent's handle
# --------------------------------------------------------------------------


Listener = Callable[[str, Any], None]


@dataclass
class NodeState:
    """The latest picture of the child, as the parent sees it."""

    stats: dict[str, Any] | None = None
    events: dict[str, int] = field(default_factory=dict)


class ProcessNodeWorker:
    """Both directions of one node, run in a child process.

    ``listener(kind, value)`` receives every event on the engine's pump
    thread: ``message``, ``sent``, ``level``, ``failed``, ``link_snr``,
    ``samples``, ``symbols``, ``stats``, ``la``, ``feedback``, ``gain``,
    ``mark``, ``tx_lead``, and with ``spec.burst_events`` also ``bursts`` (numbered
    batches of :class:`~.burst_events.BurstEvent` tuples, lock transitions
    and device-time anchors; :class:`~.burst_events.EventLogWriter` writes
    them).  ``gain`` carries ``dir``, the requested ``db``, the device
    ``readback``, ``old_db``, ``source``, ``off_before``, ``off_after``
    (:meth:`NodeWorker.change_gain`) and the child's monotonic time ``t``; ``tx_lead`` (one per
    :meth:`set_tx_lead`) ``old_s``, ``new_s``, ``source`` and ``t``.
    """

    def __init__(
        self,
        profile,
        spec: NodeSpec,
        listener: Listener,
        *,
        ui_fps: int = 10,
        decode_workers: int = 3,
        aggregation=None,
        cpu_cores: int = 1,
        target: Callable[..., None] = _node_main,
    ) -> None:
        self._spec = spec
        self._listener = listener
        self._state = NodeState()
        self._attached: str | None = None
        self._engine = _EngineProcess(
            target,
            (profile, spec, ui_fps, decode_workers, aggregation, cpu_cores),
            self._dispatch,
        )

    def _dispatch(self, kind: str, value) -> None:
        self._state.events[kind] = self._state.events.get(kind, 0) + 1
        if kind == "stats":
            self._state.stats = value
        self._listener(kind, value)

    @property
    def pid(self) -> int | None:
        return self._engine.pid

    @property
    def stats(self) -> dict[str, Any] | None:
        return self._state.stats

    @property
    def alive(self) -> bool:
        """False once the engine child has exited (crashed or stopped)."""

        return self._engine.pid is not None and not self._engine._child_exited()

    @property
    def crashed_in_stop(self) -> bool:
        """The child ended by itself with an error while it was being stopped."""

        return self._engine.crashed_in_stop

    @property
    def undelivered_failures(self) -> list[str]:
        """``failed`` events a stalled listener kept the pump from delivering at stop."""

        return self._engine.undelivered_failures

    @property
    def attached(self) -> str | None:
        return self._attached

    def start(self) -> None:
        self._engine.start()

    def attach_from(self, factory: Callable[[], Any]) -> str:
        status, detail = self._engine.request(("attach", factory), _ATTACH_TIMEOUT_S)
        if status != "ok":
            raise TransportError(detail)
        self._attached = detail
        return detail

    def detach(self) -> None:
        if self._attached is None:
            return
        self._attached = None
        self._engine.request(("detach",), _DETACH_TIMEOUT_S)

    def set_gain(self, direction: str, gain_db: float, source: str = "") -> float:
        """Change one direction's gain now; returns the device readback.

        ``source`` (short text: who or what asked) goes into the ``gain`` event.
        """

        if direction not in ("tx", "rx"):
            raise ValueError("direction must be 'tx' or 'rx'")
        if self._attached is None:
            raise TransportError("the radio is not running")
        status, detail = self._engine.request(
            ("gain_sync", direction, float(gain_db), str(source)[:64]), _GAIN_TIMEOUT_S
        )
        if status != "ok":
            raise TransportError(detail)
        return float(detail)

    def set_tx_lead(self, seconds: float, source: str = "") -> tuple[float, float]:
        """Change the B210 sink's TX lead now: (before, now), seconds.

        Bursts stamped from now on are timed with it, also those already queued
        (the sink stamps each burst when it hands it to UHD; ``UhdSampleSink.set_tx_lead``).
        TransportError when the radio is not running, has no lead (udp, Pluto) or the
        lead is not a finite positive number; the link goes on as it was.
        ``source`` (short text) goes into the ``tx_lead`` event.
        """

        if self._attached is None:
            raise TransportError("the radio is not running")
        status, detail = self._engine.request(
            ("tx_lead_sync", seconds, str(source)[:64]), _GAIN_TIMEOUT_S
        )
        if status != "ok":
            raise TransportError(detail)
        before, now = detail
        return float(before), float(now)

    def iq_start(self, path: str, seconds: float) -> None:
        """Record the receive IQ to ``<path>.iq16`` and ``.json`` (:mod:`.iq_record`).

        Returns once the recording is being started; :class:`~.iq_record.IqRefused` if it is not.
        """

        if self._attached is None:
            raise IqRefused("the radio is not running")
        status, detail = self._engine.request(("iq_start", path, seconds), _IQ_START_TIMEOUT_S)
        if status != "ok":
            raise IqRefused(*detail)

    def iq_stop(self) -> None:
        """End the IQ recording, if there is one; its writer finishes the files."""

        if self._attached is not None:
            self._engine.request(("iq_stop",), _IQ_START_TIMEOUT_S)

    def _post(self, command: tuple) -> None:
        if not self._engine.post(command):
            raise TransportError("radio engine control queue is full")

    def select_mcs_entry(self, entry) -> None:
        """Fix the MCS (fixed mode); None hands it back to the LA."""

        self._post(("mcs", entry))

    def set_la_mode(self, mode: str) -> None:
        if mode not in ("auto", "fixed"):
            raise ValueError("mode must be 'auto' or 'fixed'")
        self._post(("la", mode))

    def mark(self, text: str) -> None:
        self._post(("mark", str(text)))

    def submit(self, source: str, payload: bytes) -> bool:
        return self._engine.post(("submit", source, payload))

    def stop(self) -> None:
        self._attached = None
        self._engine.stop()


def describe_spec(spec: NodeSpec) -> dict[str, object]:
    return asdict(replace(spec))


__all__ = [
    "DuplexEndpoint",
    "NodeSpec",
    "NodeWorker",
    "PlutoDuplexFactory",
    "ProcessNodeWorker",
    "UdpDuplexFactory",
    "UhdDuplexFactory",
    "build_algorithms",
    "describe_spec",
    "la_context",
]
