"""Single-core time to decode one burst, per receiver variant (PC; GB10 later).

    taskset -c 3 env PYTHONPATH=<v3-rx>/src python cpu_ab.py --variants base,P,S,W,T,PSWT
    taskset -c 3 env PYTHONPATH=<v3>/src    python cpu_ab.py --variants old --label v3

Bursts: AWGN trials of ab_common (MCS 8/12/15/17, short and long), at 30 dB
(one Turbo iteration) and at the grid point nearest the v3 receiver's 10 %
error SNR (iterations run long).  The variants are interleaved burst by
burst so a load change on the machine hits all of them alike; the result is
the median over repetitions of the mean time per burst, decode_burst only
(acquisition, SIG, payload, Turbo).  Writes RESULTS/cpu/<label>.json.
"""

from __future__ import annotations

import argparse
import json
import time

import numpy as np

from ab_common import (MCS_LIST, RESULTS, VARIANTS, burst_config, make_trial, outcome, set_turbo,
                       shared_turn)


def threshold_snr(curve: str) -> float:
    analysis = RESULTS / "analysis" / "gains_vs_v3.json"
    entry = json.loads(analysis.read_text())[curve]
    target = entry["snr_0.1"]["v3"]
    return min(entry["snrs"], key=lambda s: abs(s - target))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variants", required=True)
    ap.add_argument("--label")
    ap.add_argument("--bursts", type=int, default=12)
    ap.add_argument("--reps", type=int, default=5)
    a = ap.parse_args()
    variants = a.variants.split(",")
    labels = [a.label] if a.label else variants
    import ofdm_link
    print("receiver:", ofdm_link.__file__, flush=True)
    cfgs = {v: burst_config(v) for v in variants}
    out = {lab: {} for lab in labels}
    with shared_turn() as turn:
        measure(a, variants, labels, cfgs, out, turn)
    dest = RESULTS / "cpu"
    dest.mkdir(parents=True, exist_ok=True)
    for lab in labels:
        (dest / f"{lab}.json").write_text(json.dumps(out[lab], indent=1))


def measure(a, variants, labels, cfgs, out, turn):
    for mcs in MCS_LIST:
        for length in ("short", "long"):
            curve = f"awgn_m{mcs}_{length}"
            for kind, snr in (("high", 30.0), ("threshold", threshold_snr(curve))):
                bursts = [make_trial("awgn", mcs, length, snr, t) for t in range(a.bursts)]
                times = {v: [] for v in variants}
                ok = {v: 0 for v in variants}
                for _ in range(a.reps):
                    total = {v: 0.0 for v in variants}
                    for rx, body in bursts:
                        for v in variants:
                            set_turbo(v)
                            t0 = time.perf_counter()
                            o = outcome(rx, cfgs[v], body)
                            total[v] += time.perf_counter() - t0
                            ok[v] += o == "o"
                    for v in variants:
                        times[v].append(total[v] / len(bursts))
                for v, lab in zip(variants, labels):
                    out[lab][f"{curve}_{kind}"] = {
                        "snr": snr, "ms_per_burst": 1e3 * float(np.median(times[v])),
                        "ok_fraction": ok[v] / (a.reps * len(bursts)),
                        "bursts": len(bursts), "reps": a.reps,
                    }
                print(curve, kind, snr,
                      {lab: round(out[lab][f"{curve}_{kind}"]["ms_per_burst"], 2)
                       for lab in labels}, flush=True)
                turn.check()


if __name__ == "__main__":
    main()
