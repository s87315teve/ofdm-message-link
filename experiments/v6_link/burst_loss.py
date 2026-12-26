#!/usr/bin/env python3
"""Packet loss of a new-format rate next to the old one of about the same speed, whole receiver.

    burst_loss.py list                                 names of all cases, one per line
    burst_loss.py run CASE --out DIR [--bursts 90]     one case, one process -> DIR/CASE.json
    burst_loss.py report DIR                           table and pass / fail of the cases found there

A case is CONDITION-NEWvOLD.  Both formats send bursts of about the same length (--burst-ms) filled with
943-byte subframes, over the same channels and at the same SNRs, and go through the program's own
StreamingBurstDecoder: detection, header, payload, FEC.  A packet counts as lost unless it comes back
unchanged.  The SNR is Es/N0 per carrier, averaged over the fading; the reported preamble SNR is 0.9 dB
lower.  The channels are those of experiments/v6_payload/channel_loss.py (K = 6 dB, 150 ns, 5.8 GHz,
10 MS/s).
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
sys.path[:0] = [str(_HERE.parents[2] / "src"), str(_HERE.parents[1] / "v6_payload")]

import numpy as np  # noqa: E402
from batch import write_result  # noqa: E402
from channel_loss import CARRIER_HZ, FS, KMH, PHASE_NOISE, fading_taps, still_taps  # noqa: E402

from ofdm_link.phy.ampdu import pack_ampdu, unpack_ampdu  # noqa: E402
from ofdm_link.phy.burst_plan import burst_plan  # noqa: E402
from ofdm_link.phy.burst_v5 import encode_burst_v5, v5_burst_sample_count  # noqa: E402
from ofdm_link.phy.burst_v6 import DecodedBlocksBurst, encode_burst_v6  # noqa: E402
from ofdm_link.phy.mcs_table import mcs_entry  # noqa: E402
from ofdm_link.phy.streaming import StreamingBurstDecoder  # noqa: E402
from ofdm_link.radio.simulation import (  # noqa: E402
    SimulationChannelConfig,
    apply_simulation_channel,
)

SEED = 20261226
SUBFRAME_BYTES = 943
GAP = 600
HIGH_SNR_DB = 32.0
# New MCS -> the old one of about the same bits per second, and the Es/N0 (dB) the new one needs on
# paper (SPEC v6.1 2.5).
PAIRS = {24: (8, 1.3), 27: (9, 4.1), 29: (10, 5.9), 33: (12, 8.6), 36: (13, 11.4), 39: (15, 13.0),
         42: (16, 16.0), 44: (17, 17.7), 46: (17, 19.7)}
STEPS_DB = (1.0, 3.0, 5.0, 7.0, 10.0, 13.0)
CONDITIONS = {
    "static": {},
    "kmh20": dict(speed=20.0),
    "kmh40": dict(speed=40.0),
    "cfo23k": dict(cfo=23e3),
    "dc30": dict(cfo=23e3, dc=-30.0),
    "clip6": dict(clip=6.0),
    "phase": dict(phase_noise=True),
    "noise14": dict(step=14.0),
}
MOVING_AND_STILL = ("static", "kmh20", "kmh40")
CASES = [f"{c}-{new}v{old}" for c in MOVING_AND_STILL for new, (old, _) in PAIRS.items()]
CASES += [f"{c}-{new}v{PAIRS[new][0]}" for c in CONDITIONS if c not in MOVING_AND_STILL
          for new in (24, 33, 44)]


def subframe_count(mcs: int, budget: int) -> int:
    """Subframes that fill, but do not exceed, ``budget`` samples (at least one)."""

    entry, count = mcs_entry(mcs), 1
    while True:
        samples = (burst_plan(mcs, SUBFRAME_BYTES, count + 1, 64).sample_count if entry.family == "v6"
                   else v5_burst_sample_count(entry, (count + 1) * (SUBFRAME_BYTES + 1) + 3))
        if samples > budget or count == 32:
            return count
        count += 1


def encode(mcs: int, packets: list[bytes], number: int) -> np.ndarray:
    entry, seed = mcs_entry(mcs), 1 + number % 127
    blocks = [pack_ampdu([packet]) for packet in packets]
    if entry.family == "v6":
        return encode_burst_v6(blocks, entry, scrambler_seed=seed, burst_id=number % 1024).samples
    return encode_burst_v5(pack_ampdu(packets), entry, scrambler_seed=seed).samples


def received_packets(samples: np.ndarray) -> set[bytes]:
    found: set[bytes] = set()
    for burst in StreamingBurstDecoder().feed(samples.astype(np.complex64)):
        parts = burst.blocks if isinstance(burst, DecodedBlocksBurst) else (burst.body,)
        for part in parts:
            if part is not None:
                found.update(unpack_ampdu(part).mpdus)
    return found


def through_channel(sent: np.ndarray, condition: dict, snr_db: float, seed: list[int]) -> np.ndarray:
    """The burst behind one draw of the channel; the same draw for both formats."""

    rng = np.random.default_rng(seed)
    options = dict(PHASE_NOISE) if condition.get("phase_noise") else {}
    taps = (1.0 + 0.0j,) if condition.get("flat") else still_taps(rng)
    if "speed" in condition:
        taps, k_db = fading_taps()
        options |= dict(fading_doppler_cycles_per_sample=condition["speed"] * KMH / FS,
                        fading_rician_k_db=k_db)
    cfo = condition.get("cfo", 2e3)
    values = np.concatenate((np.zeros(GAP), sent, np.zeros(GAP)))
    config = SimulationChannelConfig(
        taps=taps, sample_rate_offset_ppm=round(-cfo / CARRIER_HZ * 1e6, 3),
        cfo_subcarriers=cfo / (FS / 64), seed=int(rng.integers(1 << 31)), **options)
    received, _ = apply_simulation_channel(values, config)
    noise = rng.standard_normal((received.size, 2)) @ (1.0, 1j) * math.sqrt(10 ** (-snr_db / 10) / 2)
    if "step" in condition:  # 1 ms, starting anywhere in the burst
        begin = GAP + int(rng.random() * sent.size)
        noise[begin : begin + 10_000] *= 10 ** (condition["step"] / 20)
    received = received + noise
    if "dc" in condition:
        received = received + math.sqrt(52 / 64) * 10 ** (condition["dc"] / 20) * np.exp(
            2j * np.pi * rng.random())
    if "clip" in condition:
        inside = received[GAP : GAP + sent.size]
        level = float(np.sqrt(np.mean(np.abs(inside) ** 2) / 2)) * 10 ** (condition["clip"] / 20)
        received = np.clip(received.real, -level, level) + 1j * np.clip(received.imag, -level, level)
    return 0.1 * received


def run(case: str, out: Path, bursts: int, burst_ms: float) -> None:
    name, pair = case.split("-")
    new, old = map(int, pair.split("v"))
    condition = CONDITIONS[name]
    need = PAIRS[new][1]
    snrs = [round(need + step, 1) for step in STEPS_DB] + [HIGH_SNR_DB]
    started = time.perf_counter()
    formats = {}
    for mcs in (new, old):
        count = subframe_count(mcs, round(burst_ms * 1e-3 * FS))
        rows = []
        length = 0
        for level, snr_db in enumerate(snrs):
            lost, whole = 0, 0
            for number in range(bursts):
                rng = np.random.default_rng([SEED, 1, number])
                # 939 bytes of our own numbering stand in for a frame.
                packets = [rng.bytes(SUBFRAME_BYTES - 4) for _ in range(count)]
                samples = encode(mcs, packets, number)
                length = samples.size
                got = received_packets(
                    through_channel(samples, condition, snr_db, [SEED, 2, level, number]))
                missing = sum(packet not in got for packet in packets)
                lost += missing
                whole += missing == count
            rows.append({"snr_db": snr_db, "packets": bursts * count, "lost": lost,
                         "loss": round(lost / (bursts * count), 5), "bursts_all_lost": whole})
        formats[str(mcs)] = {"packets_per_burst": count, "burst_ms": round(length / FS * 1e3, 3),
                             "rows": rows}
    result = {"case": case, "condition": condition, "new": new, "old": old, "bursts": bursts,
              "seed": SEED, "formats": formats,
              "seconds": round(time.perf_counter() - started, 1)}
    write_result(out, case, result)
    print(json.dumps({"case": case, "seconds": result["seconds"],
                      "loss": {mcs: [row["loss"] for row in f["rows"]]
                               for mcs, f in formats.items()}}))


def snr_at_loss(rows: list[dict], target: float) -> float | None:
    """Es/N0 where the loss first stays at or under ``target``, interpolated in log loss; None if never."""

    usable = rows[:-1]
    for low, high in zip(usable, usable[1:], strict=False):
        if low["loss"] > target >= high["loss"]:
            a, b = (math.log(max(row["loss"], 0.3 / row["packets"])) for row in (low, high))
            return low["snr_db"] + (high["snr_db"] - low["snr_db"]) * (a - math.log(target)) / (a - b)
    return usable[0]["snr_db"] if usable[0]["loss"] <= target else None


def report(folder: Path) -> None:
    """Where the lowest SNR already loses less than 10 %, the threshold is only known to be below it: <=."""

    print("| case | new: dB at 10 % loss | old: dB at 10 % loss | new - old | loss at 32 dB, new / old |")
    print("|---|---:|---:|---:|---|")
    for case in CASES:
        path = folder / f"{case}.json"
        if not path.exists():
            continue
        r = json.loads(path.read_text())
        new, old = (r["formats"][str(r[key])]["rows"] for key in ("new", "old"))
        a, b = snr_at_loss(new, 0.1), snr_at_loss(old, 0.1)
        below = [rows[0]["loss"] <= 0.1 for rows in (new, old)]
        gain = "-" if a is None or b is None or any(below) else f"{a - b:+.1f}"
        shown = ["-" if value is None else f"{'<= ' * low}{value:.1f}"
                 for value, low in zip((a, b), below, strict=True)]
        print(f"| {case} | {shown[0]} | {shown[1]} "
              f"| {gain} | {new[-1]['loss']:.4f} / {old[-1]['loss']:.4f} |")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", choices=CASES, metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--bursts", type=int, default=90)
    one.add_argument("--burst-ms", type=float, default=4.0)
    table = commands.add_parser("report")
    table.add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        print("\n".join(CASES))
    elif args.command == "run":
        run(args.case, args.out, args.bursts, args.burst_ms)
    else:
        report(args.folder)


if __name__ == "__main__":
    main()
