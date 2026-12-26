#!/usr/bin/env python3
"""What is no long preamble, through the long detector and header; and long bursts through the short one.

    false_long.py list [--iq DIR]                     all cases, KIND-PART, one per line
    false_long.py run KIND-PART --out DIR [--iq DIR]  one case, one process -> DIR/KIND-PART.json
    false_long.py report DIR                          sums, and gate L-A 3

    ../v6_link/batch.py ../v6_long/false_long.py --out OUT --jobs 4 \\
        --only $(python false_long.py list --iq DIR) -- --iq DIR

KIND   a part is
noise  60 s of white noise at 10 MS/s
tone   60 s of noise with a tone or DC, 0 to 30 dB above it, another every 26 ms
iq     recording number PART of --iq (iq_*.iq16 of node_app's iq_start), from end to end
short  200 s of computing, about 35 s of signal: v5 and v6 bursts with the short opening, 0 to 35 dB, still and at 20 km/h
long   200 s of computing, about 37 s of signal: MCS 20-23 bursts into StreamingBurstDecoder, which has only the short detector

"accepted" means a header whose CRC, MCS and other fields all pass: a burst the receiver would wait for.
"margin" is how far the best metric that was refused stays under the threshold.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
_HERE = Path(__file__).resolve()
sys.path[:0] = [str(_HERE.parents[2] / "src"), str(_HERE.parents[1] / "v6_link")]

import numpy as np  # noqa: E402
from batch import write_result  # noqa: E402
from burst_loss import through_channel  # noqa: E402

from ofdm_link.phy.burst import BurstConfig, BurstDecodeError  # noqa: E402
from ofdm_link.phy.burst_v5 import encode_burst_v5  # noqa: E402
from ofdm_link.phy.burst_v6 import encode_burst_v6, read_v6_header  # noqa: E402
from ofdm_link.phy.mcs_table import mcs_entry  # noqa: E402
from ofdm_link.phy.opening_long import LONG_OPENING, receive_long_sig  # noqa: E402
from ofdm_link.phy.streaming import StreamingBurstDecoder  # noqa: E402
from ofdm_link.phy.sync_long import LongSync, LongSyncConfig  # noqa: E402

FS = 10_000_000
CHUNK = 1 << 18
SEED = 20261226
SIGNAL_SECONDS = 60.0
KINDS = ("noise", "tone", "iq", "short", "long")
PARTS = {"noise": 2, "tone": 2, "short": 2, "long": 2}
CONDITIONS = (dict(flat=True, cfo=23e3), dict(speed=20.0, cfo=-23e3))
SHORT_MCS = (8, 9, 10, 12, 13, 14, 15, 16, 17, 24, 27, 29, 33, 36, 39, 42, 44, 46)
HEADER_END = LONG_OPENING.sample_count(False)


def noise(rng: np.random.Generator) -> np.ndarray:
    return 0.02 * rng.standard_normal((CHUNK, 2), dtype=np.float32).view(np.complex64)[:, 0]


def tones(rng: np.random.Generator) -> np.ndarray:
    frequency = 0.0 if rng.integers(4) == 0 else rng.uniform(-0.4, 0.4)
    level = 0.02 * math.sqrt(2) * 10 ** (rng.uniform(0, 30) / 20)
    tone = level * np.exp(2j * np.pi * (frequency * np.arange(CHUNK) + rng.random()))
    return noise(rng) + tone.astype(np.complex64)


def recording(path: Path) -> Iterator[np.ndarray]:
    with open(path, "rb") as file:
        while (raw := np.fromfile(file, "<i2", 2 * CHUNK)).size >= 2:
            yield (raw[: raw.size // 2 * 2].astype(np.float32) / 32767).view(np.complex64)


class Tally:
    """The detector on a stream, and a header attempt after every candidate."""

    def __init__(self) -> None:
        self.sync = LongSync()
        self.settings = BurstConfig()
        self.recent = np.zeros(0, np.complex64)
        self.origin = 0
        self.waiting: list = []
        self.samples = self.candidates = self.crc_ok = self.accepted = 0

    def feed(self, chunk: np.ndarray) -> None:
        self.recent = np.concatenate((self.recent[-40_000:], chunk))
        self.samples += chunk.size
        self.origin = self.samples - self.recent.size
        self.waiting += self.sync.feed(chunk)
        self._headers()

    def end_stream(self) -> None:
        self.waiting += self.sync.flush()
        self._headers()
        self.waiting = []

    def _headers(self) -> None:
        later = []
        for candidate in self.waiting:
            start = candidate.start - self.origin
            if start + HEADER_END > self.recent.size:
                later.append(candidate)
                continue
            self.candidates += 1
            part = self.recent[start : start + HEADER_END]
            try:
                here = type(candidate)(0, candidate.cfo, candidate.metric)
                body = receive_long_sig(part, here, self.settings).body
                self.crc_ok += 1
                read_v6_header(body, "long")
                self.accepted += 1
            except BurstDecodeError:
                pass
        self.waiting = later

    def result(self) -> dict:
        return {"signal_seconds": self.samples / FS, "first_stage": self.sync.first_stage,
                "highest_refused": self.sync.rejected, "candidates": self.candidates,
                "crc_ok": self.crc_ok, "accepted": self.accepted}


def bursts(mcs_set: tuple[int, ...], rng: np.random.Generator) -> Iterator[np.ndarray]:
    """Random bursts of these rates behind random channels, for ever."""

    pool = []
    for mcs in mcs_set:
        entry = mcs_entry(mcs)
        for index in range(4):
            seed = int(rng.integers(1, 128))
            if entry.family == "v5":
                pool.append(encode_burst_v5(rng.bytes(int(rng.integers(60, 4000))), entry,
                                            scrambler_seed=seed).samples)
            else:
                blocks = [rng.bytes(int(rng.integers(60, 1000)))]
                pool.append(encode_burst_v6(blocks, entry, scrambler_seed=seed, burst_id=index).samples)
    while True:
        condition = CONDITIONS[int(rng.integers(len(CONDITIONS)))]
        seed = [SEED, *rng.integers(0, 1 << 31, 3).tolist()]
        sent = pool[int(rng.integers(len(pool)))]
        yield through_channel(sent, condition, rng.uniform(0, 35), seed).astype(np.complex64)


def recordings(folder: Path | None) -> list[Path]:
    return [] if folder is None else sorted(folder.glob("iq_*.iq16"))


def run(kind: str, part: int, out: Path, folder: Path | None, wall_seconds: float) -> None:
    rng = np.random.default_rng([SEED, KINDS.index(kind), part])
    started = time.monotonic()
    result = {"kind": kind, "part": part, "seed": SEED}
    tally = Tally()
    count = 0
    if kind in ("noise", "tone"):
        make = noise if kind == "noise" else tones
        for _ in range(math.ceil(SIGNAL_SECONDS * FS / CHUNK)):
            tally.feed(make(rng))
        tally.end_stream()
    elif kind == "iq":
        path = recordings(folder)[part]
        result["file"] = path.name
        for chunk in recording(path):
            tally.feed(chunk)
        tally.end_stream()
    elif kind == "short":
        for values in bursts(SHORT_MCS, rng):
            tally.feed(values)
            tally.end_stream()
            count += 1
            if time.monotonic() - started > wall_seconds:
                break
    if kind == "long":
        result |= {"signal_seconds": 0.0, "candidates": 0, "accepted": 0}
        for values in bursts((20, 21, 22, 23), rng):
            decoder = StreamingBurstDecoder()
            decoder.feed(values)
            counters = decoder.snapshot()
            result["signal_seconds"] += values.size / FS
            result["candidates"] += counters.detected_burst_candidates
            result["accepted"] += counters.header_decode_success
            count += 1
            if time.monotonic() - started > wall_seconds:
                break
    else:
        result |= tally.result()
    result |= {"bursts": count, "seconds": round(time.monotonic() - started, 1)}
    write_result(out, f"{kind}-{part}", result)
    print(json.dumps(result))


def report(folder: Path) -> None:
    threshold = LongSyncConfig().second_threshold
    print("| input | amount | stage 1 passes per s | candidates | CRC passed | accepted | margin dB | gate L-A 3 |")
    print("|---|---|---:|---:|---:|---:|---:|---|")
    for kind in KINDS:
        rows = [json.loads(path.read_text()) for path in sorted(folder.glob(f"{kind}-*.json"))]
        if not rows:
            continue
        total = {key: sum(row.get(key, 0) for row in rows)
                 for key in ("signal_seconds", "first_stage", "candidates", "crc_ok", "accepted", "bursts")}
        highest = max(row.get("highest_refused", 0.0) for row in rows)
        margin = f"{10 * math.log10(threshold / highest):.1f}" if highest else "-"
        amount = f"{total['signal_seconds']:.0f} s" + (f", {total['bursts']} bursts" if total["bursts"] else "")
        enough = total["signal_seconds"] >= SIGNAL_SECONDS
        passed = "pass" if enough and not total["accepted"] else "FAIL"
        print(f"| {kind} | {amount} | {total['first_stage'] / total['signal_seconds']:.0f} "
              f"| {total['candidates']} | {total['crc_ok']} | {total['accepted']} | {margin} | {passed} |")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    names = commands.add_parser("list")
    names.add_argument("--iq", type=Path)
    one = commands.add_parser("run")
    one.add_argument("case", metavar="KIND-PART")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--iq", type=Path)
    one.add_argument("--wall-seconds", type=float, default=200.0, help="for short and long")
    table = commands.add_parser("report")
    table.add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        parts = PARTS | {"iq": len(recordings(args.iq))}
        print("\n".join(f"{kind}-{part}" for kind in KINDS for part in range(parts[kind])))
    elif args.command == "run":
        kind, part = args.case.split("-")
        run(kind, int(part), args.out, args.iq, args.wall_seconds)
    else:
        report(args.folder)


if __name__ == "__main__":
    main()
