#!/usr/bin/env python3
"""CPU of the long-preamble detector at 10 MS/s, in cores.  Gate L-A 5: at most 0.5 on every machine.

    detector_speed.py [--out FILE] [--signal-seconds 2]     about 20 s on one core

noise    white noise, the usual state
traffic  1500 short v5 bursts a second at 20 dB: each preamble passes stage 1 at many offsets
tone     the most expensive of 200 tones 30 dB above the noise: stage 2 runs at its ceiling
long     MCS 20 bursts back to back

"thread" is the noise through LongSyncWorker: what the owner of the stream spends on handing over the
samples, and the whole process.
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
from ofdm_link.phy.burst_v5 import encode_burst_v5  # noqa: E402
from ofdm_link.phy.burst_v6 import encode_burst_v6  # noqa: E402
from ofdm_link.phy.mcs_table import mcs_entry  # noqa: E402
from ofdm_link.phy.sync_long import LongSync, LongSyncConfig, LongSyncWorker, scan  # noqa: E402

FS = 10_000_000
CHUNK = 8192  # one receive feed
LIMIT = 0.5


def repeated(burst: np.ndarray, period: int, size: int, noise: np.ndarray) -> np.ndarray:
    one = np.zeros(period, np.complex64)
    one[: min(burst.size, period)] = burst[:period]
    return np.resize(one, size) + noise


def cores(signal: np.ndarray) -> dict:
    sync = LongSync()
    started = time.process_time()
    found = 0
    for at in range(0, signal.size, CHUNK):
        found += len(sync.feed(signal[at : at + CHUNK]))
    spent = time.process_time() - started
    seconds = signal.size / FS
    return {"cores": round(spent / seconds, 3), "candidates_per_s": round(found / seconds),
            "stage_1_passes_per_s": round(sync.first_stage / seconds)}


def threaded(signal: np.ndarray) -> dict:
    worker = LongSyncWorker(max_backlog_samples=signal.size + 1)
    whole, own = time.process_time(), time.thread_time()
    for at in range(0, signal.size, CHUNK):
        worker.submit(signal[at : at + CHUNK], at)
    handing_over = time.thread_time() - own
    worker.flush()
    worker.wait_settled(signal.size, timeout=600.0)
    worker.close()
    seconds = signal.size / FS
    return {"owner_cores": round(handing_over / seconds, 4),
            "process_cores": round((time.process_time() - whole) / seconds, 3)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--signal-seconds", type=float, default=2.0)
    args = parser.parse_args()

    size = round(args.signal_seconds * FS)
    rng = np.random.default_rng(20261226)
    noise = 0.02 * rng.standard_normal((size, 2), dtype=np.float32).view(np.complex64)[:, 0]
    short = encode_burst_v5(rng.bytes(300), mcs_entry(12), scrambler_seed=1).samples
    long = encode_burst_v6([rng.bytes(943)], mcs_entry(20), scrambler_seed=1, burst_id=0).samples
    level = 0.02 * np.sqrt(2.0)

    def tone(frequency: float, count: int) -> np.ndarray:
        phase = 2j * np.pi * frequency * np.arange(count)
        return noise[:count] + (level * 10**1.5 * np.exp(phase)).astype(np.complex64)

    worst = max(np.linspace(-0.4, 0.4, 200),
                key=lambda f: scan(tone(f, 9043), LongSyncConfig()).first_stage)
    result = {
        "machine": platform.machine(), "host_cpus": os.cpu_count(),
        "backend": native_backend.describe()["sync_long"],
        "noise": cores(noise),
        "traffic": cores(repeated(10 * level * short, FS // 1500, size, noise)),
        "tone": {"cycles_per_sample": round(float(worst), 4), **cores(tone(worst, size))},
        "long": cores(repeated(10 * level * long, long.size + 80, size, noise)),
        "thread": threaded(noise),
    }
    worst_cores = max(result[name]["cores"] for name in ("noise", "traffic", "tone", "long"))
    result["gate_L-A_5"] = "pass" if worst_cores <= LIMIT else "FAIL"
    text = json.dumps(result, indent=1)
    if args.out is not None:
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
