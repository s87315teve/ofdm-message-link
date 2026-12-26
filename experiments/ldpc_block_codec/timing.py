#!/usr/bin/env python3
"""Encode and decode time of one block on one core, for every rate.

    taskset -c 4 python timing.py [--block-bytes 943] [--repeats 40]

Decode is timed three ways: far above the threshold (+6 dB), just above it (the lowest SNR, in steps of 0.25 dB, where
all blocks decode) and 2 dB below that, where every block fails after all iterations.  Times are medians, in microseconds; soft demapping,
scrambling and the change of label order are not in them.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from nr_reference import RATES  # noqa: E402

from ofdm_link.phy.block_codec import BlockCodec, BlockCodePlan  # noqa: E402
from ofdm_link.phy.codec import MCS, map_symbols  # noqa: E402
from ofdm_link.phy.label_order import mapper_to_nr, nr_to_mapper  # noqa: E402
from ofdm_link.phy.soft import soft_demap_symbols  # noqa: E402

DATA_SUBCARRIERS = 96


def timed(call, *args):
    start = time.perf_counter()
    result = call(*args)
    return (time.perf_counter() - start) * 1e6, result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--block-bytes", type=int, default=943)
    parser.add_argument("--repeats", type=int, default=40)
    args = parser.parse_args()
    codec, rng = BlockCodec(), np.random.default_rng(1)

    print("| Qm | R x1024 | graph | E | encode | decode +6 dB | (iter.) | decode at threshold | (iter.) | decode, fails |")
    print("|" + "---|" * 10)
    for warm, (qm, rate) in enumerate((RATES[0], *RATES)):
        probe = BlockCodePlan.for_rate(args.block_bytes, rate / 1024, qm, (qm,))
        symbols = DATA_SUBCARRIERS * math.ceil(probe.total_info_bits * 1024 / (rate * qm * DATA_SUBCARRIERS))
        plan = BlockCodePlan(args.block_bytes, probe.base_graph, qm, (symbols * qm,))
        mode = {2: MCS.QPSK, 4: MCS.QAM16, 6: MCS.QAM64}[qm]
        blocks = [rng.bytes(args.block_bytes) for _ in range(args.repeats)]
        coded = [timed(codec.encode, [block], plan) for block in blocks]

        def decode(snr_db, plan=plan, coded=coded, mode=mode, qm=qm, symbols=symbols):
            variance, times, results = 10 ** (-snr_db / 10), [], []
            for _, bits in coded:
                noise = rng.normal(size=(symbols, 2)) @ (1, 1j) * math.sqrt(variance / 2)
                received = map_symbols(nr_to_mapper(bits, qm), mode) + noise
                llrs = mapper_to_nr(soft_demap_symbols(received, mode, variance).llrs, qm)
                spent, (result,) = timed(codec.decode, llrs, plan)
                times.append(spent)
                results.append(result)
            return np.median(times), np.mean([r.iterations for r in results]), sum(r.ok for r in results)

        snr_db = 10 * math.log10(2 ** (plan.total_info_bits / symbols) - 1)
        while (near := decode(snr_db))[2] < args.repeats:
            snr_db += 0.25
        far, below = decode(snr_db + 6), decode(snr_db - 2)
        assert far[2] == args.repeats and below[2] == 0
        encode = np.median([spent for spent, _ in coded])
        row = (f"| {qm} | {rate} | {plan.base_graph} | {plan.output_bits[0]} | {encode:.0f} | {far[0]:.0f} | {far[1]:.1f}"
               f" | {near[0]:.0f} | {near[1]:.1f} | {below[0]:.0f} |")
        if warm:  # the first round only warms up
            print(row, flush=True)


if __name__ == "__main__":
    main()
