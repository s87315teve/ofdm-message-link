"""Command line of ``node_app``: one bidirectional node per Pluto or USRP B210.

A node transmits on its own frequency and receives the peer's at the same
time (FDD).  Everything a node needs comes from one profile with a
``duplex`` section and its node id: the two frequencies, the ports, the
scrambler seed range.  The flags shared with tx_app and rx_app come from
:mod:`.options` and keep their meaning; ``--gain`` is refused because a node
has two gains (``--tx-gain`` and ``--rx-gain``).

Ports, ``base = 52200 + 10 * node_id`` (no clash with the one-way apps'
52001/52002, the scripts' 52012/52022, or the UDP sample transport 52101):

======  =======  ======  =======  ====================  ================
node    ingress  egress  control  UDP sample transport  reliable ingress
======  =======  ======  =======  ====================  ================
1       52211    52212   52213    52214                 52215
2       52221    52222   52223    52224                 52225
======  =======  ======  =======  ====================  ================

The reliable ingress is open only with ``link.retx.mode: arq``: what is lost of the
packets that come in there is sent again.

``egress`` is where this node delivers what it received; with ``--transport
udp`` a node sends its samples to the peer's sample port, which makes a
radio-free duplex link on one PC.

Gains depend on the radio: a Pluto's TX gain is its attenuator, -89.75 to
0 dB; a B210's is an amplifier gain, 0 to 89.75 dB (RX 0 to 76 dB).  The
defaults are the quietest TX setting of each (Pluto -89.75 dB, B210 0 dB) and
RX 15 dB (Pluto, udp) or 30 dB (B210).  ``--tx-gain``, ``--rx-gain`` and
``--gain-profile`` are checked against the range of ``--transport``.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass
from pathlib import Path

from ofdm_link.phy.mcs_table import McsTableEntry, mcs_entry, why_not_sendable
from ofdm_link.phy.sync_v5 import MAX_FFT_BACKOFF_SAMPLES

from . import log_limits, options
from .link import node_seed_range

DEFAULT_NODE_OVERLAY = "configs/profiles/duplex_fdd_2420_2460.yaml"
NODE_IDS = (1, 2)
PORT_BASE = 52200
DEFAULT_TX_GAIN_DB = -89.75
DEFAULT_RX_GAIN_DB = 15.0
MIN_TX_GAIN_DB = -89.75
MAX_TX_GAIN_DB = 0.0
# USRP B210 (--transport uhd): amplifier gains, not an attenuator.
UHD_DEFAULT_TX_GAIN_DB = 0.0
UHD_DEFAULT_RX_GAIN_DB = 30.0
UHD_MIN_TX_GAIN_DB = 0.0
UHD_MAX_TX_GAIN_DB = 89.75
UHD_MAX_RX_GAIN_DB = 76.0
DEFAULT_DECODE_WORKERS = 3
# --rx-inline-decode-samples: the longest burst segment (samples) the receive thread decodes
# itself while the decode workers are idle; 0 = never.  4096 at 10 MS/s takes a control burst
# and a datagram of up to ~150 B at MCS 8 or ~900 B at MCS 17: about 1-2 ms on the receive
# thread on a PC, against about 4.6 ms (median) for the round trip through a worker
# (W2, 2026-12-18, UDP node at 300 bursts/s).
DEFAULT_RX_INLINE_DECODE_SAMPLES = 4096
MAX_RX_INLINE_DECODE_SAMPLES = 1_000_000
DEFAULT_LINK_ADAPTATION = "olla"
DEFAULT_REPORTER = "default"
ISM_BAND_HZ = (2_400_000_000.0, 2_483_500_000.0)
# Scrambler seeds per node: a free PHY-level direction id (design section 3.1).
SEED_RANGES = {node_id: node_seed_range(node_id) for node_id in NODE_IDS}


@dataclass(frozen=True, slots=True)
class NodePorts:
    ingress: int
    egress: int
    control: int
    udp_sample: int
    reliable_ingress: int


def node_ports(node_id: int) -> NodePorts:
    if node_id not in NODE_IDS:
        raise ValueError(f"node id must be one of {NODE_IDS}")
    base = PORT_BASE + 10 * node_id
    return NodePorts(ingress=base + 1, egress=base + 2, control=base + 3, udp_sample=base + 4,
                     reliable_ingress=base + 5)


def peer_id(node_id: int) -> int:
    return 2 if node_id == 1 else 1


def tx_gain_range(transport: str) -> tuple[float, float]:
    """The TX gains ``--transport`` accepts: a Pluto's attenuator, or a B210's amplifier."""

    if transport == "uhd":
        return (UHD_MIN_TX_GAIN_DB, UHD_MAX_TX_GAIN_DB)
    return (MIN_TX_GAIN_DB, MAX_TX_GAIN_DB)


def rx_gain_range(transport: str) -> tuple[float, float] | None:
    """The RX gains ``--transport`` accepts; None = left to the device (Pluto, udp)."""

    return (0.0, UHD_MAX_RX_GAIN_DB) if transport == "uhd" else None


def default_gains(transport: str) -> tuple[float, float]:
    """(TX, RX) defaults: the quietest TX setting of the radio, and its usual RX gain."""

    if transport == "uhd":
        return (UHD_DEFAULT_TX_GAIN_DB, UHD_DEFAULT_RX_GAIN_DB)
    return (DEFAULT_TX_GAIN_DB, DEFAULT_RX_GAIN_DB)


def parse_gain_profile(
    text: str, gain_range: tuple[float, float] = (MIN_TX_GAIN_DB, MAX_TX_GAIN_DB)
) -> tuple[tuple[float, float], ...]:
    """``"0:-5,30:-20,60:-5"`` → ((0.0, -5.0), (30.0, -20.0), (60.0, -5.0)).

    Times are seconds from ready, non-negative and increasing; gains are TX
    gains inside ``gain_range`` (default a Pluto's, -89.75 to 0 dB; see
    :func:`tx_gain_range`).
    """

    low, high = gain_range

    steps: list[tuple[float, float]] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        when, colon, gain = part.partition(":")
        if not colon:
            raise argparse.ArgumentTypeError(f"'{part}' is not t:gain")
        try:
            t, g = float(when), float(gain)
        except ValueError:
            raise argparse.ArgumentTypeError(f"'{part}' is not t:gain in numbers") from None
        if not (math.isfinite(t) and t >= 0.0):
            raise argparse.ArgumentTypeError(f"time {when} must be >= 0 s")
        if not low <= g <= high:
            raise argparse.ArgumentTypeError(f"gain {gain} dB is outside {low:g}..{high:g} dB")
        if steps and t <= steps[-1][0]:
            raise argparse.ArgumentTypeError("gain-profile times must increase")
        steps.append((t, g))
    if not steps:
        raise argparse.ArgumentTypeError("the gain profile is empty")
    return tuple(steps)


class GainSchedule:
    """The due steps of a gain profile, each returned once."""

    def __init__(self, steps: tuple[tuple[float, float], ...] = ()) -> None:
        self._steps = list(steps)
        self._next = 0

    def due(self, elapsed_s: float) -> list[tuple[float, float]]:
        steps = []
        while self._next < len(self._steps) and self._steps[self._next][0] <= elapsed_s:
            steps.append(self._steps[self._next])
            self._next += 1
        return steps

    @property
    def finished(self) -> bool:
        return self._next >= len(self._steps)


def _gain(value: str) -> float:
    gain = float(value)
    if not math.isfinite(gain):
        raise argparse.ArgumentTypeError("must be a finite number of dB")
    return gain


def _lo_offset(value: str) -> float:
    parsed = float(value)
    if not (math.isfinite(parsed) and abs(parsed) <= 28e6):
        raise argparse.ArgumentTypeError("must be within +-28 MHz (0 = no offset)")
    return parsed


def _port(value: str) -> int:
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be 0-65535")
    return port


def _positive(value: str) -> float:
    parsed = float(value)
    if not (math.isfinite(parsed) and parsed > 0):
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


#: Largest --tx-guard-us: 20 ms of zeros before every burst is far past any
#: key-up transient seen (bench: 1 ms already settles the B210).
MAX_TX_GUARD_US = 20_000.0


def _tx_guard_us(value: str) -> float:
    parsed = float(value)
    if not (math.isfinite(parsed) and 0.0 <= parsed <= MAX_TX_GUARD_US):
        raise argparse.ArgumentTypeError(f"must be 0 to {MAX_TX_GUARD_US:g} us")
    return parsed


def _tx_lead_ms(value: str) -> float:
    # No lower bound on purpose: a sweep down to 1-2 ms is what it is for.
    parsed = float(value)
    if not (math.isfinite(parsed) and parsed > 0.0):
        raise argparse.ArgumentTypeError("must be a finite positive number of ms")
    return parsed


def _snr_fft_advance(value: str) -> int:
    parsed = int(value)
    if not 0 <= parsed <= MAX_FFT_BACKOFF_SAMPLES:
        raise argparse.ArgumentTypeError(f"must be 0 to {MAX_FFT_BACKOFF_SAMPLES}")
    return parsed


def _inline_samples(value: str) -> int:
    parsed = int(value)
    if not 0 <= parsed <= MAX_RX_INLINE_DECODE_SAMPLES:
        raise argparse.ArgumentTypeError(f"must be 0 to {MAX_RX_INLINE_DECODE_SAMPLES}")
    return parsed


def _duty(value: str) -> float:
    parsed = float(value)
    if not 0.05 <= parsed <= 1.0:
        raise argparse.ArgumentTypeError("must be between 0.05 and 1")
    return parsed


def _kernel_buffers(value: str) -> int:
    parsed = int(value)
    if not 1 <= parsed <= 64:
        raise argparse.ArgumentTypeError("must be 1-64")
    return parsed


def _mcs_index(value: str) -> int:
    index = int(value)
    try:
        mcs_entry(index)
    except Exception:
        raise argparse.ArgumentTypeError(f"{value} is not an MCS index") from None
    return index


# Help texts of the shared tx_app/rx_app options that mean something else here.
_NODE_HELP = {
    "--overlay": (
        "configuration overlay, repeatable; it needs a duplex section "
        f"(default: {DEFAULT_NODE_OVERLAY})"
    ),
    "--transport": (
        "udp (default) is a radio-free duplex link through localhost sample ports; pluto "
        "drives one ADALM-Pluto for both directions; uhd drives one USRP B210 (TX on one "
        "front end, RX on the other)"
    ),
    "--channel": "uhd: the RX front end, 0 = RF A, 1 = RF B (default 1); TX uses the other",
    "--antenna": "uhd: the RX antenna port, TX/RX (default) or RX2; TX is always TX/RX",
    "--udp-port": "not used by node_app: the sample ports are --udp-listen-port/--udp-peer-port",
    "--gain": "refused: a node has two gains, use --tx-gain and --rx-gain",
}


def _set_help(parser: argparse.ArgumentParser, helps: dict[str, str]) -> None:
    for action in parser._actions:
        for flag in action.option_strings:
            if flag in helps:
                action.help = helps[flag]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ofdm-message-node",
        description=(
            "One node of a bidirectional OFDM link: transmits and receives at once on "
            "one Pluto or one USRP B210 (FDD), with feedback and link adaptation. GUI or "
            "--headless."
        ),
    )
    options.add_common_arguments(parser)
    options.add_overload_argument(parser)
    _set_help(parser, _NODE_HELP)
    node = parser.add_argument_group("node")
    node.add_argument("--node-id", type=int, choices=NODE_IDS, required=True,
                      help="which entry of duplex.nodes this process is; sets the ports")
    node.add_argument("--tx-freq", type=float, default=None, metavar="HZ",
                      help="transmit frequency (default: the profile's for this node)")
    node.add_argument("--rx-freq", type=float, default=None, metavar="HZ",
                      help="receive frequency (default: the profile's for this node)")
    node.add_argument("--tx-gain", type=_gain, default=None,
                      help=("TX gain in dB: Pluto -89.75 to 0 (default -89.75), B210 0 to 89.75 "
                            "(default 0)"))
    node.add_argument("--rx-gain", type=_gain, default=None,
                      help="RX gain in dB (default 15; B210 0 to 76, default 30)")
    node.add_argument("--rx-analog-bw", type=_positive, default=None, metavar="HZ",
                      help="AD9361 RX analog filter bandwidth (default: the sample rate)")
    node.add_argument("--tx-lo-offset", type=_lo_offset, default=None, metavar="HZ",
                      help=("uhd: tune the TX LO this far from the carrier so its leakage "
                            "misses the peer's RX band (default 8e6; 0 = none)"))
    node.add_argument("--tx-analog-bw", type=_positive, default=None, metavar="HZ",
                      help="uhd: TX analog filter bandwidth (default: wide enough for the "
                           "LO-offset signal, at least 25e6; 25e6 reproduces the pre-2.0 setting)")
    node.add_argument("--tx-guard-us", type=_tx_guard_us, default=None, metavar="US",
                      help=("uhd: zeros sent before every burst so the front end settles after "
                            "key-up, in microseconds (default: the sink's 250; each burst then "
                            "takes this much more air time)"))
    node.add_argument("--tx-lead-ms", type=_tx_lead_ms, default=None, metavar="MS",
                      help=("uhd: time each burst this far past the device clock, in "
                            "milliseconds (default: the sink's 50); any positive value, but too "
                            "short and UHD gets the burst late (dropped) or underflows"))
    node.add_argument("--tx-auto-lead-ms", type=_tx_lead_ms, default=None, metavar="MS",
                      help=("uhd: lengthen the TX lead after UHD reports a late burst or an "
                            "underflow, up to MS, and step it back to --tx-lead-ms (the floor) "
                            "after 5 s without one (default: off, the lead stays as set)"))
    node.add_argument("--tx-max-scheduled-ms", type=_tx_lead_ms, default=None, metavar="MS",
                      help=("uhd: refuse a burst while the timed air not yet over (from now to "
                            "the end of the last burst handed to the radio, the lead included) "
                            "plus the bursts waiting in the sink would pass MS; the transmit "
                            "worker waits (default: off, only the 16-burst queue bounds it)"))
    node.add_argument("--tx-usb-tail-pad", choices=("on", "off"), default=None,
                      help=("uhd: append one zero sample to a burst whose last USB packet "
                            "would end on a USB packet boundary; without it the B210 holds "
                            "that packet until the next burst's data and underflows when a "
                            "gap comes first (default: on)"))
    node.add_argument("--tx-keyed-runs", choices=("on", "off"), default=None,
                      help=("uhd: on = a burst that can start right where the one before ends is "
                            "sent on without switching the transmitter off, so without the guard "
                            "zeros; with nothing to send it is switched off; off = every "
                            "burst switches it on and off (default: on)"))
    node.add_argument("--tx-queue-max-wait-ms", type=_tx_lead_ms, default=None, metavar="MS",
                      help=("refuse a new message (counted as ingress_dropped_queue_full) while "
                            "the oldest one in the transmit queue has waited longer than MS "
                            "(default: off, only the 256-message queue bounds it)"))
    node.add_argument("--rx-kernel-buffers", type=_kernel_buffers, default=4, metavar="N",
                      help="libiio RX kernel buffers (default 4; 8 rides out longer USB stalls)")
    node.add_argument("--tx-duty-cap", type=_duty, default=0.7, metavar="D",
                      help=("pluto: keep the TX duty at or below D (default 0.7: above it USB 2.0 "
                            "cannot also carry the 5 MS/s RX stream); 1 = no cap"))
    node.add_argument("--peak-amplitude", type=float, default=0.7,
                      help="scale each burst to this peak magnitude (default: 0.7)")
    node.add_argument("--headless", action="store_true",
                      help="no window: implies --auto-start; pluto and uhd need --serial")
    node.add_argument("--duration", type=_positive, default=None, metavar="S",
                      help="stop S seconds after ready (headless)")
    node.add_argument("--gain-profile", default=None, metavar="T:DB,...",
                      help=("scheduled TX gain, seconds from ready, e.g. '0:-5,30:-20,60:-5' "
                            "(gains in the --tx-gain range of the transport)"))
    node.add_argument("--control-port", type=_port, default=None, metavar="P",
                      help="localhost UDP JSON control socket (default: per node; 0 = off)")
    node.add_argument("--decode-workers", type=options.decode_workers_argument,
                      default=None, metavar="N",
                      help=("payload decode worker processes, 1-64 (default: "
                            "acceleration.decode_workers in the configuration, else "
                            f"{DEFAULT_DECODE_WORKERS})"))
    options.add_receive_feed_arguments(node)
    node.add_argument("--rx-inline-decode-samples", type=_inline_samples,
                      default=DEFAULT_RX_INLINE_DECODE_SAMPLES, metavar="N",
                      help=("with decode workers: a burst of at most N samples is decoded on the "
                            "receive thread when no burst is with the workers, which saves the "
                            "round trip to them; 0 = always the workers "
                            f"(default {DEFAULT_RX_INLINE_DECODE_SAMPLES})"))
    node.add_argument("--snr-db", type=float, default=None,
                      help="udp transport only: add AWGN at this SNR")
    node.add_argument("--snr-fft-advance", type=_snr_fft_advance, default=None, metavar="N",
                      help=("start both FFT windows of the preamble SNR estimate N samples "
                            f"early, 0-{MAX_FFT_BACKOFF_SAMPLES} (default: phy.rx."
                            "snr_fft_advance_samples, 0 = the v2.1.0 estimate); moves the SNR "
                            "in --events, the stats and the feedback to link adaptation, "
                            "not decoding"))

    la = parser.add_argument_group("link adaptation")
    la.add_argument("--link-adaptation", default=DEFAULT_LINK_ADAPTATION, metavar="SPEC",
                    help=("olla (two-loop, the default), fixed (stays at --mcs-index), arf, "
                          "package.module:Class or path/file.py:Class "
                          f"(default: {DEFAULT_LINK_ADAPTATION}, starting at --mcs-index)"))
    la.add_argument("--link-adaptation-arg", action="append", default=[], metavar="K=V",
                    help="keyword argument for the LA class, repeatable")
    la.add_argument("--feedback-reporter", default=DEFAULT_REPORTER, metavar="SPEC",
                    help=f"RX-side measurement and reporting module (default: {DEFAULT_REPORTER})")
    la.add_argument("--feedback-reporter-arg", action="append", default=[], metavar="K=V",
                    help="keyword argument for the reporter class, repeatable")
    la.add_argument("--control-mcs-index", type=_mcs_index, default=None, metavar="N",
                    help="MCS of control-only bursts (default: the profile's, else 8); not "
                         "used with phy.v6.enabled_tx, which takes la.robust_mcs and "
                         "la.robust_mcs_long")
    la.add_argument("--la-log", default=None, metavar="PATH",
                    help="append every LA decision and feedback report as JSON lines")

    files = parser.add_argument_group("logs and ports")
    files.add_argument("--stats-log", default=None, metavar="PATH",
                       help="append one JSON stats line every 0.5 s")
    files.add_argument("--stats-log-max-mb", type=float, default=log_limits.DEFAULT_MAX_MB,
                       metavar="MB",
                       help=("rotate the stats log when it would pass this many MiB; 0 = no cap "
                             f"(default: {log_limits.DEFAULT_MAX_MB:g})"))
    files.add_argument("--stats-log-backups", type=int, default=log_limits.DEFAULT_BACKUPS,
                       metavar="N",
                       help=f"rotated stats logs to keep (default: {log_limits.DEFAULT_BACKUPS})")
    files.add_argument("--events", default=None, metavar="PATH",
                       help=("headless: append per-burst receive events as JSON lines (preamble "
                             "SNR, noise variance, clipping, header/payload/FCS outcome, device "
                             "and host time), plus gain, frequency, lock and overflow events; "
                             "off by default (docs/07-reference.md 7.11)"))
    files.add_argument("--events-lock-timeout", type=_positive, default=1.0, metavar="S",
                       help=("with --events: no header from the peer for S seconds of stream "
                             "time is a lost lock (default 1.0)"))
    files.add_argument("--ingress-port", type=_port, default=None,
                       help="localhost UDP port with bytes to send (default: per node)")
    files.add_argument("--reliable-ingress-port", type=_port, default=None,
                       help=("localhost UDP port with bytes to send, and to send again if they "
                             "are lost; open only with link.retx.mode arq (default: base+5)"))
    files.add_argument("--egress-host", default="127.0.0.1",
                       help="host received datagrams go to (default: 127.0.0.1)")
    files.add_argument("--egress-port", type=_port, default=None,
                       help="where received datagrams go (default: per node)")
    files.add_argument("--udp-peer-port", type=_port, default=None,
                       help="udp transport: the peer's sample port (default: the peer's base+4)")
    files.add_argument("--udp-listen-port", type=_port, default=None,
                       help="udp transport: this node's sample port (default: base+4)")

    rf = parser.add_argument_group("RF safety gate")
    rf.add_argument("--enable-rf", action="store_true",
                    help="required for --transport pluto or uhd; this process keys a transmitter")
    rf.add_argument("--acknowledgement", default=None,
                    help=f"must be exactly {options.RF_ACKNOWLEDGEMENT!r}")
    options.add_aggregation_arguments(parser)
    return parser


@dataclass(frozen=True)
class NodeSetup:
    """Everything resolved from the command line, before any process starts."""

    resolved: options.ResolvedOptions
    node_id: int
    peer_id: int
    mode: str
    tx_frequency: float
    rx_frequency: float
    ports: NodePorts
    ingress_port: int
    reliable_ingress_port: int
    egress: tuple[str, int]
    control_port: int
    udp_listen_port: int
    udp_peer_port: int
    control_entry: McsTableEntry
    seed_range: tuple[int, int]
    gain_profile: tuple[tuple[float, float], ...]
    warnings: tuple[str, ...]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.gain is not None:
        parser.error("--gain is ambiguous for a node; use --tx-gain and --rx-gain")
    if args.overlay is None:
        args.overlay = [DEFAULT_NODE_OVERLAY]
    if args.headless:
        args.auto_start = True
        if args.transport in ("pluto", "uhd") and not args.serial:
            parser.error(f"--headless with --transport {args.transport} needs --serial")
    if args.events is not None and not args.headless:
        parser.error("--events needs --headless")
    if args.snr_db is not None and args.transport != "udp":
        parser.error("--snr-db applies to the udp transport only")
    _resolve_gains(parser, args)
    if args.transport != "uhd":
        for flag, value in (("--tx-lo-offset", args.tx_lo_offset),
                            ("--tx-analog-bw", args.tx_analog_bw),
                            ("--tx-guard-us", args.tx_guard_us),
                            ("--tx-lead-ms", args.tx_lead_ms),
                            ("--tx-auto-lead-ms", args.tx_auto_lead_ms),
                            ("--tx-max-scheduled-ms", args.tx_max_scheduled_ms),
                            ("--tx-usb-tail-pad", args.tx_usb_tail_pad),
                            ("--tx-keyed-runs", args.tx_keyed_runs)):
            if value is not None:
                parser.error(f"{flag} applies to --transport uhd only")
    else:
        if args.channel is not None and args.channel not in (0, 1):
            parser.error("--channel with --transport uhd is the RX front end, 0 or 1")
        if args.antenna is not None and args.antenna not in ("TX/RX", "RX2"):
            parser.error("--antenna with --transport uhd is the RX port, TX/RX or RX2")
    return args


def _resolve_gains(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Fill the transport's default gains and check every gain against its range."""

    tx_default, rx_default = default_gains(args.transport)
    low, high = tx_gain_range(args.transport)
    radio = "a B210's amplifier" if args.transport == "uhd" else "a Pluto's attenuator"
    if args.tx_gain is None:
        args.tx_gain = tx_default
    elif not low <= args.tx_gain <= high:
        parser.error(f"--tx-gain must be {low:g} to {high:g} dB ({radio})")
    if args.rx_gain is None:
        args.rx_gain = rx_default
    else:
        rx_range = rx_gain_range(args.transport)
        if rx_range is not None and not rx_range[0] <= args.rx_gain <= rx_range[1]:
            parser.error(f"--rx-gain must be {rx_range[0]:g} to {rx_range[1]:g} dB for a B210")
    if args.gain_profile is not None:
        try:
            args.gain_profile = parse_gain_profile(args.gain_profile, (low, high))
        except argparse.ArgumentTypeError as error:
            parser.error(f"--gain-profile: {error}")


def resolve_node(args: argparse.Namespace) -> NodeSetup:
    resolved = options.resolve(args)
    options.resolve_decode_workers(args, resolved.config, DEFAULT_DECODE_WORKERS)
    duplex = resolved.config.duplex
    if duplex is None:
        raise SystemExit(
            "the configuration has no duplex section; add "
            f"--overlay {DEFAULT_NODE_OVERLAY}"
        )
    entry = duplex.node(args.node_id)
    tx = float(entry.tx_frequency if args.tx_freq is None else args.tx_freq)
    rx = float(entry.rx_frequency if args.rx_freq is None else args.rx_freq)
    rate = float(resolved.profile.sample_rate)
    if duplex.mode == "fdd" and abs(tx - rx) < rate:
        raise SystemExit("FDD needs the TX and RX frequencies at least one sample rate apart")
    warnings = []
    for name, frequency in (("TX", tx), ("RX", rx)):
        if frequency - rate / 2 < ISM_BAND_HZ[0] or frequency + rate / 2 > ISM_BAND_HZ[1]:
            warnings.append(
                f"{name} {frequency / 1e6:.3f} MHz +- {rate / 2e6:g} MHz leaves the "
                "2400-2483.5 MHz ISM band"
            )
    ports = node_ports(args.node_id)
    peer = peer_id(args.node_id)
    control_index = (
        duplex.control_mcs_index if args.control_mcs_index is None else args.control_mcs_index
    )
    if resolved.profile.v6_tx:
        la = resolved.config.la
        if args.control_mcs_index not in (None, la.robust_mcs):
            warnings.append(
                f"--control-mcs-index {args.control_mcs_index} is not used with "
                f"phy.v6.enabled_tx: control bursts go at la.robust_mcs ({la.robust_mcs}) "
                f"or la.robust_mcs_long ({la.robust_mcs_long})"
            )
        control_index = la.robust_mcs
        if not resolved.config.phy.v6.long_rx:
            warnings.append(
                "phy.v6.long_rx is off: this node does not hear MCS 20-23, which the peer's "
                "control bursts use from its start on; without data the two never hear each "
                "other unless the peer has la.control.mode: normal"
            )
    control_entry = mcs_entry(control_index)
    reason = why_not_sendable(control_entry, v6_tx=resolved.profile.v6_tx)
    if reason is not None:
        raise SystemExit(f"--control-mcs-index: {reason}")
    return NodeSetup(
        resolved=resolved,
        node_id=args.node_id,
        peer_id=peer,
        mode=duplex.mode,
        tx_frequency=tx,
        rx_frequency=rx,
        ports=ports,
        ingress_port=ports.ingress if args.ingress_port is None else args.ingress_port,
        reliable_ingress_port=(
            ports.reliable_ingress if args.reliable_ingress_port is None
            else args.reliable_ingress_port
        ),
        egress=(args.egress_host,
                ports.egress if args.egress_port is None else args.egress_port),
        control_port=ports.control if args.control_port is None else args.control_port,
        udp_listen_port=(
            ports.udp_sample if args.udp_listen_port is None else args.udp_listen_port
        ),
        udp_peer_port=(
            node_ports(peer).udp_sample if args.udp_peer_port is None else args.udp_peer_port
        ),
        control_entry=control_entry,
        seed_range=SEED_RANGES[args.node_id],
        gain_profile=args.gain_profile or (),
        warnings=tuple(warnings),
    )


def warn(setup: NodeSetup) -> None:
    for line in setup.warnings:
        print(f"node_app: warning: {line}", file=sys.stderr)


def check_paths(args: argparse.Namespace) -> None:
    for path in (args.stats_log, args.la_log, args.ready_file, getattr(args, "events", None)):
        if path and not Path(path).parent.exists():
            raise SystemExit(f"directory of {path} does not exist")


__all__ = [
    "DEFAULT_NODE_OVERLAY",
    "GainSchedule",
    "NodePorts",
    "NodeSetup",
    "build_parser",
    "default_gains",
    "node_ports",
    "parse_args",
    "parse_gain_profile",
    "peer_id",
    "resolve_node",
    "rx_gain_range",
    "tx_gain_range",
]
