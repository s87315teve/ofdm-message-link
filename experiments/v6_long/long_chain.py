#!/usr/bin/env python3
"""Loss of whole MCS 20-23 bursts against SNR, and which stage loses them: detector, header or payload.

    long_chain.py list                               names of all cases, one per line
    long_chain.py run CASE --out DIR [--seconds 55]  one case, one process -> DIR/CASE.json
    long_chain.py report DIR                         table, and gate L-A 1, 2 and 4

    long_chain.py list | xargs -P 8 -I{} python long_chain.py run {} --out DIR

A case is CONDITION-MCS-BYTES: one block of BYTES in a burst, through the program's own long detector,
header and payload receiver.  MCS 24 goes through StreamingBurstDecoder and is there to compare with.
SNR is the preamble SNR, averaged over the fading.  Every condition has 23 kHz of frequency offset (4 ppm at
5.8 GHz, the sample clocks with it); the channels are those of experiments/v6_link/burst_loss.py.

A run goes round the SNRs until its time is up, and leaves out those that lose everything or nearly
nothing.  The seeds are fixed: burst n of a case is the same everywhere, only how many fit in the time is not.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
_HERE = Path(__file__).resolve()
sys.path[:0] = [str(_HERE.parents[2] / "src"), str(_HERE.parents[1] / "v6_link")]

import numpy as np  # noqa: E402
from burst_loss import GAP, through_channel  # noqa: E402

from ofdm_link.phy.burst import BurstConfig, BurstDecodeError  # noqa: E402
from ofdm_link.phy.burst_v6 import decode_long_burst, encode_burst_v6  # noqa: E402
from ofdm_link.phy.mcs_table import mcs_entry  # noqa: E402
from ofdm_link.phy.streaming import StreamingBurstDecoder  # noqa: E402
from ofdm_link.phy.sync_long import LongSync  # noqa: E402

SEED = 20261226
CARRIER_TO_PREAMBLE_DB = 10 * math.log10(64 / 52)
CFO = dict(cfo=23e3)
CONDITIONS = {
    "flat": dict(CFO, flat=True),
    "kmh20": dict(CFO, speed=20.0),
    "phase": dict(CFO, flat=True, phase_noise=True),
    # I and Q cut at 6 dB over their rms, noise included.
    "clip6": dict(CFO, flat=True, clip=6.0),
    "dc30": dict(CFO, flat=True, dc=-30.0),
    # 14 dB more noise for 1 ms somewhere in the burst: this node's own control burst.
    "noise14": dict(CFO, flat=True, step=14.0),
    "all": dict(CFO, speed=20.0, phase_noise=True, clip=6.0, dc=-30.0, step=14.0),
}
# Where 1 % loss is expected in white noise (dB), and the steps around it.
NEED = {20: -6.5, 21: -5.5, 22: -4.5, 23: -3.0, 24: 1.0}
STEPS = [0.5 * n - 1.5 for n in range(9)]
FADING_STEPS = [1.5 * n - 3.0 for n in range(9)]
HIGH_SNR_DB = 15.0
CASES = [f"{c}-{mcs}-{size}" for c in ("flat", "kmh20") for mcs in NEED for size in (943, 150)]
CASES += [f"{c}-{mcs}-943" for c in CONDITIONS if c not in ("flat", "kmh20") for mcs in (20, 23, 24)]
STAGES = ("detect", "header", "payload")


def receive_long(values: np.ndarray, blocks: tuple[bytes, ...]) -> str:
    """"ok", or the stage that lost the burst; "wrong" if other bytes were delivered."""

    sync = LongSync()
    outcome = "detect"
    for candidate in sync.feed(values) + sync.flush():
        if outcome == "detect" and abs(candidate.start - GAP) <= 16:
            outcome = "header"
        try:
            burst = decode_long_burst(values, candidate, BurstConfig())
        except BurstDecodeError:
            continue
        if burst.blocks == blocks:
            return "ok"
        if any(block is not None for block in burst.blocks):
            return "wrong"
        outcome = "payload"
    return outcome


def receive_short(values: np.ndarray, blocks: tuple[bytes, ...]) -> str:
    decoder = StreamingBurstDecoder()
    for burst in decoder.feed(values):
        got = getattr(burst, "blocks", ())
        if got == blocks:
            return "ok"
        if any(block is not None for block in got):
            return "wrong"
    counters = decoder.snapshot()
    if not counters.detected_burst_candidates:
        return "detect"
    return "payload" if counters.header_decode_success else "header"


def run(case: str, out: Path, seconds: float) -> None:
    name, mcs, size = case.split("-")
    condition, entry, size = CONDITIONS[name], mcs_entry(int(mcs)), int(size)
    receive = receive_short if entry.opening == "short" else receive_long
    steps = FADING_STEPS if "speed" in condition else STEPS
    points = [dict(snr_db=NEED[entry.index] + step, bursts=0, detect=0, header=0, payload=0, wrong=0)
              for step in steps] + [dict(snr_db=HIGH_SNR_DB, bursts=0, detect=0, header=0, payload=0, wrong=0)]
    started, number = time.monotonic(), 0
    while time.monotonic() - started < seconds:
        rng = np.random.default_rng([SEED, 1, number])
        blocks = (rng.bytes(size),)
        sent = encode_burst_v6(blocks, entry, scrambler_seed=1 + number % 127, burst_id=number % 1024).samples
        busy = False
        for index, point in enumerate(points):
            lost = sum(point[stage] for stage in (*STAGES, "wrong"))
            if (point["bursts"] >= 100 and lost == point["bursts"]) or (point["bursts"] >= 600 and lost <= 3):
                continue
            busy = True
            values = through_channel(sent, condition, point["snr_db"] + CARRIER_TO_PREAMBLE_DB,
                                     [SEED, 2, index, number]).astype(np.complex64)
            outcome = receive(values, blocks)
            point["bursts"] += 1
            if outcome != "ok":
                point[outcome] += 1
        number += 1
        if not busy:
            break
    result = {"case": case, "condition": condition, "mcs": entry.index, "bytes": size, "seed": SEED,
              "burst_ms": round(sent.size / 1e4, 3), "points": points,
              "seconds": round(time.monotonic() - started, 1)}
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{case}.json").write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps({"case": case, "seconds": result["seconds"], "loss": [
        [p["snr_db"], p["bursts"], round(loss(p), 4)] for p in points if p["bursts"]]}))


def loss(point: dict) -> float:
    return sum(point[stage] for stage in (*STAGES, "wrong")) / point["bursts"]


def snr_at(points: list[dict], target: float) -> float | None:
    """SNR where the loss first falls to ``target``, interpolated in log loss; None if it does not."""

    rows = [(p["snr_db"], max(loss(p), 0.3 / p["bursts"])) for p in points if p["bursts"]]
    for (low, a), (high, b) in zip(rows, rows[1:], strict=False):
        if a > target >= b:
            return low + (high - low) * math.log(a / target) / math.log(a / b)
    return None


def report(folder: Path) -> None:
    print("| case | dB at 10 % loss | dB at 1 % | at the SNR nearest 10 %: detect / header / payload lost | "
          f"loss at {HIGH_SNR_DB:.0f} dB | wrong bytes |")
    print("|---|---:|---:|---|---:|---:|")
    rows = {case: json.loads((folder / f"{case}.json").read_text())["points"]
            for case in CASES if (folder / f"{case}.json").exists()}
    show = lambda value: "-" if value is None else f"{value:.1f}"  # noqa: E731
    checks = []
    for case, points in rows.items():
        points = [p for p in points if p["bursts"]]
        near = min(points, key=lambda p: abs(math.log(max(loss(p), 1e-4) / 0.1)))
        split = " / ".join(str(near[stage]) for stage in STAGES)
        print(f"| {case} | {show(snr_at(points, 0.1))} | {show(snr_at(points, 0.01))} "
              f"| {near['snr_db']:.1f} dB: {split} of {near['bursts']} | {loss(points[-1]):.4f} "
              f"| {sum(p['wrong'] for p in points)} |")
        if "-24-" not in case:
            ok = near["detect"] + near["header"] <= near["payload"] / 2
            checks.append(f"L-A 2/4 {case}: opening loses {near['detect'] + near['header']}, payload "
                          f"{near['payload']} -> {'pass' if ok else 'FAIL'}")
    for case in ("flat-20-943", "flat-20-150"):
        for snr_db, stage in ((-7.0, "detect"), (-6.0, "header")):
            for p in rows.get(case, ()):
                if p["snr_db"] == snr_db and p["bursts"]:
                    share = p[stage] / p["bursts"]
                    checks.append(f"L-A 1 {case} {snr_db} dB: {stage} loses {share:.4f} of {p['bursts']} -> "
                                  f"{'pass' if share < 0.01 else 'FAIL'}")
    print("\n" + "\n".join(checks))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", choices=CASES, metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--seconds", type=float, default=55.0)
    table = commands.add_parser("report")
    table.add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        print("\n".join(CASES))
    elif args.command == "run":
        run(args.case, args.out, args.seconds)
    else:
        report(args.folder)


if __name__ == "__main__":
    main()
