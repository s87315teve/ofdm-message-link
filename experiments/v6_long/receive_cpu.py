#!/usr/bin/env python3
"""What listening for the long-range opening costs the receive loop, at real time (gate L-A 5).

    taskset -c 0-3 python receive_cpu.py --out FILE.json

Feeds a MessageReceiver (2 decode workers, as a node's receive thread does) 8192 samples at a time,
10 MS/s, no faster than they would come: noise with 100 bursts of MCS 12 a second, 3 ms each, and
in the "control" signal also 10 long-range control bursts a second.  Each round runs phy.v6.long_rx
off and on; the numbers are CPU seconds of the feeding thread, and of the whole process (the
detector's thread is the difference), per second of signal, and how late a feed ended at most.
Starts no node and opens no radio.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import numpy as np  # noqa: E402

from ofdm_link.phy.mcs_table import mcs_entry  # noqa: E402
from ofdm_message_link.link import (  # noqa: E402
    MessageReceiver,
    MessageTransmitter,
    build_phy_profile,
    load_link_config,
)

RATE = 10_000_000
CHUNK = 8192


def make_profile(long_rx: bool):
    config = load_link_config(str(ROOT / "configs/default.yaml"),
                              [str(ROOT / "configs/profiles/duplex_fdd_2420_2460.yaml"),
                               str(ROOT / "configs/profiles/new_format_tx.yaml")])
    v6 = replace(config.phy.v6, long_rx=long_rx)
    return build_phy_profile(replace(config, phy=replace(config.phy, v6=v6)))


def one_second(profile, control: bool) -> np.ndarray:
    rng = np.random.default_rng(1)
    sender = MessageTransmitter(profile, mcs_entry=mcs_entry(12))
    signal = 0.002 * rng.normal(size=(RATE, 2)) @ [1, 1j]
    for number in range(100):
        pieces = [sender.fragment_message(rng.bytes(800))[0] for _ in range(4)]
        samples = sender.encode_datagrams(pieces).samples
        start = number * RATE // 100
        signal[start : start + samples.size] += 0.05 * samples
        if control and number % 10 == 0:
            samples = sender.encode_datagrams((), entry=mcs_entry(20),
                                              control_payloads=(rng.bytes(60),)).samples
            signal[start + 60_000 : start + 60_000 + samples.size] += 0.05 * samples
    return signal.astype(np.complex64)


def measure(profile, signal: np.ndarray, seconds: int) -> dict:
    receiver = MessageReceiver(profile, decode_workers=2)
    try:
        for start in range(0, signal.size, CHUNK):  # warm: workers, caches
            receiver.feed(signal[start : start + CHUNK], assume_finite=True)
        receiver.flush(30.0)
        before = receiver.decoder_snapshot()
        thread, process, begin = time.thread_time(), time.process_time(), time.monotonic()
        late, position = 0.0, 0
        for _ in range(seconds):
            for start in range(0, signal.size, CHUNK):
                chunk = signal[start : start + CHUNK]
                position += chunk.size
                due = begin + position / RATE
                time.sleep(max(0.0, due - time.monotonic()))
                receiver.feed(chunk, assume_finite=True)
                late = max(late, time.monotonic() - due)
        thread, process = time.thread_time() - thread, time.process_time() - process
        receiver.flush(30.0)
        after = receiver.decoder_snapshot()
    finally:
        receiver.close()
    return {
        "feeding_thread": round(thread / seconds, 4), "process": round(process / seconds, 4),
        "latest_feed_ms": round(1e3 * late, 2),
        "bursts": after.valid_decoded_bursts - before.valid_decoded_bursts,
        "long": after.detected_long_candidates - before.detected_long_candidates,
        "samples_not_searched": after.long_rx_dropped_samples,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=5, help="of signal, each run")
    parser.add_argument("--rounds", type=int, default=4)
    args = parser.parse_args()
    profiles = {on: make_profile(on) for on in (False, True)}
    result: dict = {"machine": os.uname().machine, "seconds": args.seconds, "runs": []}
    for name in ("data", "control"):
        signal = one_second(profiles[True], name == "control")
        for number in range(args.rounds):
            for on in (False, True) if number % 2 == 0 else (True, False):
                row = {"signal": name, "long_rx": on, **measure(profiles[on], signal, args.seconds)}
                result["runs"].append(row)
                print(json.dumps(row), flush=True)
    args.out.write_text(json.dumps(result, indent=1) + "\n")


if __name__ == "__main__":
    main()
