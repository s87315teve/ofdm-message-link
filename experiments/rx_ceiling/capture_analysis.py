#!/usr/bin/env python3
"""Error budget of recorded bursts: decode, re-encode, genie fit, per-carrier sums.

Input is a list of recordings (``.npy`` int16 I/Q pairs, full scale 32767 = 1.0,
or ``.npz``/``.cf32`` from gb10_capture.py) plus the overlays the transmitter
used.  For every capture it writes ``<out>/<name>.json``:

* ``carriers``: the active carrier numbers;
* per carrier, summed over the analysed bursts: signal power, and each error
  term times signal power (so ``sum(term) / sum(signal)`` is the pooled ESR);
* ``noise``: per-carrier power of a TX-off recording (same FFT scale), when given;
* ``rx_evm``: the receiver's own equalized payload vs the known symbols, per data carrier
  (receiver processing + hardware), and its SIG-measured SINR (signal / nv_sig);
* ``bursts``: one line per analysed burst.

A capture that is already done is skipped (rerun with ``--force``), so an
interrupted run resumes.  CPU etiquette: run under ``nice -n 19``; the shared
lotus RF lock is held and released whenever a transmit run asks for it.

usage:
  PYTHONPATH=src python experiments/rx_ceiling/capture_analysis.py --out OUT \\
      --overlay OVERLAY.yaml [--overlay ...] --mcs 17 [--noise noise.npy] \\
      [--rx-fs 10e6 --rx-off-hz 3e6] [--max-bursts 40] CAPTURE.npy [CAPTURE.npy ...]
"""

from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import argparse  # noqa: E402
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import genie  # noqa: E402


def load(path: Path, fs: float, rx_fs: float, rx_off: float) -> np.ndarray:
    if path.suffix == ".npy":
        x = common.load_int16_iq(path)
    elif path.suffix == ".cf32":
        x = np.fromfile(path, dtype=np.complex64)
    else:
        raise SystemExit(f"unknown recording type {path}")
    if rx_fs and (abs(rx_fs - fs) > 1 or rx_off):
        from scipy.signal import resample_poly

        n = np.arange(x.size)
        # the signal sits at -rx_off in this baseband (RX tuned rx_off above the TX)
        x = (x * np.exp(2j * np.pi * rx_off * n / rx_fs)).astype(np.complex64)
        x = resample_poly(x, 1, int(round(rx_fs / fs))).astype(np.complex64)
    return x


def rx_side(burst, ref_payload_data: np.ndarray):
    """The receiver's own equalized payload against the known data symbols (per data carrier)."""

    sym = np.asarray(burst.payload_symbols, dtype=np.complex128)
    if sym.size % 48:
        return None
    sym = sym.reshape(-1, 48)
    ref = ref_payload_data[: sym.shape[0]]
    g = np.vdot(ref, sym) / np.vdot(ref, ref)
    err = np.abs(sym - g * ref) ** 2
    return err.sum(axis=0), (np.abs(g * ref) ** 2).sum(axis=0)


def analyse_capture(path: Path, a, cfg, bc, noise_k, hits=()) -> dict:
    fs = float(cfg.phy.sample_rate)
    x = load(path, fs, a.rx_fs, a.rx_off_hz)
    peak_iq = float(np.max(np.abs(np.concatenate([x.real, x.imag])))) if not a.rx_fs else None
    decoded = common.decode_all(x, cfg)
    bursts = [b for b in decoded if b.result.fcs_ok]
    n_all = len(bursts)
    if a.max_bursts and n_all > a.max_bursts:
        pick = np.linspace(0, n_all - 1, a.max_bursts).round().astype(int)
        bursts = [bursts[i] for i in pick]
    acc: dict[str, np.ndarray] = {}
    rx_err = np.zeros(48)
    rx_sig = np.zeros(48)
    lines = []
    data_cols = np.searchsorted(genie.ACTIVE, genie.DATA)
    skipped = 0
    for b in bursts:
        ref = common.reencode(b, bc)
        if any(s < b.burst_start + ref.size and e > b.burst_start for s, e in hits):
            skipped += 1             # a foreign signal hit this burst (gb10_capture.py hit_segments)
            continue
        acq = b.diagnostics.acquisition
        try:
            r = genie.analyse_burst(x, ref, b.burst_start, acq.normalized_cfo, tx_peak=a.tx_peak)
        except ValueError:
            continue
        sig = r.signal_power
        acc.setdefault("signal", np.zeros_like(sig))
        acc["signal"] += sig
        acc.setdefault("total", np.zeros_like(sig))
        acc["total"] += r.esr_total * sig
        acc.setdefault("left", np.zeros_like(sig))
        acc["left"] += r.esr_left * sig
        for name, part in r.esr_parts.items():
            acc.setdefault(name, np.zeros_like(sig))
            acc[name] += part * sig
        # reference data symbols in the encoder's scale (the receiver's equalizer output scale is fitted)
        n_payload = (ref.size - genie.PAYLOAD_OFFSET) // 80
        starts, _ = genie.symbol_windows(n_payload, 0)
        xd = genie.spectra(ref.astype(np.complex128), starts, 0)[:, genie.DATA % 64]
        rs = rx_side(b, xd)
        if rs is not None:
            rx_err += rs[0]
            rx_sig += rs[1]
        H = np.asarray(b.diagnostics.channel_estimate.coefficients)
        sp = float(np.mean(np.abs(H) ** 2))
        nv_sig = b.diagnostics.header_noise_variance
        nv_ltf = b.diagnostics.ltf_noise_variance
        tot = float(np.sum(r.esr_total * sig) / np.sum(sig))
        left = float(np.sum(r.esr_left * sig) / np.sum(sig))
        lines.append({
            "start": int(b.burst_start), "n_sym": r.n_sym, "cfo_sc": r.cfo_refined, "timing": r.timing_offset,
            "genie_sinr_db": -10 * np.log10(tot), "left_db": 10 * np.log10(left),
            "parts_db": {k: round(float(10 * np.log10(max(np.sum(v * sig) / np.sum(sig), 1e-30))), 2) for k, v in r.esr_parts.items()},
            "cpe_db": 10 * np.log10(max(r.esr_cpe, 1e-30)), "pn_ici_db": 10 * np.log10(max(r.esr_pn_ici, 1e-30)),
            "sig_snr_db": 10 * np.log10(sp / nv_sig) if nv_sig else None,
            "ltf_snr_db": 10 * np.log10(sp / nv_ltf) if nv_ltf else None,
            "rx_evm_db": 10 * np.log10(rs[0].sum() / rs[1].sum()) if rs is not None else None,
            "amp_bins": r.amp_bins, "coef": r.coefficients,
            "rx_stages_db": {kk: round(float(10 * np.log10(v)), 2) for kk, v in r.rx_stages.items()},
            "phi_std_rad": float(np.std(np.unwrap(r.phi) - np.polyval(np.polyfit(np.arange(r.phi.size), np.unwrap(r.phi), 2), np.arange(r.phi.size)))),
        })
        acc.setdefault("pn_ici", np.zeros(1))
        acc["pn_ici"] += r.esr_pn_ici * np.sum(sig)
        acc.setdefault("cpe", np.zeros(1))
        acc["cpe"] += r.esr_cpe * np.sum(sig)
    out = {
        "file": str(path), "decoded_fcs_ok": n_all, "decoded_total": len(decoded), "analysed": len(lines), "peak_iq": peak_iq,
        "clip_fraction": float(np.mean(np.maximum(np.abs(x.real), np.abs(x.imag)) > 0.99)),
        "carriers": genie.ACTIVE.tolist(), "data_carriers": genie.DATA.tolist(),
        "sums": {k: v.tolist() for k, v in acc.items()},
        "rx_evm": {"err": rx_err.tolist(), "sig": rx_sig.tolist()},
        "noise": noise_k.tolist() if noise_k is not None else None,
        "bursts": lines,
        "skipped_foreign": skipped,
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("captures", nargs="*")
    ap.add_argument("--steps", default=None,
                    help="a gb10_capture.py folder: every OFDM step there, each with the TX-off recording its steps.jsonl names")
    ap.add_argument("--out", required=True)
    ap.add_argument("--overlay", action="append", default=[])
    ap.add_argument("--mcs", type=int, default=17)
    ap.add_argument("--noise", default=None, help="TX-off recording for the additive noise per carrier")
    ap.add_argument("--rx-fs", type=float, default=0.0)
    ap.add_argument("--rx-off-hz", type=float, default=0.0)
    ap.add_argument("--tx-peak", type=float, default=0.7)
    ap.add_argument("--max-bursts", type=int, default=40)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    cfg, bc = common.resolve(a.overlay, a.mcs)
    fs = float(cfg.phy.sample_rate)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    jobs = [(Path(c), a.noise, []) for c in a.captures]
    uplink = []
    if a.steps:
        d = Path(a.steps)
        for line in (d / "steps.jsonl").read_text().splitlines():
            st = json.loads(line)
            if st.get("tx_signal") == "ofdm" and st.get("usable", True):
                jobs.append((d / st["file"], str(d / st["noise_file"]) if st.get("noise_file") else None,
                             st.get("hit_segments", [])))
            elif st.get("tx_signal") == "ofdm_uplink" and st.get("usable", True):
                uplink.append((st, d))
    noise_cache = {}

    def noise_for(path):
        if path is None:
            return None
        if path not in noise_cache:
            noise_cache[path] = genie.noise_per_carrier(load(Path(path), fs, a.rx_fs, a.rx_off_hz).astype(np.complex128))
        return noise_cache[path]

    for st, d in uplink:
        # own uplink at another frequency: nothing to decode; the noise rise per carrier over the TX-off recording
        on = genie.noise_per_carrier(load(d / st["file"], fs, 0, 0).astype(np.complex128))
        off = genie.noise_per_carrier(load(d / st["noise_file"], fs, 0, 0).astype(np.complex128))
        rise = 10 * np.log10(on / off)
        res = {"file": st["file"], "noise_file": st["noise_file"], "tx_gain": st["tx_gain"], "rx_gain": st["rx_gain"],
               "carriers": genie.ACTIVE.tolist(), "rise_db": rise.tolist(), "rise_db_mean": float(10 * np.log10(np.mean(on) / np.mean(off)))}
        (out / f"{d.name}_{Path(st['file']).stem}_uplink.json").write_text(json.dumps(res))
        print(f"{d.name}_{Path(st['file']).stem}: own uplink TX {st['tx_gain']}: noise rise {res['rise_db_mean']:+.2f} dB "
              f"(max carrier {rise.max():+.2f})", flush=True)
    with common.rf_shared_lock() as lock:
        for path, noise_path, hits in jobs:
            name = f"{path.parent.name}_{path.stem}"
            dest = out / f"{name}.json"
            if dest.exists() and not a.force:
                print("done already:", dest)
                continue
            common.yield_to_rf(lock)
            t0 = time.time()
            res = analyse_capture(path, a, cfg, bc, noise_for(noise_path), hits)
            res["noise_file"] = noise_path
            res["overlays"] = a.overlay
            res["rx_fs"], res["rx_off_hz"] = a.rx_fs, a.rx_off_hz
            dest.write_text(json.dumps(res))
            s = res["sums"]
            if s:
                sig = np.array(s["signal"]).sum()
                msg = " ".join(f"{k}={10 * np.log10(max(np.sum(v) / sig, 1e-30)):.1f}" for k, v in s.items() if k != "signal")
                print(f"{name}: {res['analysed']}/{res['decoded_fcs_ok']} bursts, {time.time() - t0:.0f} s, ESR dB: {msg}", flush=True)
            else:
                print(f"{name}: no decoded burst")
    return 0


if __name__ == "__main__":
    sys.exit(main())
