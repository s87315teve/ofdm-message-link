"""Shared pieces of the offline receiver A/B (wire v5): scenarios, bursts, variants, outcomes.

Not a script.  Whichever ``ofdm_link`` is on PYTHONPATH is the receiver under
test; the transmitter and the channel only use code that is identical in the
old (v3) and new (v3-rx) trees, so the same seed gives the same received IQ
in both and every comparison is paired burst by burst.

Scenarios model a B210 pair at 5.8 GHz and 10 MS/s (one sample = 100 ns):

* ``awgn``: white noise only.
* ``b210``: one 40 MHz VCTCXO per radio drives both the sample clock and the
  LO, so SFO and CFO are the same fraction: 1.5 ppm -> SFO 1.5 ppm and CFO
  -8.7 kHz (2026-11-11 B210 capture at 2.46 GHz: CFO +2.34 kHz = 0.95 ppm,
  SFO estimate -0.92 ppm).  Phase noise: AD9361 integrated LO phase noise
  0.59 deg rms at 5.5 GHz (datasheet, 100 Hz-100 MHz), TX and RX lumped
  (x sqrt 2) = 0.83 deg = 0.0145 rad, first-order spectrum with a 100 kHz
  corner (synthesizer loop).  Multipath: Rician, K = 6 dB, exponential
  delay profile with 150 ns rms spread (campus microcell, 50-300 ns),
  taps 0-900 ns, a new draw per burst, energy normalized to 1 so the SNR is
  the burst's own.
* ``pn_stress``: flat channel, the same CFO/SFO, phase noise 3 deg rms with
  a 10 kHz corner: mostly common to a symbol but different from one symbol
  to the next -- the case per-symbol common-phase tracking must follow.

SNR = mean burst sample power / complex noise variance (as in
experiments/tx_v5/sim_common.py), noise added after the channel.
"""

from __future__ import annotations

import fcntl
import math
import os
import time
from contextlib import contextmanager
from pathlib import Path

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import numpy as np  # noqa: E402

from ofdm_link.phy import (  # noqa: E402
    BurstConfig, BurstDecodeError, DecodedPsduBurst, decode_burst, encode_burst_v5, mcs_entry,
)
from ofdm_link.phy.burst_v5 import v5_burst_sample_count  # noqa: E402
from ofdm_link.phy.sync_v5 import V5RxConfig  # noqa: E402

def _simulation_module():
    """This tree's channel simulator, loaded by path: the old tree's has no phase noise,
    and both receivers must see the same samples."""

    import importlib.util
    import sys
    path = Path(__file__).resolve().parents[2] / "src" / "ofdm_link" / "radio" / "simulation.py"
    spec = importlib.util.spec_from_file_location("rx_ab_simulation", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_SIM = _simulation_module()
SimulationChannelConfig = _SIM.SimulationChannelConfig
apply_simulation_channel = _SIM.apply_simulation_channel

RESULTS = Path(os.environ.get(
    "RX_AB_RESULTS",
    "/home/steve/Desktop/steve/my_github/PRISM/results/lotus_pond/2026-12-18_v2_rx/offline_ab"))
FS = 10e6
FC = 5.8e9
FFT = 64
SHORT_BODY = 943          # 900 B datagram + 43 B aggregation overhead (one subframe)
SUBFRAME = 944            # one aggregated 900 B subframe, 4-byte aligned
MAX_PSDU = 16384
MAX_SAMPLES = 80_000      # 8 ms at 10 MS/s (default.yaml max_burst_airtime_ms)
PAD = 400
MCS_LIST = (8, 12, 15, 17)

SCENARIOS = {
    "awgn": dict(ppm=0.0, pn_rms=0.0, pn_corner_hz=0.0, multipath=False),
    "b210": dict(ppm=1.5, pn_rms=math.radians(0.59) * math.sqrt(2), pn_corner_hz=100e3,
                 multipath=True),
    "pn_stress": dict(ppm=1.5, pn_rms=math.radians(3.0), pn_corner_hz=10e3, multipath=False),
    # Channels that change within the burst (review 2026-12-18): the b210
    # scenario with every tap fading at the Doppler of 20 or 40 km/h at
    # 5.8 GHz (107 / 215 Hz, Clarke spectrum, K = 6 dB on the first tap's
    # line of sight), and a flat channel whose gain rises and falls +-2 dB
    # once in 8 ms (the longest burst).
    "tv20": dict(ppm=1.5, pn_rms=math.radians(0.59) * math.sqrt(2), pn_corner_hz=100e3,
                 multipath=True, doppler_hz=20 / 3.6 / 3e8 * 5.8e9),
    "tv40": dict(ppm=1.5, pn_rms=math.radians(0.59) * math.sqrt(2), pn_corner_hz=100e3,
                 multipath=True, doppler_hz=40 / 3.6 / 3e8 * 5.8e9),
    "ripple": dict(ppm=1.5, pn_rms=math.radians(0.59) * math.sqrt(2), pn_corner_hz=100e3,
                   multipath=False, ripple_db=2.0, ripple_hz=125.0),
}
K_FACTOR_DB = 6.0
DELAY_RMS_S = 150e-9
MP_TAPS = 10

# Receiver variants.  "old" is the unmodified receiver (only valid against
# the v3 tree, or against v3-rx to check its switches really restore it).
# The others name the v3-rx switches; each lists every switch so a later
# default cannot leak in.
_OFF = dict(pilot_tracking="symbol", sig_channel_training=False, delay_window="fixed")
VARIANTS = {
    "old": dict(v5={}, turbo_scale=None),
    "base": dict(v5=_OFF, turbo_scale=1.0),
    "P": dict(v5={**_OFF, "pilot_tracking": "burst"}, turbo_scale=1.0),
    "S": dict(v5={**_OFF, "sig_channel_training": True}, turbo_scale=1.0),
    "W": dict(v5={**_OFF, "delay_window": "auto"}, turbo_scale=1.0),
    "T": dict(v5=_OFF, turbo_scale=0.75),
    "PS": dict(v5={**_OFF, "pilot_tracking": "burst", "sig_channel_training": True},
               turbo_scale=1.0),
    "PSW": dict(v5=dict(pilot_tracking="burst", sig_channel_training=True, delay_window="auto"),
                turbo_scale=1.0),
    "PSWT": dict(v5=dict(pilot_tracking="burst", sig_channel_training=True,
                         delay_window="auto"), turbo_scale=0.75),
}


def burst_config(variant: str) -> BurstConfig:
    spec = VARIANTS[variant]
    return BurstConfig(v5=V5RxConfig(legacy_acquisition=False, **spec["v5"]))


def set_turbo(variant: str) -> None:
    scale = VARIANTS[variant]["turbo_scale"]
    if scale is None:
        return
    from ofdm_link.phy import turbo
    turbo.set_extrinsic_scale(scale)


def long_body(mcs: int) -> int:
    k = 1
    entry = mcs_entry(mcs)
    while ((k + 1) * SUBFRAME + 4 <= MAX_PSDU
           and v5_burst_sample_count(entry, (k + 1) * SUBFRAME) <= MAX_SAMPLES):
        k += 1
    return k * SUBFRAME


def body_bytes(mcs: int, length: str) -> int:
    return SHORT_BODY if length == "short" else long_body(mcs)


def _taps(rng) -> tuple[complex, ...]:
    delays = np.arange(MP_TAPS) / FS
    power = np.exp(-delays / DELAY_RMS_S)
    k = 10 ** (K_FACTOR_DB / 10)
    power = power / power.sum()
    diffuse = np.sqrt(power / 2) * (rng.standard_normal(MP_TAPS) + 1j * rng.standard_normal(MP_TAPS))
    diffuse /= math.sqrt(1 + k)
    diffuse[0] += math.sqrt(k / (1 + k)) * np.exp(2j * np.pi * rng.random())
    diffuse /= np.linalg.norm(diffuse)
    return tuple(complex(t) for t in diffuse)


def _fading_taps() -> tuple[tuple[complex, ...], float]:
    """rms amplitude per tap and the first tap's K (dB) for the same power profile as ``_taps``."""

    delays = np.arange(MP_TAPS) / FS
    profile = np.exp(-delays / DELAY_RMS_S)
    profile = profile / profile.sum()
    k = 10 ** (K_FACTOR_DB / 10)
    power = profile / (1 + k)
    power[0] += k / (1 + k)
    return tuple(complex(math.sqrt(p)) for p in power), 10 * math.log10(k / profile[0])


def trial_rng(scenario: str, mcs: int, length: str, snr: float, trial: int):
    key = [20261218, list(SCENARIOS).index(scenario), mcs, 0 if length == "short" else 1,
           int(round(snr * 100)) + 10_000, trial]
    return np.random.default_rng(key)


def make_trial(scenario: str, mcs: int, length: str, snr: float, trial: int):
    """(received complex64 samples, transmitted body) for one paired trial."""

    rng = trial_rng(scenario, mcs, length, snr, trial)
    sc = SCENARIOS[scenario]
    body = rng.integers(0, 256, body_bytes(mcs, length), dtype=np.uint8).tobytes()
    seed = int(rng.integers(1, 128))
    tx = np.asarray(encode_burst_v5(body, mcs_entry(mcs), scrambler_seed=seed).samples,
                    dtype=np.complex128)
    power = float(np.mean(np.abs(tx) ** 2))
    x = np.concatenate((np.zeros(PAD), tx, np.zeros(PAD)))
    doppler = sc.get("doppler_hz", 0.0)
    fading = {}
    if doppler:
        taps, k_db = _fading_taps()
        fading = dict(fading_doppler_cycles_per_sample=doppler / FS, fading_rician_k_db=k_db)
    else:
        taps = _taps(rng) if sc["multipath"] else (1.0 + 0.0j,)
    if sc.get("ripple_db"):
        fading = dict(amplitude_ripple_db=sc["ripple_db"],
                      amplitude_ripple_cycles_per_sample=sc["ripple_hz"] / FS)
    channel_seed = int(rng.integers(0, 2**31))
    if sc["multipath"] or sc["ppm"] or sc["pn_rms"]:
        cfg = SimulationChannelConfig(
            **fading,
            taps=taps,
            sample_rate_offset_ppm=sc["ppm"],
            cfo_subcarriers=-sc["ppm"] * 1e-6 * FC / (FS / FFT),
            phase_noise_rms_radians=sc["pn_rms"],
            phase_noise_corner_cycles_per_sample=sc["pn_corner_hz"] / FS if sc["pn_rms"] else 0.0,
            seed=channel_seed,
        )
        x, _ = apply_simulation_channel(x, cfg)
        if fading:
            # The SNR stays the burst's own: its mean power over the burst is the
            # transmitted power; the gain still moves within it.
            x *= math.sqrt(power / float(np.mean(np.abs(x[PAD:PAD + tx.size]) ** 2)))
    variance = power / 10 ** (snr / 10)
    noise = rng.standard_normal(x.size) + 1j * rng.standard_normal(x.size)
    return (x + math.sqrt(variance / 2) * noise).astype(np.complex64), body


def stage(error) -> str:
    t = str(error)
    if "preamble" in t or "acquisition" in t:
        return "a"
    if "header" in t or t.startswith("signaled"):
        return "h"
    return "p"


def outcome(rx, cfg, body: bytes | None) -> str:
    """'o' decoded (FCS ok and, when known, the body matches), else failing stage a/h/p."""

    try:
        d = decode_burst(rx, cfg)
    except BurstDecodeError as e:
        return stage(e)
    except Exception:  # noqa: BLE001 - anything else is a lost burst
        return "p"
    if not isinstance(d, DecodedPsduBurst):
        return "p"
    if not d.fcs_ok:
        return "p"
    return "o" if body is None or bytes(d.body) == body else "p"


# --- taking turns with the radio (RULES.md) ---------------------------------

LOCK = Path(f"/run/user/{os.getuid()}/lotus_rf.lock")
WANTED = Path(f"/run/user/{os.getuid()}/lotus_rf_wanted")


class SharedTurn:
    """Hold the shared radio lock; ``check()`` between batches lets a waiting RF run go first."""

    def __init__(self) -> None:
        self.handle = None

    def __enter__(self):
        self._take()
        return self

    def _take(self) -> None:
        while WANTED.exists():
            time.sleep(1.0)
        self.handle = open(LOCK, "a")
        fcntl.flock(self.handle, fcntl.LOCK_SH)

    def check(self) -> None:
        if WANTED.exists():
            print("[rx_ab] RF run wants the radio: pausing", flush=True)
            self.handle.close()
            self._take()
            print("[rx_ab] resumed", flush=True)

    def __exit__(self, *exc):
        if self.handle is not None:
            self.handle.close()


@contextmanager
def shared_turn():
    with SharedTurn() as turn:
        yield turn
