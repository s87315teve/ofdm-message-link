"""Recorded B210 bursts, pushed to the threshold with added noise, decoded by receiver variants.

Source: ofdm-message-link runs/usrp_b210_v2_accept_20261111/51_iq_capture (2026-11-11,
B210 -> B210, 2.46 GHz, 5 MS/s, TX gain 89.75, aggregated 900 B datagrams,
MCS 16 in m16_new, MCS 17 in m17_new; int16 IQ, 1.5 s per capture; recorded
by that run's scripts/t5_capture.py).  The captures sit at about 34 dB
preamble SNR and decode cleanly, so known white noise is added to each burst
(variance = burst mean power / 10^(SNR/10)); the SNR axis is that added
noise only.  Results are marked "recorded + added noise".

    PYTHONPATH=<v3>/src python rec_ab.py refs          # bursts both receivers will see
    PYTHONPATH=<v3>/src python rec_ab.py plan
    PYTHONPATH=<v3>/src python rec_ab.py run --variants old --label v3
    PYTHONPATH=<v3-rx>/src python rec_ab.py run --variants base,P,...

``refs`` keeps the bursts the unmodified receiver decodes with a good FCS in
the captures that lost nothing (analysis.jsonl fcs_fail == 0), up to
--per-mcs per MCS spread evenly over those captures.
"""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import os
import time
from pathlib import Path

import numpy as np

from ab_common import RESULTS, VARIANTS, burst_config, outcome, set_turbo, shared_turn

CAPTURES = Path("/home/steve/Desktop/steve/my_github/ofdm-message-link/runs/"
                "usrp_b210_v2_accept_20261111/51_iq_capture")
SETS = {16: "m16_new", 17: "m17_new"}
REFS = RESULTS / "rec_refs.json"
GRID = RESULTS / "rec_grid.json"
PAD = 400
MARGIN = 8
CHUNK = 10
_CACHE: dict = {}
_CFGS: dict = {}


def load(path: str) -> np.ndarray:
    if path not in _CACHE:
        _CACHE.clear()
        iq = np.load(CAPTURES / path, mmap_mode="r")
        _CACHE[path] = ((iq[:, 0].astype(np.float32) + 1j * iq[:, 1].astype(np.float32))
                        / 32767.0).astype(np.complex64)
    return _CACHE[path]


def segment(ref, snr: float, mcs: int, index: int) -> np.ndarray:
    x = load(ref["file"])
    a, b = ref["start"], ref["end"]
    seg = x[max(0, a - PAD): b + MARGIN + PAD].astype(np.complex128)
    if snr is None:
        return seg.astype(np.complex64)
    power = float(np.mean(np.abs(x[a:b]) ** 2))
    rng = np.random.default_rng([20261111, mcs, int(round(snr * 100)) + 10_000, index])
    noise = rng.standard_normal(seg.size) + 1j * rng.standard_normal(seg.size)
    return (seg + math.sqrt(power / 10 ** (snr / 10) / 2) * noise).astype(np.complex64)


def refs(args):
    from ofdm_link.phy.streaming import StreamingBurstDecoder
    out = {}
    for mcs, folder in SETS.items():
        clean = []
        for line in open(CAPTURES / f"{folder}.analyze.log"):
            tag, cap, *_ = line.split()
            fail = int(line.split("fail ")[1].split()[0])
            if fail == 0:
                clean.append(f"{folder}/{tag}.cap{cap}.npy")
        per = math.ceil(args.per_mcs / len(clean))
        chosen = []
        for path in clean:
            x = load(path)
            dec = StreamingBurstDecoder(burst_config("old"))
            bursts = []
            for i in range(0, x.size, 8192):
                bursts.extend(dec.feed(x[i:i + 8192]))
            good = [b for b in bursts if b.fcs_ok and b.burst_start >= PAD]
            step = max(1, len(good) // per)
            for b in good[::step][:per]:
                chosen.append({"file": path, "start": int(b.burst_start), "end": int(b.burst_end),
                               "psdu": len(b.body) + 4})
            print(mcs, path, len(bursts), len(good), flush=True)
        out[str(mcs)] = chosen[: args.per_mcs]
    REFS.write_text(json.dumps(out, indent=1))


def _work(job):
    mcs, snr, first, last, variants = job
    ref = json.loads(REFS.read_text())[str(mcs)]
    out = {v: [] for v in variants}
    for i in range(first, last):
        rx = segment(ref[i], snr, mcs, i)
        for v in variants:
            if v not in _CFGS:
                _CFGS[v] = burst_config(v)
            set_turbo(v)
            out[v].append(outcome(rx, _CFGS[v], None))
    return first, {v: "".join(o) for v, o in out.items()}


def run_point(pool, mcs, snr, n, variants):
    jobs = [(mcs, snr, a, min(n, a + CHUNK), variants) for a in range(0, n, CHUNK)]
    parts = sorted(pool.imap_unordered(_work, jobs))
    return {v: "".join(p[1][v] for p in parts) for v in variants}


def plan(args, pool, turn):
    ref = json.loads(REFS.read_text())
    grid = {}
    for mcs in SETS:
        n = len(ref[str(mcs)])
        loss = {}

        def coarse(snr):
            if snr not in loss:
                o = run_point(pool, mcs, snr, min(n, args.coarse), ["old"])["old"]
                loss[snr] = 1 - o.count("o") / len(o)
                print("rec", mcs, "coarse", snr, round(loss[snr], 3), flush=True)
            return loss[snr]

        snr = 16.0
        while coarse(snr) < 0.9:
            snr -= 1.0
        lo = snr
        snr += 1.0
        while not (coarse(snr) == 0 and coarse(snr + 1.0) == 0):
            snr += 1.0
        start = lo - args.extend
        hi = snr + 0.5
        grid[f"rec_m{mcs}"] = {"mcs": mcs, "n": n,
                               "snrs": [round(start + 0.5 * i, 1)
                                        for i in range(int(round((hi - start) / 0.5)) + 1)]}
        turn.check()
    GRID.write_text(json.dumps(grid, indent=1))


def run(args, pool, turn):
    grid = json.loads(GRID.read_text())
    variants = args.variants.split(",")
    labels = [args.label] if args.label else [v + args.suffix for v in variants]
    for name, g in grid.items():
        paths = {v: RESULTS / "raw" / lab / f"{name}.jsonl" for v, lab in zip(variants, labels)}
        for p in paths.values():
            p.parent.mkdir(parents=True, exist_ok=True)
        done = {v: {json.loads(l)["snr"] for l in p.open()} if p.exists() else set()
                for v, p in paths.items()}
        for snr in g["snrs"]:
            todo = [v for v in variants if snr not in done[v]]
            if not todo:
                continue
            t0 = time.time()
            res = run_point(pool, g["mcs"], snr, g["n"], todo)
            for v in todo:
                with paths[v].open("a") as h:
                    h.write(json.dumps({"snr": snr, "n": len(res[v]), "out": res[v]}) + "\n")
            print(name, snr, {v: round(1 - r.count("o") / len(r), 4) for v, r in res.items()},
                  f"{time.time() - t0:.0f}s", flush=True)
            turn.check()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("refs", "plan", "run"))
    ap.add_argument("--variants", default="old")
    ap.add_argument("--label")
    ap.add_argument("--suffix", default="", help="appended to each variant's label (e.g. _ref)")
    ap.add_argument("--procs", type=int, default=10)
    ap.add_argument("--per-mcs", type=int, default=300)
    ap.add_argument("--coarse", type=int, default=60)
    ap.add_argument("--extend", type=float, default=2.5)
    args = ap.parse_args()
    for v in args.variants.split(","):
        if v not in VARIANTS:
            raise SystemExit(f"unknown variant {v}")
    import ofdm_link
    print("receiver:", ofdm_link.__file__, flush=True)
    os.nice(19)
    if args.cmd == "refs":
        with shared_turn():
            refs(args)
        return
    # Pool first, lock second: forked workers must not inherit the lock's file.
    with mp.get_context("fork").Pool(args.procs) as pool, shared_turn() as turn:
        (plan if args.cmd == "plan" else run)(args, pool, turn)


if __name__ == "__main__":
    main()
