#!/usr/bin/env python3
"""Check genie.analyse_burst on simulated bursts with known impairments.

Each case puts one or more impairments of known size on re-encoded wire-v5
bursts (MCS 17, 64QAM, random body) and compares what the analysis reports
with the truth computed directly from the impairment.  Prints a table and
writes ``--out`` (JSON).  Pass criterion per term: reported within 1 dB of
the truth when the truth is at least 6 dB above the residual floor, and
below the floor (within 1 dB of it, or less) when the term is absent.

usage: PYTHONPATH=src python experiments/rx_ceiling/validate_sim.py --out sim_check.json
"""

from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import argparse  # noqa: E402
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import genie  # noqa: E402

PAD = 300


def db(v):
    return float(10 * np.log10(max(float(v), 1e-30)))


def make_ref(bc, rng, nbytes=4000):
    from ofdm_link.phy.burst_v5 import encode_burst_v5
    from ofdm_link.phy.mcs_table import mcs_entry

    body = rng.integers(0, 256, nbytes, dtype=np.uint8).tobytes()
    return np.asarray(encode_burst_v5(body, mcs_entry(17), bc, scrambler_seed=int(rng.integers(1, 128))).samples,
                      dtype=np.complex128)


def in_band_ratio(err_t, sig_t, starts):
    """Power ratio of two waveforms on the active carriers of the payload windows."""

    e = genie.spectra(err_t, starts, PAD)[:, genie.ACTIVE_BINS]
    s = genie.spectra(sig_t, starts, PAD)[:, genie.ACTIVE_BINS]
    return float(np.sum(np.abs(e) ** 2) / np.sum(np.abs(s) ** 2))


def simulate(ref, rng, c):
    """Impaired received buffer and the truth of each term (power ratio to the signal)."""

    x = ref * (0.7 / np.max(np.abs(ref)))
    n_payload = (ref.size - genie.PAYLOAD_OFFSET) // 80
    starts, _ = genie.symbol_windows(n_payload, 2)
    truth = {}
    xpad = np.concatenate([np.zeros(PAD), x, np.zeros(PAD)])
    # TX image, then TX nonlinearity (both before the channel)
    beta = c.get("beta", 0.0)
    xi = xpad + beta * np.conj(xpad)
    truth["tx_image"] = abs(beta) ** 2
    a3 = c.get("a3", 0.0)
    xn = xi * (1 + a3 * np.abs(xi) ** 2)
    if a3:
        G = np.vdot(xi[PAD:-PAD], xn[PAD:-PAD]) / np.vdot(xi[PAD:-PAD], xi[PAD:-PAD])
        truth["tx_nonlinear"] = in_band_ratio(xn - G * xi, G * xi, starts)
    else:
        truth["tx_nonlinear"] = 0.0
    h = np.asarray(c.get("taps", [1.0]), dtype=complex)
    y = np.convolve(xn, h)[: xn.size]
    clean = np.convolve(xpad, h)[: xpad.size]
    # CFO and phase noise (Wiener)
    nidx = np.arange(y.size) - PAD
    cfo = c.get("cfo", 0.0)                       # subcarrier spacings
    pn_std = c.get("pn_step", 0.0)                # rad per sample
    theta = np.cumsum(rng.normal(0, pn_std, y.size)) if pn_std else np.zeros(y.size)
    y = y * np.exp(1j * (2 * np.pi * cfo / 64 * nidx + theta))
    # truth for phase noise: per payload window, ICI = 1 - |mean e^{j theta}|^2, CPE vs a quadratic
    win = PAD + starts[:, None] + np.arange(64)[None, :]
    ph = np.exp(1j * theta[win])
    m = ph.mean(axis=1)
    truth["pn_ici"] = float(np.mean(1 - np.abs(m) ** 2))
    cpe = np.unwrap(np.angle(m))
    sidx = np.arange(cpe.size)
    truth["pn_cpe"] = float(np.mean((cpe - np.polyval(np.polyfit(sidx, cpe, 2), sidx)) ** 2))
    # RX image and DC (after the LO), then noise
    nu = c.get("nu", 0.0)
    y = y + nu * np.conj(y)
    hk = np.fft.fft(h, 64)
    hk_a, hk_m = hk[genie.ACTIVE_BINS], hk[genie.MIRROR_BINS]
    truth["rx_image"] = float(abs(nu) ** 2 * np.sum(np.abs(hk_m) ** 2) / np.sum(np.abs(hk_a) ** 2))
    # with no LO offset (and no phase noise) the two images add coherently on one regressor
    truth["iq_image"] = float(np.sum(np.abs(beta * hk_a + nu * np.conj(hk_m)) ** 2) / np.sum(np.abs(hk_a) ** 2))
    dc = c.get("dc", 0.0)
    y = y + dc
    sig_rms2 = np.mean(np.abs(clean[PAD:-PAD]) ** 2)
    rot_dc = dc * np.exp(-1j * 2 * np.pi * cfo / 64 * nidx)
    truth["rx_dc"] = in_band_ratio(rot_dc, clean, starts) if dc else 0.0
    snr_db = c.get("snr_db", 60.0)
    sigma2 = sig_rms2 * 10 ** (-snr_db / 10)
    y = y + np.sqrt(sigma2 / 2) * (rng.normal(size=y.size) + 1j * rng.normal(size=y.size))
    # noise ESR on the active carriers: per-bin noise sigma2 vs per-bin signal
    S = genie.spectra(clean, starts, PAD)[:, genie.ACTIVE_BINS]
    truth["noise"] = float(sigma2 / np.mean(np.abs(S) ** 2))
    cfo_guess = cfo + c.get("cfo_error", 0.0)
    return y.astype(np.complex64), PAD, cfo_guess, truth


CASES = {
    "awgn30": dict(snr_db=30),
    "rx_iq_cfo": dict(snr_db=45, nu=0.02 * np.exp(0.5j), cfo=0.03, cfo_error=0.002),
    "tx_iq_cfo": dict(snr_db=45, beta=0.03 * np.exp(-1.0j), cfo=0.03),
    "both_iq_cfo": dict(snr_db=45, beta=0.025 * np.exp(-1.0j), nu=0.02 * np.exp(0.5j), cfo=0.03, taps=[1, 0.3j, 0.1]),
    "both_iq_nocfo": dict(snr_db=45, beta=0.025 * np.exp(-1.0j), nu=0.02 * np.exp(0.5j), cfo=0.0),
    "tx_nl": dict(snr_db=45, a3=-0.35 + 0.1j, taps=[1, 0.2]),
    "phase_noise": dict(snr_db=45, pn_step=0.01, cfo=0.02),
    "rx_dc_cfo": dict(snr_db=45, dc=0.01, cfo=0.03),
    "pn_strong": dict(snr_db=45, pn_step=0.02, cfo=0.02),
    "pn_awgn": dict(snr_db=30, pn_step=0.012, cfo=0.02),
    "all": dict(snr_db=35, beta=0.02 * np.exp(-1.0j), nu=0.015 * np.exp(0.5j), a3=-0.25 + 0.05j, pn_step=0.006,
                dc=0.005, cfo=0.03, cfo_error=0.003, taps=[1, 0.3j, 0.1]),
}

TERMS = ("rx_image", "tx_image", "iq_image", "rx_dc", "tx_nonlinear")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--bursts", type=int, default=4)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    _, bc = common.resolve([], 17)
    rng = np.random.default_rng(a.seed)
    results = {}
    with common.rf_shared_lock() as lock:
        for name, c in CASES.items():
            common.yield_to_rf(lock)
            rep, tru = [], []
            for _ in range(a.bursts):
                ref = make_ref(bc, rng)
                y, start, cfo_guess, truth = simulate(ref, rng, c)
                r = genie.analyse_burst(y, ref.astype(np.complex64), start, cfo_guess)
                w = r.signal_power / r.signal_power.sum()
                got = {t: float(np.sum(r.esr_parts[t] * w)) if t in r.esr_parts else 0.0 for t in TERMS}
                got["total"] = float(np.sum(r.esr_total * w))
                got["left"] = float(np.sum(r.esr_left * w))
                got["cpe"] = r.esr_cpe
                got["pn_ici"] = r.esr_pn_ici
                rep.append(got)
                tru.append(truth)
            got = {k: float(np.mean([g[k] for g in rep])) for k in rep[0]}
            truth = {k: float(np.mean([t[k] for t in tru])) for k in tru[0]}
            expect_left = truth["noise"] + truth["pn_ici"]
            separable = got["iq_image"] == 0.0
            if separable:
                truth["iq_image"] = 0.0
            else:
                truth["rx_image"] = truth["tx_image"] = 0.0
            expect_total = expect_left + sum(truth[t] for t in TERMS)
            verdict = {}
            floor = got["left"]
            for t in TERMS:
                if truth[t] > 4 * floor:
                    verdict[t] = abs(db(got[t]) - db(truth[t])) <= 1.0
                else:
                    verdict[t] = got[t] <= max(1.26 * floor, 1.26 * truth[t]) if truth[t] else got[t] <= 1.26 * floor
            verdict["left"] = abs(db(got["left"]) - db(expect_left)) <= 1.0
            verdict["total"] = abs(db(got["total"]) - db(expect_total)) <= 1.0
            if truth["pn_ici"] > 0.5 * truth["noise"]:
                verdict["pn_ici"] = abs(db(got["pn_ici"]) - db(truth["pn_ici"])) <= 1.0
            else:
                verdict["pn_ici"] = got["pn_ici"] <= 0.25 * got["left"]
            if truth["pn_cpe"] > 4 * floor:
                verdict["cpe"] = abs(db(got["cpe"]) - db(truth["pn_cpe"])) <= 1.5
            results[name] = {"case": {k: (str(v) if isinstance(v, (complex, list)) else v) for k, v in c.items()},
                             "reported_db": {k: round(db(v), 2) for k, v in got.items()},
                             "truth_db": {**{k: round(db(v), 2) for k, v in truth.items()},
                                          "left(noise+pn_ici)": round(db(expect_left), 2), "total": round(db(expect_total), 2)},
                             "pass": verdict, "bursts": a.bursts}
            print(f"== {name}: pass={all(verdict.values())}")
            for k in ("total", "left", "cpe", "pn_ici", *TERMS):
                tk = {"left": "left(noise+pn_ici)", "cpe": "pn_cpe"}.get(k, k)
                print(f"   {k:13s} reported {results[name]['reported_db'][k]:7.2f} dB  truth {results[name]['truth_db'][tk]:7.2f} dB  {verdict.get(k, '')}")
    Path(a.out).write_text(json.dumps(results, indent=1))
    ok = all(all(r["pass"].values()) for r in results.values())
    print("ALL PASS" if ok else "SOME FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
