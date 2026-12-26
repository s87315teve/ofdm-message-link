#!/usr/bin/env python3
"""Run the cases of a script in this folder side by side; stop at any time and go on later.

    batch.py SCRIPT --out DIR --jobs 4 [--only CASE ...] [-- options of SCRIPT run]

    taskset -c 12-15 nice -n 19 python batch.py burst_loss.py --out DIR --jobs 4
    python batch.py burst_loss.py --out DIR1000 --jobs 2 --only kmh20-33v12 kmh40-33v12 -- --bursts 1000

A case is done when DIR/CASE.json exists: it is written last and appears whole.  The same command again runs
only the cases that have none, so stopping costs the cases under way and nothing else.  Ctrl-C or SIGTERM to
this program ends those cases first (node cases stop their nodes) and then this program.  To repeat a case,
delete its file.  Other options of SCRIPT need another DIR: the names do not carry them.

Exit code: 0 every case ran, 1 a case failed, 130 stopped.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STOP_S = 60.0


def result_path(out: Path, case: str) -> Path:
    return out / f"{case}.json"


def write_result(out: Path, case: str, result: dict) -> None:
    """DIR/CASE.json, there only once it is complete."""

    out.mkdir(parents=True, exist_ok=True)
    path = result_path(out, case)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(result, indent=1) + "\n")
    partial.replace(path)


def end(children: dict[str, subprocess.Popen]) -> None:
    """Ask every case to stop; a case that does not is killed with the processes it started."""

    for child in children.values():
        child.terminate()
    deadline = time.monotonic() + STOP_S
    for name, child in children.items():
        try:
            child.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            print(f"{name}: killed", flush=True)
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def run_all(script: Path, out: Path, waiting: list[str], jobs: int, options: list[str],
            stop: threading.Event) -> list[str]:
    """Run the cases, ``jobs`` at a time, until all have run or ``stop`` is set; the failed ones."""

    running: dict[str, subprocess.Popen] = {}
    failed: list[str] = []
    waiting = list(waiting)
    try:
        while (waiting or running) and not stop.is_set():
            while waiting and len(running) < jobs:
                name = waiting.pop(0)
                # A session of its own: Ctrl-C reaches this program only, which ends the cases in order.
                running[name] = subprocess.Popen(
                    [sys.executable, str(script), "run", name, "--out", str(out), *options],
                    start_new_session=True)
            for name, child in list(running.items()):
                if child.poll() is not None:
                    del running[name]
                    if child.returncode:
                        failed.append(name)
            stop.wait(0.2)
    finally:
        end(running)
    return failed


def main() -> int:
    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("script", help="burst_loss.py, false_header.py or two_nodes_udp.py")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--only", nargs="+", metavar="CASE")
    args = parser.parse_args(argv[:cut])
    script = HERE / args.script
    cases = args.only or subprocess.run(
        [sys.executable, str(script), "list"], check=True, capture_output=True, text=True
    ).stdout.split()
    waiting = [case for case in cases if not result_path(args.out, case).exists()]
    print(f"{len(cases)} cases, {len(cases) - len(waiting)} done before", flush=True)

    stop = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: stop.set())
    failed = run_all(script, args.out, waiting, max(1, args.jobs), argv[cut + 1:], stop)
    left = [case for case in cases if not result_path(args.out, case).exists()]
    print(f"{len(cases) - len(left)} of {len(cases)} have a result; "
          f"failed now: {' '.join(failed) or 'none'}", flush=True)
    if stop.is_set():
        return 130
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
