"""Receiver variants on the GB10 B210 loopback capture: payload EVM, and error rate with added noise.

Source: PRISM results/lotus_pond/2026-12-18_v2_rx/ceiling/gb10_capture_0953 (2026-12-18
09:53, one B210 transmitting and receiving, 5766.5 MHz, 10 MS/s, MCS 17, TX
LO offset 8 MHz as deployed, int16 IQ; recorded by ofdm-message-link-v3-rx-ceil
experiments/rx_ceiling/gb10_capture.py).  TX and RX share one reference, so
there is no CFO/SFO, and the antennas are centimetres apart.

    PYTHONPATH=<v3>/src    python gb10_ab.py refs                 # bursts and their bodies
    PYTHONPATH=<v3>/src    python gb10_ab.py evm --variants old --label v3
    PYTHONPATH=<v3-rx>/src python gb10_ab.py evm --variants base,P,S,W,PS,PSW,PSWT
    PYTHONPATH=<v3>/src    python gb10_ab.py plan
    PYTHONPATH=<v3>/src    python gb10_ab.py run --variants old --label v3
    PYTHONPATH=<v3-rx>/src python gb10_ab.py run --variants base,P,S,W,T,PS,PSW,PSWT

EVM: each burst decoded alone (decode_burst on its own segment) by every
variant; the equalized payload against the known data symbols (re-encoded
from the body the FCS confirmed), after one least-squares complex gain per
burst, as in rx_ceiling/capture_analysis.py.  Reported per burst (median)
and pooled (sum of errors / sum of signal).  Error rate: white noise of
known power added to each burst (as rec_ab.py); the SNR axis is the added
noise only.  Results: RESULTS/gb10/.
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

from ab_common import RESULTS, VARIANTS, burst_config, outcome, shared_turn

# another recording: RX_AB_CAPTURES=<its folder>, --steps <its files>, and its own RX_AB_RESULTS
CAPTURES = Path(os.environ.get("RX_AB_CAPTURES", "/home/steve/Desktop/steve/my_github/PRISM/results/lotus_pond/"
                               "2026-12-18_v2_rx/ceiling/gb10_capture_0953"))
DEFAULT_STEPS = ("step11_C_ofdm_tx80_rx54.npy", "step13_C_ofdm_tx80_rx48.npy",
                 "step10_C_ofdm_tx78_rx54.npy")
OUT = RESULTS / "gb10"
REFS = OUT / "refs.json"
GRID = OUT / "grid.json"
PAD = 400
MARGIN = 8
CHUNK = 10
_CACHE: dict = {}
_CFGS: dict = {}


def load(name: str) -> np.ndarray:
    if name not in _CACHE:
        _CACHE.clear()
        iq = np.load(CAPTURES / name, mmap_mode="r")
        _CACHE[name] = ((iq[:, 0].astype(np.float32) + 1j * iq[:, 1].astype(np.float32))
                        / 32767.0).astype(np.complex64)
    return _CACHE[name]


def segment(ref, snr, index):
    x = load(ref["file"])
    a, b = ref["start"], ref["end"]
    seg = x[max(0, a - PAD): b + MARGIN + PAD].astype(np.complex128)
    if snr is None:
        return seg.astype(np.complex64)
    power = float(np.mean(np.abs(x[a:b]) ** 2))
    rng = np.random.default_rng([20261218, 953, int(round(snr * 100)) + 10_000, index])
    noise = rng.standard_normal(seg.size) + 1j * rng.standard_normal(seg.size)
    return (seg + math.sqrt(power / 10 ** (snr / 10) / 2) * noise).astype(np.complex64)


def refs(args):
    from ofdm_link.phy.streaming import StreamingBurstDecoder
    chosen = []
    for name in args.steps:
        x = load(name)
        dec = StreamingBurstDecoder(burst_config("old"))
        bursts = []
        for i in range(0, x.size, 8192):
            bursts.extend(dec.feed(x[i:i + 8192]))
        good = [b for b in bursts if b.fcs_ok and b.burst_start >= PAD]
        for b in good:
            chosen.append({"file": name, "start": int(b.burst_start), "end": int(b.burst_end),
                           "mcs": int(b.mcs_index), "seed": int(b.scrambler_seed),
                           "body": bytes(b.body).hex()})
        print(name, len(bursts), len(good), flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    REFS.write_text(json.dumps(chosen))


def reference_symbols(ref):
    from ofdm_link.phy import mcs_entry
    from ofdm_link.phy.codec import map_symbols
    from ofdm_link.phy.mcs_table import v5_payload_geometry
    from ofdm_link.phy.psdu_codec import RateMatchedTurboCodec
    from ofdm_link.phy.scrambler import scramble_bits
    body = bytes.fromhex(ref["body"])
    entry = mcs_entry(ref["mcs"])
    geometry = v5_payload_geometry(entry, len(body) + 4)
    coded = RateMatchedTurboCodec().encode(body, geometry)
    return np.asarray(map_symbols(scramble_bits(coded, ref["seed"]), entry.modulation))


def evm(args):
    from ofdm_link.phy import BurstDecodeError, decode_burst
    refs_ = json.loads(REFS.read_text())
    variants = args.variants.split(",")
    labels = [args.label] if args.label else variants
    cfgs = {v: burst_config(v) for v in variants}
    rows = {lab: [] for lab in labels}
    for i, ref in enumerate(refs_):
        rx = segment(ref, None, i)
        known = reference_symbols(ref)
        for v, lab in zip(variants, labels):
            try:
                d = decode_burst(rx, cfgs[v])
            except BurstDecodeError:
                rows[lab].append(None)
                continue
            sym = np.asarray(d.payload_symbols, dtype=np.complex128)
            g = np.vdot(known, sym) / np.vdot(known, known)
            err = float(np.sum(np.abs(sym - g * known) ** 2))
            sig = float(np.sum(np.abs(g * known) ** 2))
            rows[lab].append({"file": ref["file"], "err": err, "sig": sig, "fcs_ok": bool(d.fcs_ok)})
    OUT.mkdir(parents=True, exist_ok=True)
    for lab, r in rows.items():
        (OUT / f"evm_{lab}.json").write_text(json.dumps(r))
        ok = [x for x in r if x]
        per = [10 * np.log10(x["err"] / x["sig"]) for x in ok]
        print(lab, "n", len(ok), "median", round(float(np.median(per)), 2), "pooled",
              round(10 * np.log10(sum(x["err"] for x in ok) / sum(x["sig"] for x in ok)), 2),
              flush=True)


def _work(job):
    snr, first, last, variants = job
    refs_ = json.loads(REFS.read_text())
    out = {v: [] for v in variants}
    for i in range(first, last):
        rx = segment(refs_[i], snr, i)
        for v in variants:
            if v not in _CFGS:
                _CFGS[v] = burst_config(v)
            out[v].append(outcome(rx, _CFGS[v], bytes.fromhex(refs_[i]["body"])))
    return first, {v: "".join(o) for v, o in out.items()}


def run_point(pool, snr, n, variants):
    jobs = [(snr, a, min(n, a + CHUNK), variants) for a in range(0, n, CHUNK)]
    parts = sorted(pool.imap_unordered(_work, jobs))
    return {v: "".join(p[1][v] for p in parts) for v in variants}


def plan(args, pool, turn):
    n = len(json.loads(REFS.read_text()))
    loss = {}

    def coarse(snr):
        if snr not in loss:
            o = run_point(pool, snr, n, ["old"])["old"]
            loss[snr] = 1 - o.count("o") / len(o)
            print("gb10 coarse", snr, round(loss[snr], 3), flush=True)
        return loss[snr]

    snr = 17.0
    while coarse(snr) < 0.9:
        snr -= 1.0
    lo = snr
    snr += 1.0
    while not (coarse(snr) == 0 and coarse(snr + 1.0) == 0):
        snr += 1.0
    start, hi = lo - 2.5, snr + 0.5
    GRID.write_text(json.dumps({"gb10_m17": {"n": n, "snrs": [
        round(start + 0.5 * i, 1) for i in range(int(round((hi - start) / 0.5)) + 1)]}}))


def run(args, pool, turn):
    grid = json.loads(GRID.read_text())["gb10_m17"]
    variants = args.variants.split(",")
    labels = [args.label] if args.label else [v + args.suffix for v in variants]
    paths = {v: RESULTS / "raw" / lab / "gb10_m17.jsonl" for v, lab in zip(variants, labels)}
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    done = {v: {json.loads(l)["snr"] for l in p.open()} if p.exists() else set()
            for v, p in paths.items()}
    for snr in grid["snrs"]:
        todo = [v for v in variants if snr not in done[v]]
        if not todo:
            continue
        t0 = time.time()
        res = run_point(pool, snr, grid["n"], todo)
        for v in todo:
            with paths[v].open("a") as h:
                h.write(json.dumps({"snr": snr, "n": len(res[v]), "out": res[v]}) + "\n")
        print("gb10_m17", snr, {v: round(1 - r.count("o") / len(r), 4) for v, r in res.items()},
              f"{time.time() - t0:.0f}s", flush=True)
        turn.check()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("refs", "evm", "plan", "run"))
    ap.add_argument("--variants", default="old")
    ap.add_argument("--label")
    ap.add_argument("--suffix", default="")
    ap.add_argument("--steps", nargs="*", default=list(DEFAULT_STEPS))
    ap.add_argument("--procs", type=int, default=10)
    args = ap.parse_args()
    for v in args.variants.split(","):
        if v not in VARIANTS:
            raise SystemExit(f"unknown variant {v}")
    import ofdm_link
    print("receiver:", ofdm_link.__file__, flush=True)
    os.nice(19)
    if args.cmd in ("refs", "evm"):
        with shared_turn():
            (refs if args.cmd == "refs" else evm)(args)
        return
    with mp.get_context("fork").Pool(args.procs) as pool, shared_turn() as turn:
        (plan if args.cmd == "plan" else run)(args, pool, turn)


if __name__ == "__main__":
    main()
