#!/usr/bin/env python3
"""One host's USRP of a two-host IQ recording.  Started by ``two_host_iq.py`` on each host; **transmits** with RF enabled.

JSON lines on stdin, one JSON reply each on stdout (``{"ok": true, ...}`` or ``{"ok": false, "error": ...}``):

    {"cmd": "config", "name": "F", "tx_freq": 5816.5e6, "rx_freq": 5766.5e6}      retunes, TX off
    {"cmd": "tx", "signal": null | "ofdm" | "tone" | "thr<MCS>", "gain": 66}      gain first when it goes down
    {"cmd": "record", "label": ..., "kind": ..., "rx_gain": 60, "seconds": 0.3, "scene": {...}}
    {"cmd": "quit"}

``kind``: ``noise`` (nobody sends), ``ofdm``, ``tone`` or ``thr``.  A recording is ``stepNN_<label>.npy`` (int16 I/Q,
full scale 32767) and a line of ``steps.jsonl``, the format of ``rx_ceiling/gb10_capture.py``, so ``capture_analysis.py
--steps``, ``tone_analysis.py --gb10`` and ``rx_ab/gb10_ab.py`` read it.  ``scene`` says what each host sends during the
recording: kept in the line, and what the simulated radio of ``--dry-run`` receives.

Stops (each enough by itself): ``quit``; stdin closed (the controller or SSH gone); no command for ``IDLE_S`` while
sending; a TX thread error; SIGINT/SIGTERM/SIGHUP; ``timeout -s KILL`` around this process (the controller's command
line), whose death also kills this (PDEATHSIG).  All but the last two set TX gain 0, end the stream, release the USRP.
TX gain above 80 and TX frequencies other than the link's two are refused.
"""

from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import argparse  # noqa: E402
import ctypes  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import queue  # noqa: E402
import signal  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rx_ceiling"))
import gb10_capture as gc  # noqa: E402

RATE = 10e6
TX_FREQS = (5766.5e6, 5816.5e6)         # uplink, downlink: LO +8 MHz, image and filter stay inside 5725-5850 MHz
TX_BW = 29e6
FREQ_TOL_HZ = 100.0                     # of the frequency read back, before anything is sent
IDLE_S = 10.0
SHORT_BODY = 943                        # one 900 B datagram, as rx_ab's short burst
LINK_MCS = (8, 10, 12, 13, 14, 15, 16, 17)


def trains() -> dict:
    """What can be sent, the same on both hosts: name -> (samples, bursts)."""

    found = {"ofdm": gc.ofdm_train(RATE), "tone": (gc.tone(RATE), [])}
    for mcs in LINK_MCS:
        found[f"thr{mcs}"] = gc.ofdm_train(RATE, n_bursts=20, body_bytes=SHORT_BODY, mcs=mcs, seed=100 + mcs)
    return found


class Radio(gc.UhdRadio):
    def underflows(self) -> int:
        """Bursts the transmitter broke since the last call (late or missing samples)."""

        md, n = self.uhd.types.TXAsyncMetadata(), 0
        ok = {self.uhd.types.TXMetadataEventCode.burst_ack}
        while self.txs.recv_async_msg(md, 0.0):
            n += md.event_code not in ok
        return n


class FakePair(gc.FakeRadio):
    """Dry run: what this host's receiver hears of both transmitters of ``scene``, at the levels of 2026-12-14 (30 cm,
    SNR 10 dB at TX 60 / RX 60; its own TX 5 dB stronger).  Each transmitter and receiver has its own phase noise (rms
    rad, 300 kHz corner) and each host its clock error."""

    IMPAIR = {"pc": {"tx_pn": 0.02, "rx_pn": 0.02, "ppm": 1.0}, "gb10": {"tx_pn": 0.02, "rx_pn": 0.02, "ppm": -0.5}}

    def __init__(self, side: str, sent: dict, impair: dict, seed: int) -> None:
        super().__init__(RATE, seed=seed, overflow_p=0.0)
        self.side, self.sent, self.scene = side, sent, {}
        self.impair = {s: {**self.IMPAIR[s], **impair.get(s, {})} for s in self.IMPAIR}

    def underflows(self) -> int:
        return 0

    def _phase(self, rms: float, n: int):
        from scipy.signal import lfilter

        a = math.exp(-2 * math.pi * 300e3 / self.rate)
        return lfilter([1.0], [1.0, -a], self.rng.normal(0, rms * math.sqrt(1 - a * a), n))

    def capture(self, n: int):
        here = self.impair[self.side]
        z = np.zeros(n, np.complex128)
        for who, tx in self.scene.items():
            if tx["signal"] is None or tx["freq"] != self.cfg["rx_freq"]:
                continue
            buf = self.sent[tx["signal"]][0]
            start = int(self.rng.integers(buf.size))
            x = buf[(start + np.arange(n)) % buf.size].astype(np.complex128)
            x *= 1 - 0.02 * 10 ** ((tx["gain"] - 80) / 10) * np.abs(x) ** 2
            level = -38.6 + (5.0 if who == self.side else 0.0) + (tx["gain"] - 60) + (self.rxg - 60)
            x *= 10 ** (level / 20) / math.sqrt(np.mean(np.abs(self.sent["ofdm"][0][5200:15000]) ** 2))
            cfo = (self.impair[who]["ppm"] - here["ppm"]) * 1e-6 * tx["freq"]
            phase = self._phase(self.impair[who]["tx_pn"], n) + self._phase(here["rx_pn"], n)
            z += x * np.exp(1j * (phase + 2 * np.pi * cfo / self.rate * np.arange(n)))
        noise = 10 ** ((self.noise_db + self.rxg) / 20) / math.sqrt(2)
        z += noise * (self.rng.normal(size=n) + 1j * self.rng.normal(size=n))
        z = np.clip(z.real, -1, 1) + 1j * np.clip(z.imag, -1, 1)
        return np.round(z * 2047) / 2047, {}


class Host:
    def __init__(self, radio, out: Path, side: str, sent: dict) -> None:
        self.radio, self.out, self.side, self.sent = radio, out, side, sent
        self.cfg: dict = {}
        self.signal, self.gain, self.rx_gain, self.index = None, 0.0, 60.0, 0
        self.noise: dict = {}           # (config, RX gain) -> (file, dBFS)
        self.on_since, self.on_air_s = None, 0.0

    def tx(self, signal=None, gain=0.0) -> dict:
        if gain > gc.HARD_MAX_TX_GAIN:
            raise gc.Abort(f"TX gain {gain} above {gc.HARD_MAX_TX_GAIN}")
        r = self.radio
        if signal != self.signal:
            r.zero_tx_gain()
            r.stop_tx()
            if self.on_since is not None:
                self.on_air_s, self.on_since = self.on_air_s + time.monotonic() - self.on_since, None
            self.signal = None
            if signal is not None:
                r.start_tx(self.sent[signal][0])
                self.signal, self.on_since = signal, time.monotonic()
        self.gain = gain if signal is not None else 0.0
        r.set_gains(self.gain, self.rx_gain)
        return {}

    def config(self, name, tx_freq, rx_freq) -> dict:
        if tx_freq not in TX_FREQS or rx_freq not in TX_FREQS:
            raise gc.Abort(f"not one of {TX_FREQS}: TX {tx_freq}, RX {rx_freq}")
        self.tx()
        lock = self.radio.tune(tx_freq, gc.LO_OFFSET, rx_freq, 0.0, TX_BW, RATE)
        if not (lock["tx_lo_locked"] and lock["rx_lo_locked"]):
            raise gc.Abort(f"LO not locked: {lock}")
        device = self.radio.info()
        if abs(device["tx_freq"] - tx_freq) > FREQ_TOL_HZ or abs(device["rx_freq"] - rx_freq) > FREQ_TOL_HZ:
            raise gc.Abort(f"read back TX {device['tx_freq']}, RX {device['rx_freq']} Hz; asked for {tx_freq}, {rx_freq}")
        self.cfg = {"name": name, "tx_freq": tx_freq, "tx_lo_offset": gc.LO_OFFSET, "rx_freq": rx_freq, "rx_lo_offset": 0.0,
                    **lock, "device": device}
        return {}

    def record(self, label, kind, rx_gain, seconds, scene, settle_s=0.2) -> dict:
        r = self.radio
        self.rx_gain = rx_gain
        r.set_gains(self.gain, rx_gain)
        r.scene = scene
        time.sleep(settle_s)
        n = int(seconds * RATE)
        r.underflows()
        x, errors = r.capture(n)
        broken = r.underflows()
        problem = [k for k in errors if k != "none"] + ([f"short {x.size}/{n}"] if x.size < n else [])
        if r.tx_error:
            raise gc.Abort(f"TX thread: {r.tx_error}")
        self.index += 1
        name = f"step{self.index:02d}_{label}.npy"
        iq = np.empty((x.size, 2), np.int16)
        iq[:, 0] = np.clip(np.round(x.real * 32767), -32768, 32767)
        iq[:, 1] = np.clip(np.round(x.imag * 32767), -32768, 32767)
        np.save(self.out / name, iq)
        hit = gc.foreign(x, kind != "noise")
        peak = float(max(np.max(np.abs(x.real)), np.max(np.abs(x.imag)))) if x.size else 0.0
        clip = float(np.mean(np.maximum(np.abs(x.real), np.abs(x.imag)) >= 0.99)) if x.size else 0.0
        key = (self.cfg["name"], rx_gain)
        heard = [s["signal"] for s in scene.values() if s["signal"] and s["freq"] == self.cfg["rx_freq"]]
        rec = {"step": self.index, "file": name, "label": label, "kind": kind, "side": self.side, "wall": round(time.time(), 2),
               "tx_signal": None if kind == "noise" else kind, "heard": heard, "scene": scene, "config": self.cfg,
               "tx_gain": next((s["gain"] for s in scene.values() if s["signal"] and s["freq"] == self.cfg["rx_freq"]), None),
               "rx_gain": rx_gain, "samples": int(x.size), "rx_errors": errors, "problem": problem, "tx_broken": broken,
               "peak_envelope": peak, "clip_fraction": clip, "hit_segments": gc.segments(hit),
               "hit_fraction": float(hit.mean()) if hit.size else 0.0}
        if kind == "noise":
            level = gc.quiet_power(x)
            self.noise[key] = (name, level)
        else:
            blocks = (np.abs(x[: x.size // 640 * 640]) ** 2).reshape(-1, 640).mean(1)
            level = float(np.percentile(blocks, 75))        # inside a burst: every train is on more than half the time
            if key in self.noise:
                rec["noise_file"], noise = self.noise[key]
                rec["snr_est_db"] = round(gc.db10(max(level - noise, 1e-12) / noise), 2)
        rec["avg_dbfs"] = round(gc.db10(level), 2)
        rec["usable"] = not problem and clip == 0.0
        with open(self.out / "steps.jsonl", "a") as handle:
            handle.write(json.dumps(rec) + "\n")
        return {k: rec.get(k) for k in ("file", "avg_dbfs", "snr_est_db", "peak_envelope", "clip_fraction", "hit_fraction",
                                        "problem", "tx_broken", "usable")}

    def close(self) -> dict:
        r, self.radio = self.radio, None
        if r is None:
            return {}
        try:
            r.zero_tx_gain()
            r.stop_tx()
        finally:
            if self.on_since is not None:
                self.on_air_s, self.on_since = self.on_air_s + time.monotonic() - self.on_since, None
            r.close()
        return {"released": True, "on_air_s": round(self.on_air_s, 1)}


def serve(host: Host, lines: queue.Queue) -> int:
    def reply(**fields) -> None:
        try:
            print(json.dumps(fields), flush=True)
        except OSError:
            pass                                    # nobody reads any more: stdin's end stops this

    code, why = 0, "quit"
    try:
        reply(ok=True, ready=True, host=os.uname().nodename, device=host.radio.info())
        while True:
            try:
                line = lines.get(timeout=IDLE_S)
            except queue.Empty:
                if host.signal is not None:
                    raise gc.Abort(f"no command for {IDLE_S:g} s while sending") from None
                continue
            if line is None:
                raise gc.Abort("stdin closed")
            order = json.loads(line)
            cmd = order.pop("cmd")
            if cmd == "quit":
                break
            reply(ok=True, **{"config": host.config, "tx": host.tx, "record": host.record}[cmd](**order))
    except BaseException as error:  # noqa: BLE001 - whatever it was, the TX goes off
        code, why = (2, str(error)) if isinstance(error, gc.Abort) else (1, repr(error))
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, signal.SIG_IGN)
    closed = host.close()
    (host.out / f"end_{host.side}.json").write_text(json.dumps({"code": code, "why": why, **closed}) + "\n")
    reply(ok=code == 0, error=None if code == 0 else why, end=True, **closed)
    return code


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--side", choices=("pc", "gb10"), required=True)
    ap.add_argument("--serial", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dry-run", action="store_true", help="the simulated pair; opens no USRP and takes no lock")
    ap.add_argument("--fake", default="{}", help='dry run: {"pc": {"tx_pn": 0.03, ...}, "gb10": {...}}')
    ap.add_argument("--enable-rf", action="store_true")
    ap.add_argument("--acknowledgement", default="")
    a = ap.parse_args()
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)          # PR_SET_PDEATHSIG: with the timeout above this
    if os.getppid() == 1:
        return 1
    if a.dry_run == a.enable_rf:
        raise SystemExit("one of --dry-run and --enable-rf")
    out = Path(a.out).expanduser()
    out.mkdir(parents=True, exist_ok=False)
    sent = trains()
    (out / "tx_bursts.json").write_text(json.dumps({name: bursts for name, (_, bursts) in sent.items()}))
    (out / "tx_sizes.json").write_text(json.dumps({name: int(x.size) for name, (x, _) in sent.items()}))
    lock = None
    if a.dry_run:
        radio = FakePair(a.side, sent, json.loads(a.fake), seed=5 if a.side == "pc" else 6)
    else:
        from ofdm_link.radio import acknowledge_rf_transmission

        token = acknowledge_rf_transmission(a.acknowledgement)
        if busy := gc.node_running():
            raise SystemExit(f"a node_app is running: {busy}")
        lock = gc.take_hw_lock(gc.HW_LOCK)
    lines: queue.Queue = queue.Queue()

    def read() -> None:
        for line in sys.stdin:
            lines.put(line)
        lines.put(None)

    def on_signal(signum, _frame):
        raise gc.Abort(f"signal {signal.Signals(signum).name}")

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, on_signal)
    if not a.dry_run:
        radio = Radio(a.serial, RATE, token)
    threading.Thread(target=read, daemon=True).start()
    code = serve(Host(radio, out, a.side, sent), lines)
    if lock is not None:
        lock.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
