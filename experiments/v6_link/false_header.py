#!/usr/bin/env python3
"""How often pure noise is taken for a header: seconds of noise through the stream receiver.

    false_header.py list                                noise-0 ... noise-4: 5 x 60 s of noise at 10 MS/s
    false_header.py run CASE --out DIR [--seconds 60]    noise-N, any N: another seed each -> DIR/CASE.json
    false_header.py report DIR                          sum of the parts, and the rate per day

Counting to 60 s without one accepted header cannot show a rate under one a day.  The report therefore also
gives the expected rate: header attempts per second (counted) times the chance that random bits pass the
header's CRC-16 (1 in 65536) and then name a header a receiver accepts (counted on random bodies).  The
upper value takes the attempts at their 95 % limit, so that no attempt at all does not read as "never".
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import numpy as np  # noqa: E402
from batch import write_result  # noqa: E402

from ofdm_link.phy.burst import BurstConfig, BurstDecodeError  # noqa: E402
from ofdm_link.phy.burst_v5 import _valid_mcs  # noqa: E402
from ofdm_link.phy.burst_v6 import read_v6_header  # noqa: E402
from ofdm_link.phy.header_v5 import V5HeaderDecodeError, parse_v5_body  # noqa: E402
from ofdm_link.phy.streaming import StreamingBurstDecoder  # noqa: E402

FS = 10_000_000
CHUNK = 1 << 17
BODIES = 400_000
SEED = 20261226
CASES = [f"noise-{part}" for part in range(5)]


def acceptable_share(rng: np.random.Generator) -> dict[str, float]:
    """Share of random 48-bit bodies that each format's header rules let through."""

    rules = BurstConfig().v5
    accepted = {"v5": 0, "v6": 0}
    for body in rng.integers(0, 1 << 48, BODIES).tolist():
        try:
            parse_v5_body(body, valid_mcs=_valid_mcs(), max_psdu_bytes=rules.max_psdu_bytes)
            accepted["v5"] += 1
        except V5HeaderDecodeError:
            pass
        try:
            read_v6_header(body)
            accepted["v6"] += 1
        except BurstDecodeError:
            pass
    return {name: count / BODIES for name, count in accepted.items()}


def run(case: str, out: Path, seconds: float) -> None:
    started = time.perf_counter()
    part = int(case.removeprefix("noise-"))
    rng = np.random.default_rng([SEED, part])
    decoder = StreamingBurstDecoder()
    accepted = 0
    chunks = round(seconds * FS / CHUNK)
    for _ in range(chunks):
        noise = rng.standard_normal((CHUNK, 2), dtype=np.float32) * 0.02
        accepted += len(decoder.feed(noise.view(np.complex64)[:, 0]))
    counters = asdict(decoder.snapshot())
    result = {"part": part, "seed": SEED, "noise_seconds": chunks * CHUNK / FS,
              "bursts_returned": accepted, "headers_accepted": counters["header_decode_success"],
              "header_attempts": counters["header_decode_success"] + counters["header_decode_failure"],
              "candidates": counters["detected_burst_candidates"],
              "candidates_v5_or_v6": counters["detected_v5_candidates"],
              "acceptable_share": acceptable_share(rng),
              "seconds": round(time.perf_counter() - started, 1)}
    write_result(out, case, result)
    print(json.dumps(result))


def report(folder: Path) -> None:
    rows = [json.loads(path.read_text()) for path in sorted(folder.glob("noise-*.json"))]
    seconds = sum(row["noise_seconds"] for row in rows)
    attempts = sum(row["header_attempts"] for row in rows)
    share = {name: sum(row["acceptable_share"][name] for row in rows) / len(rows)
             for name in ("v5", "v6")}
    limit = attempts + 3.0 + 2.0 * attempts**0.5

    def per_day(count: float) -> dict[str, float]:
        return {name: round(count / seconds * 86400 / 65536 * value, 4)
                for name, value in share.items()}

    print(json.dumps({"noise_seconds": round(seconds, 1), "headers_accepted":
                      sum(row["headers_accepted"] for row in rows), "header_attempts": attempts,
                      "acceptable_share": share,
                      "expected_accepted_per_day": per_day(attempts),
                      "upper_accepted_per_day": per_day(limit)},
                     indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--seconds", type=float, default=60.0)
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
