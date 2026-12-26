#!/usr/bin/env python3
"""Block error rate of the LDPC block codec on an ideal channel (AWGN, known noise), and the 1 % thresholds.

    awgn.py run --out FILE.jsonl                                       every rate, 900 B, the module's decoder
    awgn.py run --out FILE.jsonl --rates 2:120 --base-graph 1          graph 1 and repetition instead of two segments
    awgn.py run --out FILE.jsonl --rates 2:308,6:873 --copies 2        two receptions of the same bits, combined
    awgn.py run --out FILE.jsonl --rates 2:308 --decoder sionna        the same blocks and noise, Sionna's decoder
    awgn.py report FILE.jsonl ...                                      thresholds
    awgn.py start FILE.jsonl                                           where another decoder's curve should --start

SNR is Es/N0 per data symbol, of one copy.  A block fills whole OFDM symbols of 96 data subcarriers, so the real rate
is a little below the nominal one.  Mapping and soft demapping are the project's.  A curve starts at the Shannon limit
and goes up in steps of --step dB until the error rate is below --stop.  Every point is one JSON line; points already
in the file are not run again.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from nr_reference import RATES, transmitted_positions  # noqa: E402

from ofdm_link.phy.block_codec import BlockCodec, BlockCodePlan  # noqa: E402
from ofdm_link.phy.codec import MCS, map_symbols  # noqa: E402
from ofdm_link.phy.label_order import mapper_to_nr, nr_to_mapper  # noqa: E402
from ofdm_link.phy.soft import soft_demap_symbols  # noqa: E402

DATA_SUBCARRIERS = 96
CURVE = ("bits_per_symbol", "rate_1024", "block_bytes", "base_graph", "copies", "decoder", "iterations", "scale")
BATCH = 50


class Native:
    def __init__(self, plan: BlockCodePlan, iterations: int) -> None:
        self.codec, self.plan = BlockCodec(max_iterations=iterations), plan

    def failures(self, receptions: list[np.ndarray], blocks: list[bytes]) -> int:
        """Failed blocks, combining as the link does: each copy alone, then the sum of the soft values."""

        failed = 0
        decoded = [self.codec.decode(llrs, self.plan) for llrs in receptions]
        for block, *copies in zip(blocks, *decoded, strict=True):
            data = next((copy.data for copy in copies if copy.ok), None)
            if data is None and len(copies) == 2:
                data = self.codec.decode_soft(self.codec.combine(copies[0].llr, copies[1].llr), self.plan).data
            failed += data != block
        return failed


class Sionna:
    """Belief propagation in floating point on Sionna's parity-check matrix, after a rate recovery in NumPy."""

    def __init__(self, plan: BlockCodePlan, iterations: int) -> None:
        import torch
        from sionna.phy.fec.ldpc import LDPC5GEncoder, LDPCBPDecoder

        torch.set_num_threads(1)
        encoder = LDPC5GEncoder(plan.info_bits, 2 * plan.info_bits, bg=f"bg{plan.base_graph}", device="cpu")
        self.torch, self.plan, self.k, self.z = torch, plan, encoder.k_ldpc, encoder.z
        self.positions = transmitted_positions(plan, plan.output_bits[0], 0)
        # Parity never sent says nothing: leave out the end of the graph that only leads to it.
        last = 2 * self.z + (self.positions % (plan.soft_value_count // plan.segments)).max()
        self.columns = max(self.z * (last // self.z + 1), self.k + 4 * self.z)
        matrix = encoder.pcm[: self.columns - self.k, : self.columns]
        self.decoder = LDPCBPDecoder(matrix, num_iter=iterations, device="cpu")

    def failures(self, receptions: list[np.ndarray], blocks: list[bytes]) -> int:
        llrs = np.sum(receptions, axis=0).reshape(len(blocks), -1)
        soft = [np.bincount(self.positions, received, self.plan.soft_value_count) for received in llrs]
        soft = np.reshape(soft, (len(blocks) * self.plan.segments, -1))
        full = np.hstack((np.zeros((len(soft), 2 * self.z)), soft)).astype(np.float32)
        full[:, self.plan.info_bits : self.k] = 100.0
        # Sionna: positive = bit 1.
        bits = self.decoder(self.torch.tensor(-full[:, : self.columns])).numpy()
        carried = self.plan.info_bits - (24 if self.plan.segments > 1 else 0)
        bits = bits[:, :carried].reshape(len(blocks), -1)[:, : 8 * self.plan.block_bytes]
        decided = np.packbits(bits.astype(np.uint8), axis=1)
        return sum(row.tobytes() != block for row, block in zip(decided, blocks, strict=True))


def run_point(decoder, plan: BlockCodePlan, args, rate: int, snr_db: float) -> tuple[int, int]:
    codec, mode = BlockCodec(), {2: MCS.QPSK, 4: MCS.QAM16, 6: MCS.QAM64}[plan.bits_per_symbol]
    noise_variance = 10 ** (-snr_db / 10)
    blocks_sent = failed = 0
    while blocks_sent < args.blocks and failed < args.errors:
        # The seed names the point and the batch, so every decoder sees the same blocks and noise.
        rng = np.random.default_rng([args.seed, plan.bits_per_symbol, rate, round(100 * snr_db) + 10000, blocks_sent])
        blocks = [rng.bytes(plan.block_bytes) for _ in range(BATCH)]
        # The mask stands for the scrambler.
        coded = codec.encode(blocks, plan)
        mask = rng.integers(0, 2, coded.size, dtype=np.uint8)
        symbols = map_symbols(nr_to_mapper(coded ^ mask, plan.bits_per_symbol), mode)
        receptions = []
        for _ in range(args.copies):
            noise = rng.normal(size=(symbols.size, 2)) @ (1, 1j) * math.sqrt(noise_variance / 2)
            # One block at a time: the demapper takes at most 300,000 symbols.
            llrs = np.concatenate([
                soft_demap_symbols(part, mode, noise_variance).llrs for part in np.split(symbols + noise, BATCH)
            ])
            llrs = mapper_to_nr(llrs, plan.bits_per_symbol) * (1 - 2 * mask.astype(np.float32))
            receptions.append(args.scale * llrs)
        failed += decoder.failures(receptions, blocks)
        blocks_sent += BATCH
    return blocks_sent, failed


def run(args) -> None:
    done: dict[tuple, dict[float, dict]] = {}
    if args.out.exists():
        for line in args.out.read_text().splitlines():
            point = {"scale": 1.0} | json.loads(line)
            done.setdefault(tuple(point[name] for name in CURVE), {})[point["snr_db"]] = point
    for qm, rate in args.rates:
        probe = BlockCodePlan.for_rate(args.block_bytes, rate / 1024, qm, (qm,), args.base_graph)
        symbols = DATA_SUBCARRIERS * math.ceil(
            probe.total_info_bits * 1024 / (rate * qm * DATA_SUBCARRIERS))
        plan = BlockCodePlan(args.block_bytes, probe.base_graph, qm, (symbols * qm,) * BATCH)
        curve = (qm, rate, args.block_bytes, plan.base_graph, args.copies, args.decoder, args.iterations,
                 args.scale)
        known = done.get(curve, {})
        decoder = None
        efficiency = plan.total_info_bits / symbols
        snr_db = args.start
        if snr_db is None:
            snr_db = round(10 * math.log10((2**efficiency - 1) / args.copies), 1)
        while True:
            point = known.get(snr_db)
            if point is None:
                decoder = decoder or (Native if args.decoder == "native" else Sionna)(plan, args.iterations)
                sent, failed = run_point(decoder, plan, args, rate, snr_db)
                point = dict(zip(CURVE, curve, strict=True)) | {
                    "output_bits": plan.output_bits[0], "snr_db": snr_db, "blocks": sent, "failed": failed,
                    "seed": args.seed}
                with args.out.open("a") as file:
                    file.write(json.dumps(point) + "\n")
            bler = point["failed"] / point["blocks"]
            print(curve, f"{snr_db:6.2f} dB  {point['failed']}/{point['blocks']}  {bler:.4f}", flush=True)
            if bler < args.stop:
                break
            snr_db = round(snr_db + (args.step if bler < 0.95 else 0.2), 2)


def threshold(points: list[tuple[float, float]], target: float) -> float | None:
    """SNR where the error rate crosses ``target``, linear in log10 between the two points around it."""

    points = sorted(points)
    for (low, above), (high, below) in zip(points, points[1:], strict=False):
        if above >= target > below:
            below = max(below, 1e-5)
            share = math.log10(above / target) / math.log10(above / below)
            return low + share * (high - low)
    return None


def report(args) -> None:
    curves: dict[tuple, list[tuple[float, float]]] = {}
    for path in args.files:
        for line in path.read_text().splitlines():
            point = {"scale": 1.0} | json.loads(line)
            key = tuple(point[name] for name in CURVE) + (point["output_bits"],)
            curves.setdefault(key, []).append((point["snr_db"], point["failed"] / point["blocks"]))
    print("| " + " | ".join((*CURVE, "E", "10 %", "1 %")) + " |")
    print("|" + "---|" * (len(CURVE) + 3))
    for key, points in sorted(curves.items()):
        found = [threshold(points, target) for target in (0.1, 0.01)]
        cells = ["—" if value is None else f"{value:.2f}" for value in found]
        print("| " + " | ".join((*map(str, key), *cells)) + " |")


def start(args) -> None:
    """The measured SNR 0.1 to 0.2 dB below the 1 % point of one curve."""

    points = [json.loads(line) for line in args.file.read_text().splitlines()]
    target = threshold([(point["snr_db"], point["failed"] / point["blocks"]) for point in points], 0.01)
    print(max(point["snr_db"] for point in points if point["snr_db"] <= target - 0.1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)
    runner = commands.add_parser("run")
    runner.set_defaults(call=run)
    runner.add_argument("--out", type=Path, required=True)
    runner.add_argument("--rates", default=RATES, help="Qm:R,...  R is 1024 x the code rate; default all",
                        type=lambda text: [tuple(map(int, item.split(":"))) for item in text.split(",")])
    runner.add_argument("--block-bytes", type=int, default=900)
    runner.add_argument("--base-graph", type=int, choices=(1, 2))
    runner.add_argument("--copies", type=int, choices=(1, 2), default=1)
    runner.add_argument("--decoder", choices=("native", "sionna"), default="native")
    runner.add_argument("--iterations", type=int, default=20)
    runner.add_argument("--scale", type=float, default=1.0, help="multiply the LLRs: a wrong noise estimate")
    runner.add_argument("--blocks", type=int, default=3000, help="most blocks per point")
    runner.add_argument("--errors", type=int, default=60, help="a point ends early at this many failed blocks")
    runner.add_argument("--start", type=float, help="first SNR, dB; default the Shannon limit")
    runner.add_argument("--step", type=float, default=0.1)
    runner.add_argument("--stop", type=float, default=0.005)
    runner.add_argument("--seed", type=int, default=1)
    reporter = commands.add_parser("report")
    reporter.set_defaults(call=report)
    reporter.add_argument("files", type=Path, nargs="+")
    starter = commands.add_parser("start")
    starter.set_defaults(call=start)
    starter.add_argument("file", type=Path)
    args = parser.parse_args()
    args.call(args)


if __name__ == "__main__":
    main()
