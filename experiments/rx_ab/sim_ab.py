"""Simulated error rate vs SNR for receiver variants, paired trial by trial.

    # 1. the SNR grid, from the unmodified receiver (v3 tree)
    PYTHONPATH=<v3>/src python sim_ab.py plan
    # 2. curves: the v3 receiver, then v3-rx variants (ab_common.VARIANTS)
    PYTHONPATH=<v3>/src    python sim_ab.py run --variants old --label v3
    PYTHONPATH=<v3-rx>/src python sim_ab.py run --variants base,P,S,W,T,PS,PSW,PSWT

Curves: scenario (awgn, b210, pn_stress; tv20, tv40, ripple change within the
burst) x MCS (8, 12, 15, 17) x burst
(short: one 900 B datagram; long: as many 944 B subframes as fit 16384 B and
8 ms).  Every trial's received IQ depends only on (scenario, MCS, length,
SNR, trial index), so all variants -- and both trees -- decode the same
samples.  Results: RESULTS/raw/<label>/<curve>.jsonl, one line per SNR point
holding one outcome character per trial (o ok, a acquisition, h SIG, p payload).
Interrupt any time; a rerun skips finished points.  Runs under the shared
radio lock and pauses while an RF run waits (RULES.md).
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import time

from ab_common import (
    MCS_LIST, RESULTS, SCENARIOS, VARIANTS, burst_config, make_trial, outcome, set_turbo,
    shared_turn,
)

LENGTHS = ("short", "long")
GUESS_1PCT = {8: -0.5, 12: 6.0, 15: 11.0, 17: 15.5}
GRID = RESULTS / "grid.json"
CHUNK = 20
_CFGS: dict = {}


def curves(only=None):
    for scenario in SCENARIOS:
        for mcs in MCS_LIST:
            for length in LENGTHS:
                name = f"{scenario}_m{mcs}_{length}"
                if not only or any(o in name for o in only):
                    yield name, scenario, mcs, length


def _work(job):
    scenario, mcs, length, snr, first, last, variants = job
    out = {v: [] for v in variants}
    for trial in range(first, last):
        rx, body = make_trial(scenario, mcs, length, snr, trial)
        for v in variants:
            if v not in _CFGS:
                _CFGS[v] = burst_config(v)
            set_turbo(v)
            out[v].append(outcome(rx, _CFGS[v], body))
    return first, {v: "".join(o) for v, o in out.items()}


def run_point(pool, scenario, mcs, length, snr, n, variants):
    jobs = [(scenario, mcs, length, snr, a, min(n, a + CHUNK), variants) for a in range(0, n, CHUNK)]
    parts = sorted(pool.imap_unordered(_work, jobs))
    return {v: "".join(p[1][v] for p in parts) for v in variants}


def plan(args, pool, turn):
    grid = json.loads(GRID.read_text()) if GRID.exists() else {}
    for name, scenario, mcs, length in curves(args.only):
        if name in grid:
            continue
        loss = {}

        def coarse(snr):
            if snr not in loss:
                o = run_point(pool, scenario, mcs, length, snr, args.coarse, ["old"])["old"]
                loss[snr] = 1 - o.count("o") / len(o)
                print(name, "coarse", snr, round(loss[snr], 3), flush=True)
            return loss[snr]

        snr = GUESS_1PCT[mcs] + (3.0 if SCENARIOS[scenario]["multipath"] else 0.0)
        while coarse(snr) < 0.9:
            snr -= 1.0
        lo = snr
        snr += 1.0
        while not (coarse(snr) == 0 and coarse(snr + 1.0) == 0) and snr < args.max_snr:
            snr += 1.0
        hi = snr + 0.5
        start = lo - args.extend
        snrs = [round(start + 0.5 * i, 1) for i in range(int(round((hi - start) / 0.5)) + 1)]
        # A curve with an error floor (channels that change within the burst)
        # runs to --max-snr: past 10 dB above its first decoded point, 1 dB steps.
        snrs = [x for x in snrs if x <= lo + 10.0 or (x - lo) % 1.0 == 0.0]
        grid[name] = {"snrs": snrs, "n": args.trials_short if length == "short" else args.trials_long}
        GRID.write_text(json.dumps(grid, indent=1))
        turn.check()


def run(args, pool, turn):
    grid = json.loads(GRID.read_text())
    variants = args.variants.split(",")
    labels = [args.label] if args.label else [v + args.suffix for v in variants]
    if args.label and len(variants) != 1:
        raise SystemExit("--label needs exactly one variant")
    for name, scenario, mcs, length in curves(args.only):
        if name not in grid:
            continue
        paths = {v: RESULTS / "raw" / lab / f"{name}.jsonl" for v, lab in zip(variants, labels)}
        for p in paths.values():
            p.parent.mkdir(parents=True, exist_ok=True)
        done = {v: {json.loads(l)["snr"] for l in p.open()} if p.exists() else set()
                for v, p in paths.items()}
        for snr in grid[name]["snrs"]:
            todo = [v for v in variants if snr not in done[v]]
            if not todo:
                continue
            t0 = time.time()
            res = run_point(pool, scenario, mcs, length, snr, grid[name]["n"], todo)
            for v in todo:
                with paths[v].open("a") as h:
                    h.write(json.dumps({"snr": snr, "n": len(res[v]), "out": res[v]}) + "\n")
            print(name, snr, {v: round(1 - r.count("o") / len(r), 4) for v, r in res.items()},
                  f"{time.time() - t0:.0f}s", flush=True)
            turn.check()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("plan", "run"))
    ap.add_argument("--variants", default="old")
    ap.add_argument("--label")
    ap.add_argument("--suffix", default="", help="appended to each variant's label (e.g. _ref)")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--procs", type=int, default=10)
    ap.add_argument("--coarse", type=int, default=40)
    ap.add_argument("--extend", type=float, default=2.5)
    ap.add_argument("--max-snr", type=float, default=36.0)
    ap.add_argument("--trials-short", type=int, default=400)
    ap.add_argument("--trials-long", type=int, default=300)
    args = ap.parse_args()
    for v in args.variants.split(","):
        if v not in VARIANTS:
            raise SystemExit(f"unknown variant {v}")
    import ofdm_link
    print("receiver:", ofdm_link.__file__, flush=True)
    RESULTS.mkdir(parents=True, exist_ok=True)
    os.nice(19)
    # The pool is forked before the lock is opened: a worker holding a copy
    # of the lock's file would keep it locked while the main process pauses.
    with mp.get_context("fork").Pool(args.procs) as pool, shared_turn() as turn:
        (plan if args.cmd == "plan" else run)(args, pool, turn)


if __name__ == "__main__":
    main()
