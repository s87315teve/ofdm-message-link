#!/usr/bin/env python3
"""Where the long opening alone fails: misses of the detector, and headers lost after a detection.

    opening_limit.py list                                names of all cases, CONDITION-PART
    opening_limit.py run CASE --out DIR [--seconds 110]  one case, one process -> DIR/CASE.json
    opening_limit.py report DIR                          both against SNR, and gate L-A 1

    ../v6_link/batch.py ../v6_long/opening_limit.py --out DIR --jobs 4

long_chain.py stops where the payload loses everything, about 5 dB above the detector's limit, and its
bursts are too few for a rate of 1 %.  Same channels, detector and header receiver; the burst ends after
its header.  SNR is the preamble SNR, averaged over the fading.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
_HERE = Path(__file__).resolve()
sys.path[:0] = [str(_HERE.parents[2] / "src"), str(_HERE.parents[1] / "v6_link")]

import numpy as np  # noqa: E402
from batch import write_result  # noqa: E402
from burst_loss import GAP, through_channel  # noqa: E402
from long_chain import CARRIER_TO_PREAMBLE_DB, CONDITIONS, SEED, snr_at  # noqa: E402

from ofdm_link.phy.burst import BurstConfig, BurstDecodeError  # noqa: E402
from ofdm_link.phy.header_v6 import V6Header  # noqa: E402
from ofdm_link.phy.opening_long import LONG_OPENING, receive_long_sig  # noqa: E402
from ofdm_link.phy.sync_long import LongSync  # noqa: E402

PARTS = {"flat": 5, "kmh20": 5}
CASES = [f"{name}-{part}" for name, parts in PARTS.items() for part in range(parts)]
SNRS_DB = [0.5 * n - 14.0 for n in range(19)]


def receive(values: np.ndarray, body: int, settings: BurstConfig) -> str:
    sync = LongSync()
    outcome = "detect"
    for candidate in sync.feed(values) + sync.flush():
        if abs(candidate.start - GAP) > 16:
            continue
        outcome = "header"
        try:
            if receive_long_sig(values, candidate, settings).body == body:
                return "ok"
        except BurstDecodeError:
            pass
    return outcome


def run(case: str, out: Path, seconds: float) -> None:
    name, part = case.split("-")
    settings = BurstConfig()
    points = [dict(snr_db=snr_db, bursts=0, detect=0, header=0) for snr_db in SNRS_DB]
    started, number = time.monotonic(), 0
    while time.monotonic() - started < seconds:
        body = V6Header(20, 1, 943, 1 + number % 127, number % 1024, 32).to_body()
        sent = LONG_OPENING.transmit((body,), settings)
        for index, point in enumerate(points):
            values = through_channel(sent, CONDITIONS[name], point["snr_db"] + CARRIER_TO_PREAMBLE_DB,
                                     [SEED, 3, int(part), index, number]).astype(np.complex64)
            outcome = receive(values, body, settings)
            point["bursts"] += 1
            if outcome != "ok":
                point[outcome] += 1
        number += 1
    write_result(out, case, {"case": case, "condition": CONDITIONS[name], "seed": SEED, "points": points,
                             "seconds": round(time.monotonic() - started, 1)})
    print(json.dumps({"case": case, "bursts_per_snr": number}))


def report(folder: Path) -> None:
    for name in PARTS:
        files = [json.loads(path.read_text())["points"] for path in sorted(folder.glob(f"{name}-*.json"))]
        if not files:
            continue
        total = [dict(snr_db=rows[0]["snr_db"], **{k: sum(row[k] for row in rows)
                                                 for k in ("bursts", "detect", "header")})
                 for rows in zip(*files, strict=True)]
        print(f"\n{name}\n| SNR dB | bursts | detector misses | header lost, of the detected |\n|---:|---:|---:|---:|")
        for p in total:
            seen = p["bursts"] - p["detect"]
            print(f"| {p['snr_db']:.1f} | {p['bursts']} | {p['detect']} ({p['detect'] / p['bursts']:.2%}) "
                  f"| {p['header']} ({p['header'] / max(seen, 1):.2%}) |")
        zero = dict(detect=0, header=0, payload=0, wrong=0)
        misses = [zero | dict(snr_db=p["snr_db"], bursts=p["bursts"], detect=p["detect"]) for p in total]
        headers = [zero | dict(snr_db=p["snr_db"], bursts=p["bursts"] - p["detect"], header=p["header"])
                   for p in total]
        for title, rows in (("detector", misses), ("header", headers)):
            limits = [snr_at(rows, target) for target in (0.1, 0.01)]
            print(f"{title}: 10 % and 1 % at", *("-" if v is None else f"{v:.1f} dB" for v in limits))
        if name == "flat":
            at = {p["snr_db"]: p for p in total}
            for snr_db, stage in ((-7.0, "detect"), (-6.0, "header")):
                share = at[snr_db][stage] / at[snr_db]["bursts"]
                print(f"L-A 1 {snr_db} dB: {stage} loses {share:.4%} of {at[snr_db]['bursts']} -> "
                      f"{'pass' if share < 0.01 else 'FAIL'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", choices=CASES, metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--seconds", type=float, default=110.0)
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
