#!/usr/bin/env python3
"""Pick the midamble: the NR Gold sequence whose OFDM symbol has the lowest peak-to-average ratio.

    pick_midamble.py --out midamble.json [--count 262144]

Tries c_init = 1 .. count, each as 104 QPSK values on the payload's carriers, on a 4 times
oversampled waveform.  The best one goes into payload_layout.MIDAMBLE_GOLD_INIT and its bits into
tests/phy/test_payload_ofdm.py.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import numpy as np  # noqa: E402

from ofdm_link.phy.payload_layout import (  # noqa: E402
    ACTIVE_CARRIERS,
    FFT_SIZE,
    gold_qpsk,
    gold_sequence,
)

OVERSAMPLING = 4
BATCH = 4096


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--count", type=int, default=1 << 18)
    args = parser.parse_args()

    # The sequence is linear in c_init: that of 0, plus one fixed sequence per set bit.
    length = 2 * ACTIVE_CARRIERS.size
    base = gold_sequence(0, length)
    per_bit = np.array([gold_sequence(1 << bit, length) ^ base for bit in range(31)])
    size = OVERSAMPLING * FFT_SIZE
    found = []
    for start in range(1, args.count + 1, BATCH):
        initial = np.arange(start, min(start + BATCH, args.count + 1))
        chosen = initial[:, None] >> np.arange(31) & 1
        bits = (chosen @ per_bit + base) % 2
        grid = np.zeros((initial.size, size), dtype=np.complex64)
        grid[:, ACTIVE_CARRIERS % size] = gold_qpsk(bits)
        power = np.abs(np.fft.ifft(grid, axis=1)) ** 2
        ratio = 10 * np.log10(power.max(axis=1) / power.mean(axis=1))
        best = np.argsort(ratio)[:10]
        found += [(float(ratio[i]), int(initial[i])) for i in best]
        found = sorted(found)[:10]
    result = {
        "tried": args.count,
        "oversampling": OVERSAMPLING,
        "best": [{"c_init": initial, "papr_db": round(ratio, 3)} for ratio, initial in found],
        "bits_hex": np.packbits(gold_sequence(found[0][1], length)).tobytes().hex(),
    }
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
