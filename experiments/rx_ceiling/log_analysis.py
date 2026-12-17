#!/usr/bin/env python3
"""Per-burst noise fields of node_app --events logs: how much of the SIG-measured noise scales with the signal.

Every decoded v5 burst carries ``signal_power`` S (mean |H|^2), the LTF-pair
noise ``nv_dec`` (L1 - L2 with the decoder's windows) and the decision-directed
SIG noise ``nv_sig``.  Model, per receiver and run group:

    nv_sig = alpha * nv_dec + beta * S

``beta`` is the part of the SIG error that grows with the signal (hardware
floor + anything identical in L1 and L2); ``1/beta`` is the SINR the SIG would
reach with no additive noise.  Fitted on bin medians of y = nv_sig/S against
x = nv_dec/S (log-spaced bins), with a bootstrap over bursts for the interval.
The same for the LTF noise alone (nv_dec = n0 + gamma S per run, since n0 is
fixed by the RX gain) shows whether the LTF SNR itself saturates.

Own-transmitter leakage (FDD): for a receiver whose node also transmits, the
fraction of its bursts that overlap its own transmissions is scanned over the
unknown lag between the ``sent`` stamp and the air (TX lead); a leakage shows
up as a SIG-noise excess at the lag of the TX lead.

SNRs here are per active carrier (S / noise).  The PHY audit quotes
S / noise * 52/64 (per sample, the link_snr convention): 0.9 dB lower.

usage: python log_analysis.py --group desk_2026-12-14 'GLOB' [--group NAME 'GLOB' ...] --out out.json
"""

from __future__ import annotations

import argparse
import glob
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np

FS = 10e6


def read_events(path: str):
    bursts, sent, lead_ms = [], [], None
    with open(path) as fh:
        for line in fh:
            if '"k":"burst"' in line:
                d = json.loads(line)
                if d.get("hdr") == "ok" and all(isinstance(d.get(k), (int, float)) and d[k] > 0 for k in ("signal_power", "nv_sig", "nv_dec", "noise_var")):
                    bursts.append((d["mono"], d["signal_power"], d["nv_dec"], d["nv_sig"], d["noise_var"], d.get("fcs") is True, d.get("mcs") or -1, d.get("peak") or 0.0))
            elif '"k":"sent"' in line:
                d = json.loads(line)
                sent.append((d["mono"], d["sample_count"] / FS))
            elif '"k":"start"' in line:
                d = json.loads(line)
                argv = d.get("argv", [])
                if "--tx-lead-ms" in argv:
                    lead_ms = float(argv[argv.index("--tx-lead-ms") + 1])
    return np.array(bursts, dtype=float).reshape(-1, 8), np.array(sent, dtype=float).reshape(-1, 2), lead_ms


def fit_floor(S, Nl, Ns, rng, boot=200):
    x, y = Nl / S, Ns / S

    def one(xx, yy):
        edges = np.quantile(xx, np.linspace(0, 1, 13))
        xm, ym, w = [], [], []
        for a, b in zip(edges[:-1], edges[1:]):
            m = (xx >= a) & (xx <= b)
            if m.sum() >= 10:
                xm.append(np.median(xx[m])); ym.append(np.median(yy[m])); w.append(m.sum())
        xm, ym, w = map(np.asarray, (xm, ym, w))
        A = np.stack([xm, np.ones_like(xm)], axis=1) * np.sqrt(w)[:, None] / ym[:, None]
        sol = np.linalg.lstsq(A, np.sqrt(w), rcond=None)[0]  # relative-error weighting
        return sol  # alpha, beta

    alpha, beta = one(x, y)
    bs = []
    for _ in range(boot):
        i = rng.integers(0, x.size, x.size)
        bs.append(one(x[i], y[i]))
    bs = np.array(bs)
    return float(alpha), float(beta), np.percentile(bs, [5, 95], axis=0).tolist()


def db(v):
    return float(10 * math.log10(v)) if v > 0 else float("-inf")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", nargs=2, action="append", metavar=("NAME", "GLOB"), required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    rng = np.random.default_rng(0)
    result = {}
    for name, pattern in a.group:
        per_rx = defaultdict(list)
        sent_by_rx = defaultdict(list)
        files = sorted(set(glob.glob(pattern, recursive=True)))
        for f in files:
            who = "vehicle_B210" if "/vehicle/" in f else "rsu_2901"
            b, sent, lead = read_events(f)
            if b.size:
                per_rx[who].append((f, b, sent, lead))
        g = {}
        for who, items in per_rx.items():
            B = np.concatenate([it[1] for it in items])
            S, Nl, Ns, Nv = B[:, 1], B[:, 2], B[:, 3], B[:, 4]
            alpha, beta, ci = fit_floor(S, Nl, Ns, rng)
            ltf = 10 * np.log10(S / Nl)
            sig = 10 * np.log10(S / Ns)
            bins = {}
            for lo in range(0, 45, 3):
                m = (ltf >= lo) & (ltf < lo + 3)
                if m.sum() >= 30:
                    bins[f"{lo}-{lo + 3}"] = {"n": int(m.sum()), "sig_snr_p10_p50_p90": [round(float(v), 2) for v in np.percentile(sig[m], [10, 50, 90])],
                                             "ltf_snr_p50": round(float(np.median(ltf[m])), 2)}
            # LTF noise vs signal, per file (n0 is fixed by the RX gain within one run)
            gam = []
            for f, b, _, _ in items:
                if b.shape[0] < 50:
                    continue
                A = np.stack([np.ones(b.shape[0]), b[:, 1]], axis=1) / b[:, 2][:, None]
                n0, gamma = np.linalg.lstsq(A, np.ones(b.shape[0]), rcond=None)[0]
                gam.append({"file": f, "n": int(b.shape[0]), "n0": float(n0), "gamma": float(gamma),
                            "ltf_floor_db": db(1 / gamma) if gamma > 0 else None,
                            "S_range_db": [round(db(np.percentile(b[:, 1], 5)), 1), round(db(np.percentile(b[:, 1], 95)), 1)]})
            # own-TX overlap scan: residual of the floor model, inside vs outside own TX
            ov = None
            allsent = [(it[1], it[2], it[3]) for it in items if it[2].size]
            if allsent:
                ov = []
                offs = np.cumsum([0] + [it[0].shape[0] for it in allsent])
                for lag in range(-40, 61, 2):
                    ins = []
                    for (b, sent, lead) in allsent:
                        s, e = sent[:, 0] + lag / 1e3, sent[:, 0] + sent[:, 1] + lag / 1e3
                        order = np.argsort(s)
                        s, e = s[order], e[order]
                        i = np.searchsorted(s, b[:, 0], side="right") - 1
                        ins.append((i >= 0) & (b[:, 0] <= e[np.clip(i, 0, None)]))
                    inside = np.concatenate(ins)
                    r = np.concatenate([np.log10(b[:, 3] / (alpha * b[:, 2] + beta * b[:, 1])) for b, _, _ in allsent])
                    if inside.sum() >= 30 and (~inside).sum() >= 30:
                        ov.append({"lag_ms": lag, "inside_fraction": float(inside.mean()),
                                   "excess_db_inside_minus_outside": float(10 * (np.median(r[inside]) - np.median(r[~inside])))})
                ov = {"leads_ms": sorted({it[2] for it in allsent if it[2] is not None}), "scan": ov,
                      "tx_duty": float(sum(it[1][:, 1].sum() for it in allsent) / max(sum(np.ptp(it[0][:, 0]) for it in allsent), 1e-9))}
            g[who] = {"files": len(items), "bursts": int(B.shape[0]), "alpha": alpha, "beta": beta,
                      "floor_sinr_db_per_carrier": db(1 / beta) if beta > 0 else None,
                      "floor_ci90_db": [db(1 / c) if c > 0 else None for c in (ci[1][1], ci[0][1])],
                      "alpha_ci90": [ci[0][0], ci[1][0]],
                      "bins_by_ltf_snr": bins, "ltf_noise_vs_signal": gam, "own_tx": ov}
        result[name] = g
        for who, r in g.items():
            print(f"== {name} {who}: {r['bursts']} bursts in {r['files']} files; nv_sig = {r['alpha']:.2f} nv_ltf + S/10^({db(1 / r['beta']) if r['beta'] > 0 else float('nan'):.1f}/10)"
                  f"  floor 90% CI {r['floor_ci90_db']}")
            for k, v in r["bins_by_ltf_snr"].items():
                print(f"   LTF {k:>6}: n {v['n']:6d} SIG p50 {v['sig_snr_p10_p50_p90'][1]:5.1f} (p10 {v['sig_snr_p10_p50_p90'][0]:5.1f}, p90 {v['sig_snr_p10_p50_p90'][2]:5.1f})")
            fl = [x["ltf_floor_db"] for x in r["ltf_noise_vs_signal"] if x["ltf_floor_db"]]
            print(f"   LTF-noise floor per run (dB, median of {len(fl)} runs with gamma>0 of {len(r['ltf_noise_vs_signal'])}): {np.median(fl) if fl else None}")
            if r["own_tx"]:
                sc = r["own_tx"]["scan"]
                if sc:
                    worst = max(sc, key=lambda z: z["excess_db_inside_minus_outside"])
                    print(f"   own TX duty {r['own_tx']['tx_duty']:.2f}, leads {r['own_tx']['leads_ms']}; largest inside-outside excess {worst['excess_db_inside_minus_outside']:.2f} dB at lag {worst['lag_ms']} ms "
                          f"(inside {worst['inside_fraction']:.2f}); at lag 20: {[z['excess_db_inside_minus_outside'] for z in sc if z['lag_ms'] == 20]}")
    Path(a.out).write_text(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
