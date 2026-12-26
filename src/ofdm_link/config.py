"""Validated configuration loading for the OFDM link.

The public interface is intentionally small: callers load one base YAML file and
zero or more overlays, then receive an immutable :class:`LinkConfig`.
"""

from __future__ import annotations

import copy
import ipaddress
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

from .runtime.cpu_budget import MAX_CPU_CORES


class ConfigError(ValueError):
    """Raised when a configuration file violates the project schema."""


@dataclass(frozen=True)
class NodeConfig:
    role: str
    node_id: int


@dataclass(frozen=True)
class NetworkConfig:
    interface_name: str
    address: str
    mtu: int


@dataclass(frozen=True)
class FecConfig:
    scheme: str
    code_rate: str
    decision_mode: str
    max_iterations: int


@dataclass(frozen=True)
class SyncConfigSection:
    """Acquisition thresholds, kept settable because they are bench-measured.

    Legacy (v1-v4, receive-only) preamble: ``detection_threshold`` gates the
    Schmidl--Cox repeated-half metric and ``correlation_threshold`` gates the
    coherent preamble correlation.  The v5 thresholds are in ``phy.rx``.  Their
    values follow from measurements of this radio pair, not from theory, so
    they belong in configuration rather than in a source constant.
    """

    detection_threshold: float
    correlation_threshold: float


@dataclass(frozen=True)
class V5TxConfigSection:
    """Wire-v5 transmit settings (``phy.v5``); all are experiment toggles.

    The guards are zeros around each pushed burst.  The STF absorbs the
    radio's leading transient, so 16 samples before suffice; 64 after flush
    the TX filters.  The Pluto guard sweep (H2, experiments/tx_v5) measured
    no difference against 256 + 256.  ``scrambler: false`` sends seed 0, which the SIG
    signals, so receivers need no matching setting.
    """

    guard_pre_samples: int = 16
    guard_post_samples: int = 64
    scrambler: bool = True


@dataclass(frozen=True)
class RxConfigSection:
    """Receive settings for the dual-family receiver (``phy.rx``).

    Everything except ``max_psdu_bytes`` and ``turbo_max_iterations`` is an
    experiment toggle or a threshold set from measurements: signal-free air
    on two Plutos (H1, experiments/tx_v5) reached 0.084 STF and 0.067 pair
    confidence against the 0.20 / 0.25 thresholds.
    """

    # Off since v2.0: this repository's transmitters send wire v5 only, and the
    # legacy detector cost the owner 10-16% (44-46% under DC) for nothing.
    # True still decodes v1-v4 bursts from a v1.0 transmitter.
    legacy_acquisition: bool = False
    v5_acquisition: bool = True
    v5_detection_threshold: float = 0.10
    v5_stf_threshold: float = 0.20
    v5_correlation_threshold: float = 0.25
    v5_balance_ratio: float = 0.5
    acquisition_prefilter: bool = False
    ltf_average: bool = True
    channel_smoothing: bool = True
    llr_noise_source: str = "max"
    max_psdu_bytes: int = 16384
    turbo_max_iterations: int = 8
    fft_backoff_samples: int = 3
    # Measurement option: start both FFT windows of the preamble SNR estimate
    # this many samples early (0-8).  0 is the v2.1.0 estimate.
    snr_fft_advance_samples: int = 0
    # The v3 receiver improvements, each switchable back to the v2.x
    # behaviour (V5RxConfig documents them): "symbol" / false / "fixed" / 1.0.
    pilot_tracking: str = "burst"
    sig_channel_training: bool = True
    delay_window: str = "auto"
    turbo_extrinsic_scale: float = 0.75


@dataclass(frozen=True)
class V6ConfigSection:
    """The new air format, MCS 20-46 (``phy.v6``).

    It is always received; ``long_rx`` off leaves out MCS 20-23, whose opening takes a
    detector of its own.  ``enabled_tx`` allows sending it; both ends must run a
    version that knows it first.  ``midamble_symbols`` is the data symbols between
    two midambles (0, 32, 64 or 128), ``midamble_symbols_long`` the same for MCS 20-23.
    """

    enabled_tx: bool = False
    long_rx: bool = True
    midamble_symbols: int = 64
    midamble_symbols_long: int = 32
    fec_max_iterations: int = 20


@dataclass(frozen=True)
class PhyConfig:
    sample_rate: int
    fft_len: int
    cyclic_prefix_len: int
    mcs: str
    center_frequency: int
    fec: FecConfig
    sync: SyncConfigSection
    v5: V5TxConfigSection = V5TxConfigSection()
    rx: RxConfigSection = RxConfigSection()
    v6: V6ConfigSection = V6ConfigSection()

    @property
    def subcarrier_spacing(self) -> float:
        return self.sample_rate / self.fft_len


@dataclass(frozen=True)
class TddConfig:
    link_id: int
    beacon_duration_s: float
    downlink_duration_s: float
    guard_duration_s: float
    uplink_duration_s: float
    beacon_timeout_s: float

    @property
    def superframe_duration(self) -> float:
        return (
            self.beacon_duration_s
            + self.downlink_duration_s
            + 2 * self.guard_duration_s
            + self.uplink_duration_s
        )


@dataclass(frozen=True)
class AggregationConfigSection:
    """How a v5 transmitter packs queued datagrams into one burst.

    Opportunistic by default: whatever is queued when the radio can take the
    next burst goes into it, up to the caps, with no added wait.  The airtime
    cap bounds sample-clock drift, peak-normalization loss and decode latency
    per burst; ``enabled: false`` sends one datagram per burst (experiment).
    The 4 ms default had a lower latency than 8 ms at the same loss and
    throughput (one B210 at 10 MS/s, MCS 17, keyed runs on); at 2 and 1 ms
    that host, running both ends, did not keep up with the bursts.  Validation refuses a cap
    beyond the 80 000 samples the receiver's timing correction covers at
    50 ppm (4 samples): 8 ms at 10 MS/s.
    ``min_burst_interval_ms`` holds a burst back until that long after the
    previous one started (start to start), filling it meanwhile, but only
    while the pending data fits in one burst: a larger backlog goes out at
    once, so it does not cap the burst rate.  It adds latency only when bursts
    are back to back.  0 disables.
    ``max_psdu_bytes`` may not exceed the receiver's ``phy.rx.max_psdu_bytes``.
    """

    enabled: bool = True
    max_wait_ms: float = 0.0
    max_subframes: int = 32
    max_psdu_bytes: int = 16384
    max_burst_airtime_ms: float = 4.0
    min_burst_interval_ms: float = 4.0


@dataclass(frozen=True)
class MacConfig:
    duplex: str
    arq_window: int
    max_retries: int
    max_fragment_payload: int
    max_pending_sdus: int
    retransmission_timeout_s: float
    tdd: TddConfig
    aggregation: AggregationConfigSection = AggregationConfigSection()


@dataclass(frozen=True)
class RadioConfig:
    adapter: str
    rf_enabled: bool
    device_args: str
    rx_gain: float
    tx_gain: float
    bandwidth: float
    rx_antenna: str
    tx_antenna: str
    clock_source: str


@dataclass(frozen=True)
class SimulationConfig:
    profile: str
    snr_db: float
    cfo_subcarrier_fraction: float
    sample_rate_offset_ppm: float
    amplitude_min: float
    amplitude_max: float
    taps: tuple[complex, ...]


@dataclass(frozen=True)
class GuiConfig:
    enabled: bool


# The same bound as the apps' --decode-workers flag.  The configuration also
# takes 0, the app's default: v2.0.0-v2.1.2 shipped 0 documented as "auto".
MAX_DECODE_WORKERS = 64
# Bounds of the receive feed batching (rx_app / node_app ReceiveWorker).
MAX_RX_MIN_FEED_SAMPLES = 131_072
MAX_RX_MERGE_WAIT_MS = 20.0


@dataclass(frozen=True)
class AccelerationConfig:
    backend: str
    device: str
    # ``None`` (the key left out or null) means the app's built-in default.
    decode_workers: int | None = None
    cpu_cores: int | None = None
    # Receive feed batching; None keeps 8192 samples / 2 ms.
    rx_min_feed_samples: int | None = None
    rx_max_merge_wait_ms: float | None = None


@dataclass(frozen=True)
class DuplexNodeConfig:
    """One node of a bidirectional link: what it transmits on and listens to."""

    node_id: int
    tx_frequency: int
    rx_frequency: int


@dataclass(frozen=True)
class LbtConfig:
    """Listen-before-talk parameters, used only with ``duplex.mode: lbt``."""

    ed_threshold_db: float = 6.0
    slot_ms: float = 3.0
    cw_min: int = 4
    cw_max: int = 64
    txop_bursts: int = 2
    post_tx_blank_ms: float = 3.0
    rx_chunk_samples: int = 8192


@dataclass(frozen=True)
class DuplexConfig:
    """The optional ``duplex`` section that node_app reads; tx_app and rx_app ignore it.

    ``fdd`` gives each node its own transmit frequency; ``lbt`` puts both on
    one frequency and takes turns.
    """

    mode: str
    control_mcs_index: int
    nodes: tuple[DuplexNodeConfig, ...]
    lbt: LbtConfig | None = None

    def node(self, node_id: int) -> DuplexNodeConfig:
        for entry in self.nodes:
            if entry.node_id == node_id:
                return entry
        raise ConfigError(f"duplex.nodes has no node_id {node_id}")

    def peer_of(self, node_id: int) -> DuplexNodeConfig:
        self.node(node_id)
        for entry in self.nodes:
            if entry.node_id != node_id:
                return entry
        raise ConfigError(f"duplex.nodes has no peer for node_id {node_id}")


@dataclass(frozen=True)
class LaControlConfig:
    """``la.control``: when control bursts of the new format use the long-range rate.

    ``mode`` is ``auto``, or ``normal`` or ``long`` to pin one.  In ``auto`` they go to
    ``la.robust_mcs_long`` when the peer hears us below ``enter_snr_db`` or we heard
    nothing of it for ``silent_s``, and back after ``exit_hold_s`` at ``exit_snr_db`` or
    more (``ofdm_message_link.la.control_mode``).
    """

    mode: str = "auto"
    enter_snr_db: float = 3.0
    exit_snr_db: float = 6.0
    silent_s: float = 0.5
    exit_hold_s: float = 1.0


@dataclass(frozen=True)
class LaConfig:
    """The optional ``la`` section, read by node_app.

    ``robust_mcs`` is the rate that is expected to get through: a feedback report
    goes in a burst of its own when the data bursts are much faster than it.  With
    ``phy.v6.enabled_tx`` it is also the rate of the control bursts, and
    ``robust_mcs_long`` (20-23) their rate at long range.
    """

    robust_mcs: int = 8
    robust_mcs_long: int = 20
    control: LaControlConfig = LaControlConfig()


@dataclass(frozen=True)
class RetxConfig:
    """The optional ``link.retx`` section, read by node_app (``ofdm_message_link.retx``).

    ``mode`` ``arq``: packets from the reliable ingress are sent again when they are
    lost.  Only bursts of the new air format can be, so it needs ``phy.v6.enabled_tx``.
    ``rto_ms``: the shortest timeout; None: from the TX lead.
    """

    mode: str = "off"
    max_retx: int = 2
    lifetime_ms: float = 200.0
    rto_ms: float | None = None
    max_airtime_share: float = 0.25
    reorder_hold_ms: float = 150.0


@dataclass(frozen=True)
class LinkConfig:
    schema_version: int
    node: NodeConfig
    network: NetworkConfig
    phy: PhyConfig
    mac: MacConfig
    radio: RadioConfig
    simulation: SimulationConfig
    gui: GuiConfig
    acceleration: AccelerationConfig
    duplex: DuplexConfig | None = None
    la: LaConfig = LaConfig()
    retx: RetxConfig = RetxConfig()

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable copy suitable for logs and diagnostics."""

        result = asdict(self)
        result["simulation"]["taps"] = [[tap.real, tap.imag] for tap in self.simulation.taps]
        return result


def load_config(path: str | Path, overlays: Sequence[str | Path] = ()) -> LinkConfig:
    """Load, merge, and validate a base YAML configuration and optional overlays.

    Later overlays replace scalar values and recursively merge mappings. Lists are
    replaced as a whole. Unknown keys are rejected by :func:`validate_config`.
    """

    merged = _read_yaml(path)
    for overlay in overlays:
        merged = _deep_merge(merged, _read_yaml(overlay))
    return validate_config(merged)


def validate_config(raw: Mapping[str, Any]) -> LinkConfig:
    """Validate a decoded YAML mapping and return an immutable configuration."""

    root = _mapping(raw, "configuration")
    _only_keys(
        root,
        {
            "schema_version",
            "node",
            "network",
            "phy",
            "mac",
            "radio",
            "simulation",
            "gui",
            "acceleration",
        },
        "configuration",
        optional={"duplex", "la", "link"},
    )

    schema_version = _integer(root, "schema_version", "configuration")
    if schema_version != 1:
        raise ConfigError(f"schema_version must be 1, got {schema_version}")

    node_raw = _section(root, "node", {"role", "node_id"})
    node = NodeConfig(
        role=_choice(node_raw, "role", "node", {"coordinator", "station"}),
        node_id=_bounded_int(node_raw, "node_id", "node", 0, 255),
    )

    network_raw = _section(root, "network", {"interface_name", "address", "mtu"})
    interface_name = _string(network_raw, "interface_name", "network")
    if not interface_name.startswith("ofdm") or len(interface_name) > 15:
        raise ConfigError("network.interface_name must start with 'ofdm' and be <= 15 chars")
    address = _string(network_raw, "address", "network")
    try:
        ipaddress.ip_interface(address)
    except ValueError as error:
        raise ConfigError(f"network.address is invalid: {address}") from error
    network = NetworkConfig(
        interface_name=interface_name,
        address=address,
        mtu=_bounded_int(network_raw, "mtu", "network", 576, 9000),
    )

    phy_raw = _section(
        root,
        "phy",
        {"sample_rate", "fft_len", "cyclic_prefix_len", "mcs", "center_frequency", "fec"},
        optional={"sync", "v5", "rx", "v6"},
    )
    sync = _sync_section(phy_raw)
    v5_tx = _v5_tx_section(phy_raw)
    rx = _rx_section(phy_raw)
    fec_raw = _mapping(phy_raw.get("fec"), "phy.fec")
    _only_keys(
        fec_raw,
        {"scheme", "code_rate", "decision_mode"},
        "phy.fec",
        optional={"max_iterations"},
    )
    fec = FecConfig(
        scheme=_choice(
            fec_raw,
            "scheme",
            "phy.fec",
            {"convolutional", "turbo", "uncoded", "turbo_rm"},
        ),
        code_rate=_choice(
            fec_raw, "code_rate", "phy.fec", {"1", "1/2", "1/3", "2/3", "3/4"}
        ),
        decision_mode=_choice(
            fec_raw,
            "decision_mode",
            "phy.fec",
            {"hard", "soft", "turbo"},
        ),
        max_iterations=(
            8
            if "max_iterations" not in fec_raw
            else _bounded_int(fec_raw, "max_iterations", "phy.fec", 2, 8)
        ),
    )
    if fec.max_iterations not in {2, 4, 6, 8}:
        raise ConfigError("phy.fec.max_iterations must be one of: 2, 4, 6, 8")
    if fec.scheme == "convolutional" and (
        fec.code_rate not in {"1/2", "1/3"} or fec.decision_mode not in {"hard", "soft"}
    ):
        raise ConfigError(
            "convolutional FEC requires code_rate 1/2 or 1/3 and hard or soft "
            "decision_mode"
        )
    if fec.scheme == "turbo" and (
        fec.code_rate != "1/3" or fec.decision_mode != "turbo"
    ):
        raise ConfigError("Turbo FEC requires code_rate 1/3 and turbo decision_mode")
    if fec.scheme == "turbo_rm" and (
        fec.code_rate not in {"1/3", "1/2", "2/3", "3/4"} or fec.decision_mode != "turbo"
    ):
        raise ConfigError(
            "rate-matched Turbo FEC (wire v5) requires code_rate 1/3, 1/2, 2/3 or 3/4 "
            "and turbo decision_mode"
        )
    if fec.scheme != "turbo_rm" and fec.code_rate in {"2/3", "3/4"}:
        raise ConfigError("code_rate 2/3 and 3/4 exist only for the turbo_rm scheme")
    if fec.scheme == "uncoded" and (
        fec.code_rate != "1" or fec.decision_mode not in {"hard", "soft"}
    ):
        raise ConfigError(
            "uncoded FEC requires code_rate 1 and hard or soft decision_mode"
        )
    fft_len = _bounded_int(phy_raw, "fft_len", "phy", 64, 4096)
    if fft_len & (fft_len - 1):
        raise ConfigError("phy.fft_len must be a power of two")
    cyclic_prefix_len = _bounded_int(
        phy_raw, "cyclic_prefix_len", "phy", 1, fft_len - 1
    )
    phy = PhyConfig(
        sample_rate=_bounded_int(phy_raw, "sample_rate", "phy", 100_000, 61_440_000),
        fft_len=fft_len,
        cyclic_prefix_len=cyclic_prefix_len,
        mcs=_choice(phy_raw, "mcs", "phy", {"qpsk", "qam16", "qam64"}),
        center_frequency=_bounded_int(
            phy_raw, "center_frequency", "phy", 1_000_000, 10_000_000_000
        ),
        fec=fec,
        sync=sync,
        v5=v5_tx,
        rx=rx,
        v6=_v6_section(phy_raw),
    )
    if phy.mcs == "qam64" and fec.scheme != "turbo_rm":
        raise ConfigError("phy.mcs qam64 is carried only by the turbo_rm scheme (wire v5)")

    mac_raw = _section(
        root,
        "mac",
        {
            "duplex",
            "arq_window",
            "max_retries",
            "max_fragment_payload",
            "max_pending_sdus",
            "retransmission_timeout_s",
            "tdd",
        },
        optional={"aggregation"},
    )
    tdd_raw = _section(
        mac_raw,
        "tdd",
        {
            "link_id",
            "beacon_duration_s",
            "downlink_duration_s",
            "guard_duration_s",
            "uplink_duration_s",
            "beacon_timeout_s",
        },
        parent="mac",
    )
    tdd = TddConfig(
        link_id=_bounded_int(tdd_raw, "link_id", "mac.tdd", 0, (1 << 32) - 1),
        beacon_duration_s=_positive_number(tdd_raw, "beacon_duration_s", "mac.tdd"),
        downlink_duration_s=_positive_number(tdd_raw, "downlink_duration_s", "mac.tdd"),
        guard_duration_s=_positive_number(tdd_raw, "guard_duration_s", "mac.tdd"),
        uplink_duration_s=_positive_number(tdd_raw, "uplink_duration_s", "mac.tdd"),
        beacon_timeout_s=_positive_number(tdd_raw, "beacon_timeout_s", "mac.tdd"),
    )
    if tdd.beacon_timeout_s <= tdd.superframe_duration:
        raise ConfigError("mac.tdd.beacon_timeout_s must exceed one superframe duration")
    mac = MacConfig(
        duplex=_choice(mac_raw, "duplex", "mac", {"tdd", "fdd"}),
        arq_window=_bounded_int(mac_raw, "arq_window", "mac", 1, 32),
        max_retries=_bounded_int(mac_raw, "max_retries", "mac", 0, 64),
        max_fragment_payload=_bounded_int(
            mac_raw, "max_fragment_payload", "mac", 1, 65529
        ),
        max_pending_sdus=_bounded_int(mac_raw, "max_pending_sdus", "mac", 1, 65535),
        retransmission_timeout_s=_positive_number(
            mac_raw, "retransmission_timeout_s", "mac"
        ),
        tdd=tdd,
        aggregation=_aggregation_section(mac_raw),
    )

    radio_raw = _section(
        root,
        "radio",
        {
            "adapter",
            "rf_enabled",
            "device_args",
            "rx_gain",
            "tx_gain",
            "bandwidth",
            "rx_antenna",
            "tx_antenna",
            "clock_source",
        },
    )
    device_args = radio_raw.get("device_args")
    if not isinstance(device_args, str) or (
        device_args and re.fullmatch(r"serial=[A-Za-z0-9]+", device_args) is None
    ):
        raise ConfigError("radio.device_args must be empty or serial=<serial>")
    radio = RadioConfig(
        adapter=_choice(radio_raw, "adapter", "radio", {"simulation", "uhd"}),
        rf_enabled=_boolean(radio_raw, "rf_enabled", "radio"),
        device_args=device_args,
        rx_gain=_bounded_number(radio_raw, "rx_gain", "radio", 0.0, 76.0),
        tx_gain=_bounded_number(radio_raw, "tx_gain", "radio", 0.0, 89.8),
        bandwidth=_bounded_number(
            radio_raw, "bandwidth", "radio", 200_000.0, 56_000_000.0
        ),
        rx_antenna=_choice(radio_raw, "rx_antenna", "radio", {"rx2", "tx/rx"}).upper(),
        tx_antenna=_choice(radio_raw, "tx_antenna", "radio", {"tx/rx"}).upper(),
        clock_source=_choice(radio_raw, "clock_source", "radio", {"internal"}),
    )

    simulation_raw = _section(
        root,
        "simulation",
        {
            "profile",
            "snr_db",
            "cfo_subcarrier_fraction",
            "sample_rate_offset_ppm",
            "amplitude_min",
            "amplitude_max",
            "taps",
        },
    )
    amplitude_min = _number(simulation_raw, "amplitude_min", "simulation")
    amplitude_max = _number(simulation_raw, "amplitude_max", "simulation")
    if amplitude_min <= 0 or amplitude_max < amplitude_min:
        raise ConfigError("simulation amplitude range must satisfy 0 < min <= max")
    cfo = _number(simulation_raw, "cfo_subcarrier_fraction", "simulation")
    if not 0 <= abs(cfo) <= 0.5:
        raise ConfigError("simulation.cfo_subcarrier_fraction magnitude must be <= 0.5")
    sfo = _number(simulation_raw, "sample_rate_offset_ppm", "simulation")
    if abs(sfo) > 1000:
        raise ConfigError("simulation.sample_rate_offset_ppm magnitude must be <= 1000")
    taps = _complex_taps(simulation_raw.get("taps"))
    simulation = SimulationConfig(
        profile=_string(simulation_raw, "profile", "simulation"),
        snr_db=_number(simulation_raw, "snr_db", "simulation"),
        cfo_subcarrier_fraction=cfo,
        sample_rate_offset_ppm=sfo,
        amplitude_min=amplitude_min,
        amplitude_max=amplitude_max,
        taps=taps,
    )

    gui_raw = _section(root, "gui", {"enabled"})
    gui = GuiConfig(enabled=_boolean(gui_raw, "enabled", "gui"))

    acceleration_raw = _section(
        root,
        "acceleration",
        {"backend", "device"},
        optional={
            "decode_workers",
            "cpu_cores",
            "rx_min_feed_samples",
            "rx_max_merge_wait_ms",
        },
    )
    acceleration_device = _string(acceleration_raw, "device", "acceleration").lower()
    if not re.fullmatch(r"cpu|cuda(?::(?:0|[1-9][0-9]*))?", acceleration_device):
        raise ConfigError(
            "acceleration.device must be 'cpu', 'cuda', or 'cuda:<non-negative index>'"
        )
    acceleration = AccelerationConfig(
        backend=_choice(acceleration_raw, "backend", "acceleration", {"native", "sionna"}),
        device=acceleration_device,
        decode_workers=_optional_bounded_int(
            acceleration_raw, "decode_workers", "acceleration", 0, MAX_DECODE_WORKERS
        ),
        cpu_cores=_optional_bounded_int(
            acceleration_raw, "cpu_cores", "acceleration", 0, MAX_CPU_CORES
        ),
        rx_min_feed_samples=_optional_bounded_int(
            acceleration_raw, "rx_min_feed_samples", "acceleration", 0, MAX_RX_MIN_FEED_SAMPLES
        ),
        rx_max_merge_wait_ms=(
            None
            if acceleration_raw.get("rx_max_merge_wait_ms") is None
            else _bounded_number(
                acceleration_raw,
                "rx_max_merge_wait_ms",
                "acceleration",
                0.0,
                MAX_RX_MERGE_WAIT_MS,
            )
        ),
    )
    if acceleration.backend == "native" and acceleration.device != "cpu":
        raise ConfigError("acceleration.device must be 'cpu' for the native backend")
    if fec.decision_mode in {"soft", "turbo"} and acceleration.backend != "native":
        raise ConfigError(
            f"phy.fec.decision_mode {fec.decision_mode} requires the native CPU backend; "
            "Sionna remains an optional oracle"
        )

    if radio.adapter == "uhd" and radio.rf_enabled:
        raise ConfigError(
            "radio.rf_enabled must remain false in YAML; use the explicit --enable-rf CLI guard"
        )
    if radio.adapter == "uhd" and phy.sample_rate not in {
        5_000_000, 10_000_000, 15_360_000, 20_000_000
    }:
        raise ConfigError(
            "phy.sample_rate must be 5, 10, 15.36, or 20 MS/s for the uhd adapter "
            "(15.36 MS/s needs a 30.72 MHz master clock: tested on B210 and NI USRP-2901)"
        )
    if radio.adapter == "uhd" and not 70_000_000 <= phy.center_frequency <= 6_000_000_000:
        raise ConfigError(
            "phy.center_frequency must be within 70 MHz to 6 GHz for the uhd adapter"
        )
    _check_v5_link_limits(phy, mac.aggregation)
    duplex = _duplex_section(root, phy) if "duplex" in root else None

    return LinkConfig(
        schema_version=schema_version,
        node=node,
        network=network,
        phy=phy,
        mac=mac,
        radio=radio,
        simulation=simulation,
        gui=gui,
        acceleration=acceleration,
        duplex=duplex,
        la=_la_section(root, phy),
        retx=_retx_section(root, phy),
    )


#: A node id travels in one LCP header byte; 0 and 255 are reserved.
_DUPLEX_NODE_IDS = (1, 254)


def _duplex_section(root: Mapping[str, Any], phy: PhyConfig) -> DuplexConfig:
    """Validate ``duplex``: two nodes whose frequencies mirror each other.

    FDD needs the two transmit frequencies at least one sample rate apart, and
    each node's transmit frequency must be the other's receive frequency.  LBT
    needs every node to transmit where it listens.
    """

    raw = _mapping(root.get("duplex"), "duplex")
    _only_keys(raw, {"mode", "nodes"}, "duplex", optional={"control_mcs_index", "lbt"})
    mode = _choice(raw, "mode", "duplex", {"fdd", "lbt"})
    control = (
        8 if "control_mcs_index" not in raw
        else _integer(raw, "control_mcs_index", "duplex")
    )
    _check_mcs(control, phy, "duplex.control_mcs_index")
    nodes_raw = raw.get("nodes")
    if not isinstance(nodes_raw, list) or len(nodes_raw) != 2:
        raise ConfigError("duplex.nodes must list exactly two nodes")
    nodes = []
    for index, entry in enumerate(nodes_raw):
        location = f"duplex.nodes[{index}]"
        entry = _mapping(entry, location)
        _only_keys(entry, {"node_id", "tx_frequency", "rx_frequency"}, location)
        nodes.append(
            DuplexNodeConfig(
                node_id=_bounded_int(entry, "node_id", location, *_DUPLEX_NODE_IDS),
                tx_frequency=_bounded_int(
                    entry, "tx_frequency", location, 70_000_000, 6_000_000_000
                ),
                rx_frequency=_bounded_int(
                    entry, "rx_frequency", location, 70_000_000, 6_000_000_000
                ),
            )
        )
    first, second = nodes
    if first.node_id == second.node_id:
        raise ConfigError("duplex.nodes must have different node_id values")
    if first.tx_frequency != second.rx_frequency or first.rx_frequency != second.tx_frequency:
        raise ConfigError(
            "duplex.nodes: each node's tx_frequency must be the other node's rx_frequency"
        )
    if mode == "fdd" and abs(first.tx_frequency - first.rx_frequency) < phy.sample_rate:
        raise ConfigError(
            "duplex mode fdd needs tx_frequency and rx_frequency at least one sample "
            f"rate ({phy.sample_rate} Hz) apart"
        )
    if mode == "lbt" and first.tx_frequency != first.rx_frequency:
        raise ConfigError("duplex mode lbt needs tx_frequency equal to rx_frequency")
    lbt = None
    if "lbt" in raw:
        if mode != "lbt":
            raise ConfigError("duplex.lbt applies to mode lbt only")
        lbt = _lbt_section(_mapping(raw.get("lbt"), "duplex.lbt"))
    elif mode == "lbt":
        lbt = LbtConfig()
    return DuplexConfig(mode=mode, control_mcs_index=control, nodes=tuple(nodes), lbt=lbt)


def _lbt_section(raw: Mapping[str, Any]) -> LbtConfig:
    defaults = LbtConfig()
    _only_keys(raw, set(), "duplex.lbt", optional=set(asdict(defaults)))
    values: dict[str, Any] = {}
    for key, low, high in (
        ("ed_threshold_db", 0.0, 40.0),
        ("slot_ms", 0.5, 50.0),
        ("post_tx_blank_ms", 0.0, 50.0),
    ):
        if key in raw:
            values[key] = _bounded_number(raw, key, "duplex.lbt", low, high)
    for key, low, high in (
        ("cw_min", 1, 1024),
        ("cw_max", 1, 1024),
        ("txop_bursts", 1, 16),
        ("rx_chunk_samples", 1024, 65536),
    ):
        if key in raw:
            values[key] = _bounded_int(raw, key, "duplex.lbt", low, high)
    lbt = LbtConfig(**values)
    if lbt.cw_max < lbt.cw_min:
        raise ConfigError("duplex.lbt.cw_max must not be below cw_min")
    return lbt


def _read_yaml(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    try:
        with config_path.open("r", encoding="utf-8") as stream:
            decoded = yaml.safe_load(stream)
    except OSError as error:
        raise ConfigError(f"cannot read configuration {config_path}: {error}") from error
    except yaml.YAMLError as error:
        raise ConfigError(f"invalid YAML in {config_path}: {error}") from error
    if decoded is None:
        raise ConfigError(f"configuration {config_path} is empty")
    return dict(_mapping(decoded, str(config_path)))


def _deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(dict(base))
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _section(
    parent_value: Mapping[str, Any],
    key: str,
    allowed: set[str],
    *,
    parent: str = "configuration",
    optional: set[str] | None = None,
) -> Mapping[str, Any]:
    section = _mapping(parent_value.get(key), f"{parent}.{key}")
    _only_keys(section, allowed, f"{parent}.{key}", optional=optional or set())
    return section


def _mapping(value: Any, location: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{location} must be a mapping")
    return value


def _only_keys(
    value: Mapping[str, Any],
    allowed: set[str],
    location: str,
    *,
    optional: set[str] | None = None,
) -> None:
    optional_keys = optional or set()
    unknown = sorted(set(value) - allowed - optional_keys)
    if unknown:
        raise ConfigError(f"unknown key(s) in {location}: {', '.join(unknown)}")
    missing = sorted(allowed - set(value))
    if missing:
        raise ConfigError(f"missing key(s) in {location}: {', '.join(missing)}")


def _string(value: Mapping[str, Any], key: str, location: str) -> str:
    result = value.get(key)
    if not isinstance(result, str) or not result:
        raise ConfigError(f"{location}.{key} must be a non-empty string")
    return result


def _integer(value: Mapping[str, Any], key: str, location: str) -> int:
    result = value.get(key)
    if isinstance(result, bool) or not isinstance(result, int):
        raise ConfigError(f"{location}.{key} must be an integer")
    return result


def _bounded_int(
    value: Mapping[str, Any], key: str, location: str, minimum: int, maximum: int
) -> int:
    result = _integer(value, key, location)
    if not minimum <= result <= maximum:
        raise ConfigError(f"{location}.{key} must be between {minimum} and {maximum}")
    return result


def _optional_bounded_int(
    value: Mapping[str, Any], key: str, location: str, minimum: int, maximum: int
) -> int | None:
    """A bounded integer, or ``None`` when the key is absent or null."""

    if value.get(key) is None:
        return None
    return _bounded_int(value, key, location, minimum, maximum)


def _number(value: Mapping[str, Any], key: str, location: str) -> float:
    result = value.get(key)
    if isinstance(result, bool) or not isinstance(result, (int, float)):
        raise ConfigError(f"{location}.{key} must be a number")
    return float(result)


def _positive_number(value: Mapping[str, Any], key: str, location: str) -> float:
    result = _number(value, key, location)
    if not math.isfinite(result) or result <= 0:
        raise ConfigError(f"{location}.{key} must be finite and positive")
    return result


#: Bench-measured defaults, used when ``phy.sync`` is absent.  They match
#: :class:`ofdm_link.phy.SyncConfig` so an unconfigured caller and a configured
#: one acquire identically.  Lowered from 0.40/0.40 once the receiver could
#: decode the bursts they were rejecting: see experiments/rx_improvement.
DEFAULT_DETECTION_THRESHOLD = 0.25
DEFAULT_CORRELATION_THRESHOLD = 0.30

#: Below this the coherent correlation stops separating a preamble from noise:
#: 140 s of measured signal-free air put the noise ceiling at 0.199.
MINIMUM_CORRELATION_THRESHOLD = 0.25


def _sync_section(phy_raw: Mapping[str, Any]) -> SyncConfigSection:
    """Validate the optional ``phy.sync`` block.

    Absent, both thresholds take their measured defaults, so every existing
    configuration keeps working and acquires exactly as the library does.
    """

    if "sync" not in phy_raw:
        return SyncConfigSection(
            detection_threshold=DEFAULT_DETECTION_THRESHOLD,
            correlation_threshold=DEFAULT_CORRELATION_THRESHOLD,
        )
    sync_raw = _mapping(phy_raw.get("sync"), "phy.sync")
    _only_keys(
        sync_raw,
        set(),
        "phy.sync",
        optional={"detection_threshold", "correlation_threshold"},
    )
    detection = (
        DEFAULT_DETECTION_THRESHOLD
        if "detection_threshold" not in sync_raw
        else _bounded_number(sync_raw, "detection_threshold", "phy.sync", 0.05, 1.0)
    )
    correlation = (
        DEFAULT_CORRELATION_THRESHOLD
        if "correlation_threshold" not in sync_raw
        else _bounded_number(
            sync_raw,
            "correlation_threshold",
            "phy.sync",
            MINIMUM_CORRELATION_THRESHOLD,
            1.0,
        )
    )
    return SyncConfigSection(
        detection_threshold=detection,
        correlation_threshold=correlation,
    )


def _v5_tx_section(phy_raw: Mapping[str, Any]) -> V5TxConfigSection:
    """Validate the optional ``phy.v5`` block; absent keys take the defaults."""

    defaults = V5TxConfigSection()
    if "v5" not in phy_raw:
        return defaults
    raw = _mapping(phy_raw.get("v5"), "phy.v5")
    _only_keys(
        raw,
        set(),
        "phy.v5",
        optional={"guard_pre_samples", "guard_post_samples", "scrambler"},
    )
    return V5TxConfigSection(
        guard_pre_samples=(
            _bounded_int(raw, "guard_pre_samples", "phy.v5", 0, 256)
            if "guard_pre_samples" in raw
            else defaults.guard_pre_samples
        ),
        guard_post_samples=(
            _bounded_int(raw, "guard_post_samples", "phy.v5", 0, 256)
            if "guard_post_samples" in raw
            else defaults.guard_post_samples
        ),
        scrambler=(
            _boolean(raw, "scrambler", "phy.v5") if "scrambler" in raw else defaults.scrambler
        ),
    )


def _v6_section(phy_raw: Mapping[str, Any]) -> V6ConfigSection:
    """Validate the optional ``phy.v6`` block; absent keys take the defaults."""

    defaults = V6ConfigSection()
    if "v6" not in phy_raw:
        return defaults
    raw = _mapping(phy_raw.get("v6"), "phy.v6")
    _only_keys(
        raw, set(), "phy.v6",
        optional={"enabled_tx", "long_rx", "midamble_symbols", "midamble_symbols_long", "fec"},
    )
    fec = _mapping(raw.get("fec", {}), "phy.v6.fec")
    _only_keys(fec, set(), "phy.v6.fec", optional={"max_iterations"})
    intervals = {}
    for name in ("midamble_symbols", "midamble_symbols_long"):
        intervals[name] = _integer(raw, name, "phy.v6") if name in raw else getattr(defaults, name)
        if intervals[name] not in {0, 32, 64, 128}:
            raise ConfigError(f"phy.v6.{name} must be one of: 0, 32, 64, 128")
    return V6ConfigSection(
        enabled_tx=(
            _boolean(raw, "enabled_tx", "phy.v6") if "enabled_tx" in raw else defaults.enabled_tx
        ),
        long_rx=_boolean(raw, "long_rx", "phy.v6") if "long_rx" in raw else defaults.long_rx,
        **intervals,
        fec_max_iterations=(
            _bounded_int(fec, "max_iterations", "phy.v6.fec", 1, 100)
            if "max_iterations" in fec
            else defaults.fec_max_iterations
        ),
    )


def _la_section(root: Mapping[str, Any], phy: PhyConfig) -> LaConfig:
    """Validate the optional ``la`` block; absent keys take the defaults."""

    if "la" not in root:
        return LaConfig()
    raw = _mapping(root.get("la"), "la")
    _only_keys(raw, set(), "la", optional={"robust_mcs", "robust_mcs_long", "control"})
    defaults = LaConfig()
    robust, robust_long = defaults.robust_mcs, defaults.robust_mcs_long
    if "robust_mcs" in raw:
        robust = _integer(raw, "robust_mcs", "la")
        _check_mcs(robust, phy, "la.robust_mcs")
    if "robust_mcs_long" in raw:
        robust_long = _integer(raw, "robust_mcs_long", "la")
        if robust_long not in range(20, 24):
            raise ConfigError("la.robust_mcs_long must be a long-range entry: MCS 20-23")
    return LaConfig(robust, robust_long, _la_control_section(raw))


def _la_control_section(la_raw: Mapping[str, Any]) -> LaControlConfig:
    if "control" not in la_raw:
        return LaControlConfig()
    raw = _mapping(la_raw.get("control"), "la.control")
    numbers = ("enter_snr_db", "exit_snr_db", "silent_s", "exit_hold_s")
    _only_keys(raw, set(), "la.control", optional={"mode", *numbers})
    values: dict[str, Any] = {
        name: _number(raw, name, "la.control") for name in numbers if name in raw
    }
    if "mode" in raw:
        values["mode"] = _choice(raw, "mode", "la.control", {"auto", "normal", "long"})
    control = LaControlConfig(**values)
    if control.exit_snr_db < control.enter_snr_db:
        raise ConfigError("la.control.exit_snr_db must not be below enter_snr_db")
    if control.silent_s <= 0 or control.exit_hold_s < 0:
        raise ConfigError("la.control.silent_s must be positive and exit_hold_s not negative")
    return control


def _retx_section(root: Mapping[str, Any], phy: PhyConfig) -> RetxConfig:
    """Validate the optional ``link.retx`` block; absent keys take the defaults."""

    if "link" not in root:
        return RetxConfig()
    link = _mapping(root.get("link"), "link")
    _only_keys(link, set(), "link", optional={"retx"})
    if "retx" not in link:
        return RetxConfig()
    raw = _mapping(link.get("retx"), "link.retx")
    names = {"max_retx", "lifetime_ms", "rto_ms", "max_airtime_share", "reorder_hold_ms"}
    _only_keys(raw, set(), "link.retx", optional={"mode", *names})
    values: dict[str, Any] = {
        name: _positive_number(raw, name, "link.retx")
        for name in names & raw.keys()
        if name != "max_retx" and not (name == "rto_ms" and raw[name] is None)
    }
    if "max_retx" in raw:
        values["max_retx"] = _bounded_int(raw, "max_retx", "link.retx", 1, 3)
    if "mode" in raw:
        values["mode"] = _choice(raw, "mode", "link.retx", {"off", "arq"})
    retx = RetxConfig(**values)
    if retx.max_airtime_share > 1.0:
        raise ConfigError("link.retx.max_airtime_share must be at most 1")
    if retx.mode != "off" and not phy.v6.enabled_tx:
        raise ConfigError("link.retx.mode needs phy.v6.enabled_tx: only the new format can")
    return retx


def _check_mcs(index: int, phy: PhyConfig, location: str) -> None:
    """An MCS this configuration can send, or ConfigError."""

    from ofdm_link.phy.mcs_table import McsTableError, mcs_entry, why_not_sendable

    try:
        reason = why_not_sendable(mcs_entry(index), v6_tx=phy.v6.enabled_tx)
    except McsTableError as error:
        reason = str(error)
    if reason is not None:
        raise ConfigError(f"{location}: {reason}")


def _rx_section(phy_raw: Mapping[str, Any]) -> RxConfigSection:
    """Validate the optional ``phy.rx`` block; absent keys take the defaults.

    The v5 coherent thresholds share the legacy floor's reasoning: below
    about 0.2 the coherent stages stop separating a preamble from noise, so
    they are bounded well away from zero.
    """

    defaults = RxConfigSection()
    if "rx" not in phy_raw:
        return defaults
    raw = _mapping(phy_raw.get("rx"), "phy.rx")
    booleans = {
        "legacy_acquisition",
        "v5_acquisition",
        "acquisition_prefilter",
        "ltf_average",
        "channel_smoothing",
        "sig_channel_training",
    }
    numbers = {
        "v5_detection_threshold": (0.02, 1.0),
        "v5_stf_threshold": (0.10, 1.0),
        "v5_correlation_threshold": (0.10, 1.0),
        "v5_balance_ratio": (0.05, 1.0),
        # (0, 1] in the decoder; below 0.05 it passes nothing useful on.
        "turbo_extrinsic_scale": (0.05, 1.0),
    }
    _only_keys(
        raw,
        set(),
        "phy.rx",
        optional=booleans
        | set(numbers)
        | {
            "llr_noise_source",
            "max_psdu_bytes",
            "turbo_max_iterations",
            "fft_backoff_samples",
            "snr_fft_advance_samples",
            "pilot_tracking",
            "delay_window",
        },
    )
    values: dict[str, Any] = {}
    for key in booleans & set(raw):
        values[key] = _boolean(raw, key, "phy.rx")
    for key, (low, high) in numbers.items():
        if key in raw:
            values[key] = _bounded_number(raw, key, "phy.rx", low, high)
    if "llr_noise_source" in raw:
        values["llr_noise_source"] = _choice(
            raw, "llr_noise_source", "phy.rx", {"max", "header", "ltf"}
        )
    if "pilot_tracking" in raw:
        values["pilot_tracking"] = _choice(raw, "pilot_tracking", "phy.rx", {"burst", "symbol"})
    if "delay_window" in raw:
        values["delay_window"] = _choice(raw, "delay_window", "phy.rx", {"auto", "fixed"})
    if "max_psdu_bytes" in raw:
        values["max_psdu_bytes"] = _bounded_int(raw, "max_psdu_bytes", "phy.rx", 19, 65535)
    if "turbo_max_iterations" in raw:
        values["turbo_max_iterations"] = _bounded_int(
            raw, "turbo_max_iterations", "phy.rx", 2, 8
        )
        if values["turbo_max_iterations"] not in {2, 4, 6, 8}:
            raise ConfigError("phy.rx.turbo_max_iterations must be one of: 2, 4, 6, 8")
    if "fft_backoff_samples" in raw:
        values["fft_backoff_samples"] = _bounded_int(raw, "fft_backoff_samples", "phy.rx", 0, 8)
    if "snr_fft_advance_samples" in raw:
        values["snr_fft_advance_samples"] = _bounded_int(
            raw, "snr_fft_advance_samples", "phy.rx", 0, 8
        )
    section = RxConfigSection(**{**asdict(defaults), **values})
    if not (section.legacy_acquisition or section.v5_acquisition):
        raise ConfigError("phy.rx must leave at least one acquisition family enabled")
    return section


def _check_v5_link_limits(phy: PhyConfig, aggregation: AggregationConfigSection) -> None:
    """Refuse transmit caps this configuration's own receiver cannot take.

    One configuration describes both ends of the link, so an aggregate the
    transmitter may build must be one the receiver accepts: a PSDU above
    ``phy.rx.max_psdu_bytes`` is rejected as a header failure, and a burst
    longer than the receiver's timing correction covers at the worst-case
    50 ppm sample-clock offset drifts out of it.
    """

    from ofdm_link.phy.burst_v5 import V5_MAX_TRACKED_BURST_SAMPLES, WORST_CASE_SFO_PPM

    if aggregation.max_psdu_bytes > phy.rx.max_psdu_bytes:
        raise ConfigError(
            f"mac.aggregation.max_psdu_bytes ({aggregation.max_psdu_bytes}) exceeds "
            f"phy.rx.max_psdu_bytes ({phy.rx.max_psdu_bytes}): receivers would reject "
            "the largest aggregates; lower the first or raise the second"
        )
    longest_ms = V5_MAX_TRACKED_BURST_SAMPLES / phy.sample_rate * 1e3
    if aggregation.max_burst_airtime_ms > longest_ms:
        raise ConfigError(
            f"mac.aggregation.max_burst_airtime_ms must be at most {longest_ms:g} ms at "
            f"{phy.sample_rate} S/s: {V5_MAX_TRACKED_BURST_SAMPLES} samples is the longest "
            f"burst whose drift at {WORST_CASE_SFO_PPM:g} ppm the receiver's timing "
            "correction covers"
        )


def _aggregation_section(mac_raw: Mapping[str, Any]) -> AggregationConfigSection:
    """Validate the optional ``mac.aggregation`` block (wire-v5 transmitters)."""

    defaults = AggregationConfigSection()
    if "aggregation" not in mac_raw:
        return defaults
    raw = _mapping(mac_raw.get("aggregation"), "mac.aggregation")
    _only_keys(
        raw,
        set(),
        "mac.aggregation",
        optional={
            "enabled",
            "max_wait_ms",
            "max_subframes",
            "max_psdu_bytes",
            "max_burst_airtime_ms",
            "min_burst_interval_ms",
        },
    )
    values: dict[str, Any] = {}
    if "enabled" in raw:
        values["enabled"] = _boolean(raw, "enabled", "mac.aggregation")
    if "max_wait_ms" in raw:
        values["max_wait_ms"] = _bounded_number(raw, "max_wait_ms", "mac.aggregation", 0.0, 1000.0)
    if "max_subframes" in raw:
        values["max_subframes"] = _bounded_int(raw, "max_subframes", "mac.aggregation", 1, 64)
    if "max_psdu_bytes" in raw:
        values["max_psdu_bytes"] = _bounded_int(
            raw, "max_psdu_bytes", "mac.aggregation", 19, 65535
        )
    if "max_burst_airtime_ms" in raw:
        values["max_burst_airtime_ms"] = _bounded_number(
            raw, "max_burst_airtime_ms", "mac.aggregation", 0.1, 100.0
        )
    if "min_burst_interval_ms" in raw:
        values["min_burst_interval_ms"] = _bounded_number(
            raw, "min_burst_interval_ms", "mac.aggregation", 0.0, 50.0
        )
    return AggregationConfigSection(**{**asdict(defaults), **values})


def _bounded_number(
    value: Mapping[str, Any],
    key: str,
    location: str,
    minimum: float,
    maximum: float,
) -> float:
    result = _number(value, key, location)
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ConfigError(f"{location}.{key} must be between {minimum:g} and {maximum:g}")
    return result


def _boolean(value: Mapping[str, Any], key: str, location: str) -> bool:
    result = value.get(key)
    if not isinstance(result, bool):
        raise ConfigError(f"{location}.{key} must be true or false")
    return result


def _choice(value: Mapping[str, Any], key: str, location: str, choices: set[str]) -> str:
    result = _string(value, key, location).lower()
    if result not in choices:
        raise ConfigError(f"{location}.{key} must be one of: {', '.join(sorted(choices))}")
    return result


def _complex_taps(value: Any) -> tuple[complex, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError("simulation.taps must be a non-empty list")
    taps: list[complex] = []
    for index, pair in enumerate(value):
        if not isinstance(pair, list) or len(pair) != 2:
            raise ConfigError(f"simulation.taps[{index}] must be [real, imag]")
        real, imag = pair
        if (
            isinstance(real, bool)
            or isinstance(imag, bool)
            or not isinstance(real, (int, float))
            or not isinstance(imag, (int, float))
        ):
            raise ConfigError(f"simulation.taps[{index}] values must be numbers")
        taps.append(complex(real, imag))
    return tuple(taps)
