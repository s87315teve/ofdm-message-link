#!/usr/bin/env python3
"""Single-core time of the payload modulator and demodulator, at the fastest rate.

    speed.py [--seconds 3] [--out FILE.json]

MCS 46 (64QAM 873/1024) carries a 943-byte block in 15.4 OFDM symbols: 17 blocks in a full 4 ms burst,
or one block per burst when packets come one at a time.  Prints microseconds per burst and per block, and
the share of one core that 4000 blocks per second take.  Without the FEC, which is another module.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import numpy as np  # noqa: E402

from ofdm_link.phy import native_backend  # noqa: E402
from ofdm_link.phy.payload_ofdm import (  # noqa: E402
    InitialChannel,
    PayloadLayout,
    demodulate,
    modulate,
)

BLOCKS_PER_SECOND = 4000
BURSTS = {"17 blocks": (17, 262), "1 block": (1, 16)}


def median_us(call, seconds: float) -> float:
    times, end = [], time.perf_counter() + seconds
    while time.perf_counter() < end or len(times) < 5:
        started = time.perf_counter()
        call()
        times.append(time.perf_counter() - started)
    return 1e6 * float(np.median(times))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--seconds", type=float, default=3.0)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    rng = np.random.default_rng(1)
    result = {"machine": platform.machine(), "numpy": np.__version__, "blocks_per_second": BLOCKS_PER_SECOND}
    for name, (blocks, data_symbols) in BURSTS.items():
        layout = PayloadLayout(data_symbols, 64, 3, 6)
        bits = rng.integers(0, 2, layout.coded_bits, dtype=np.uint8)
        samples = modulate(bits, layout)
        noise = rng.standard_normal(samples.size) + 1j * rng.standard_normal(samples.size)
        received = (samples + noise * np.sqrt(0.01 / 2)).astype(np.complex64)
        channel = InitialChannel(np.ones(52, complex), 0.01, 5, -192.0)
        calls = {"demodulate": lambda r=received, c=channel, p=layout: demodulate(r, c, p)}
        calls["demodulate with symbols"] = lambda r=received, c=channel, p=layout: demodulate(
            r, c, p, with_symbols=True)
        for backend in ("native", "python"):
            calls[f"modulate_{backend}"] = lambda b=bits, p=layout: modulate(b, p)
        for step, call in calls.items():
            if step.startswith("modulate"):
                native_backend.set_choice(step.split("_")[1], "tx")
            burst = median_us(call, args.seconds)
            result[f"{step}, {name}"] = {
                "us_per_burst": round(burst, 1),
                "us_per_block": round(burst / blocks, 1),
                "core_share": round(burst / blocks * 1e-6 * BLOCKS_PER_SECOND, 3),
            }
    print(json.dumps(result, indent=1))
    if args.out:
        args.out.write_text(json.dumps(result, indent=1) + "\n")


if __name__ == "__main__":
    main()
