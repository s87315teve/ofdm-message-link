#!/usr/bin/env python3
"""Gate L-B: do two nodes change to the long-range control rate in time, and back, without hopping?

    mode_udp.py list                      names of all cases, one per line
    mode_udp.py run CASE --out DIR        one case (12-30 s) -> DIR/CASE.json; exit 1 if it failed
    mode_udp.py report DIR                table of the cases found there

    taskset -c 0-3 python mode_udp.py run cut-1way-idle --out DIR

THIS STARTS NODES (two child processes a case, on ports the system picks); no radio.  The samples go
through a relay in this program, which adds noise at a preamble SNR that follows the case's
timetable, for each direction, or lets nothing through.  ``-idle`` cases send control bursts only;
``-data`` ones also 40 packets a second of 60-200 bytes each way at MCS 24, ``fade-auto`` at the
rate the link adaptation picks from a table with MCS 20-46.

What is measured, from the nodes' own logs: when the control mode changed and why, from the moment
the link changed.  Ctrl-C or SIGTERM stops the nodes and leaves no result.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import signal
import socket
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "experiments/v6_link")]

import numpy as np  # noqa: E402
from batch import write_result  # noqa: E402
from two_nodes_udp import OVERLAYS, free_ports  # noqa: E402

from ofdm_message_link import node_options  # noqa: E402
from ofdm_message_link.burst_events import EventLogWriter, read_events  # noqa: E402
from ofdm_message_link.link import build_phy_profile, load_link_config  # noqa: E402
from ofdm_message_link.node_engine import (  # noqa: E402
    NodeSpec,
    ProcessNodeWorker,
    UdpDuplexFactory,
)

SEED = 20261226
GOOD = 15.0
CUT = -math.inf
SETTLED_S = 4.0  # both nodes are in "normal" by then
HEADER_BYTES = 8  # of a datagram of the UDP transport: burst, number, count
# What the control mode has to do (SPEC v6.1 section 8, L-B).
TO_LONG_S = 1.0
TO_NORMAL_S = 2.5  # 1 s of good reports, the first of them up to 0.2 s after the link is back
# Slowest first; thresholds of the simulated chain in 20 km/h fading, rounded up.
TABLE = {20: -1.0, 21: 0.0, 22: 1.5, 23: 3.0, 24: 5.5, 27: 8.0, 33: 13.0, 36: 16.0, 42: 22.0}

# Timetables: (seconds from the start, SNR 1->2, SNR 2->1), straight lines between the rows; two
# rows at one time are a step.  ``expect``: for each node the changes that must come, as
# (mode, no earlier than, no later than).
CASES: dict[str, dict] = {}


def _step(at: float, before: tuple, after: tuple) -> list[tuple]:
    return [(at, *before), (at, *after)]


def _add(name: str, table: list[tuple], expect: dict[int, list[tuple]], **more) -> None:
    CASES[name] = {"table": table, "expect": expect, "data": name.split("-")[-1], **more}


def _cut_and_back(modes: tuple[str, ...] = ("long", "normal")) -> list[tuple]:
    times = {"long": (4.0, 4.0 + TO_LONG_S), "normal": (8.0 + 1.0, 8.0 + TO_NORMAL_S)}
    return [(mode, *times[mode]) for mode in modes]


for _data in ("idle", "data"):
    _both = (GOOD, GOOD)
    _add(f"cut-1way-{_data}",
         [(0, *_both), *_step(4, _both, (CUT, GOOD)), *_step(8, (CUT, GOOD), _both), (12, *_both)],
         {1: _cut_and_back(), 2: _cut_and_back()})
    _add(f"cut-2way-{_data}",
         [(0, *_both), *_step(4, _both, (CUT, CUT)), *_step(8, (CUT, CUT), _both), (12, *_both)],
         {1: _cut_and_back(), 2: _cut_and_back()})
    # 1->2 falls 2 dB a second to -3 dB, where only the long opening gets through, and comes back:
    # under 3 dB at 10 s, over 6 dB at 20.5 s.  Node 2 is heard well throughout.
    _add(f"fade-{_data}",
         [(0, *_both), (4, *_both), (13, -3.0, GOOD), (16, -3.0, GOOD), (25, *_both), (27, *_both)],
         {1: [("long", 8.5, 10.0 + TO_LONG_S), ("normal", 20.0, 20.5 + TO_NORMAL_S)], 2: []})
    # Between the two limits there is no way back to normal, so no hopping.  One change to long
    # may come: the SNR of a single short preamble is off by 0.7 dB rms, and two reports in a
    # row below 3 dB are "weak" (seen in 1 of the first 4 runs).
    _add(f"between-{_data}",
         [(0, *_both), (4, *_both), (5, 4.5, 4.5), (15, 4.5, 4.5)], {1: [], 2: []}, may_weaken=True)
    _add(f"restart-{_data}",
         [(0, *_both), (13, *_both)],
         {1: [("long", 4.0, 7.0 + TO_LONG_S), ("normal", 7.0, 7.0 + 1.0 + TO_NORMAL_S)]},
         restart=(4.0, 7.0))
_add("fade-auto", CASES["fade-data"]["table"],
     {1: [("long", 6.0, 10.0 + TO_LONG_S), ("normal", 20.0, 27.0)], 2: []}, tail=3.0)


class Relay:
    """One direction: from ``listen`` to ``port``, with noise at ``snr(now)`` dB."""

    def __init__(self, listen: int, port: int, snr, seed: int) -> None:
        self._in = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._in.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 24)
        self._in.bind(("127.0.0.1", listen))
        self._in.settimeout(0.1)
        self._out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._to = ("127.0.0.1", port)
        self._snr = snr
        self._rng = np.random.default_rng(seed)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        burst, scale = b"", 0.0
        while not self._stop.is_set():
            try:
                packet = self._in.recv(1 << 16)
            except TimeoutError:
                continue
            samples = np.frombuffer(packet[HEADER_BYTES:], dtype=np.complex64)
            if packet[:4] != burst:  # one noise level for a whole burst
                burst, snr = packet[:4], self._snr(time.monotonic())
                power = float(np.mean(np.abs(samples[16:]) ** 2))
                scale = -1.0 if snr == CUT else math.sqrt(power / 10 ** (snr / 10) / 2)
            if scale < 0.0:
                continue
            noise = self._rng.normal(scale=scale, size=(samples.size, 2)) @ [1, 1j]
            noisy = (samples + noise).astype(np.complex64)
            self._out.sendto(packet[:HEADER_BYTES] + noisy.tobytes(), self._to)

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._in.close()
        self._out.close()


class Traffic:
    """40 packets a second into each node, and what comes out at the other."""

    def __init__(self, ingress: dict[int, int], egress: dict[int, int]) -> None:
        self.sent, self.got = {1: 0, 2: 0}, {1: 0, 2: 0}
        self._ingress = ingress
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._send, daemon=True)]
        self._outs = {}
        for node, port in egress.items():
            out = self._outs[node] = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            out.bind(("127.0.0.1", port))
            out.settimeout(0.1)
            self._threads.append(threading.Thread(target=self._take, args=(node,), daemon=True))
        for thread in self._threads:
            thread.start()

    def _send(self) -> None:
        rng = random.Random(SEED)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
            while not self._stop.wait(0.025):
                for node, port in self._ingress.items():
                    out.sendto(rng.randbytes(rng.randint(60, 200)), ("127.0.0.1", port))
                    self.sent[node] += 1

    def _take(self, node: int) -> None:
        while not self._stop.is_set():
            try:
                self._outs[node].recv(1 << 16)
                self.got[node] += 1
            except TimeoutError:
                pass

    def close(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join()
        for out in self._outs.values():
            out.close()


def snr_at(table: list[tuple], column: int, elapsed: float) -> float:
    previous = table[0]
    for row in table[1:]:
        if elapsed < row[0]:
            a, b = previous[column], row[column]
            if a == b or CUT in (a, b):
                return a
            return a + (b - a) * (elapsed - previous[0]) / (row[0] - previous[0])
        previous = row
    return previous[column]


def run(case: str, out: Path) -> bool:
    plan = CASES[case]
    started = time.perf_counter()
    config = load_link_config(str(ROOT / "configs/default.yaml"), [str(ROOT / o) for o in OVERLAYS])
    profile = build_phy_profile(config)
    in1, out1, air1, in2, out2, air2, relay1, relay2 = free_ports(8)
    begin = [math.inf]

    def snr(column: int):
        return lambda now: snr_at(plan["table"], column, max(0.0, now - begin[0]))

    failures: list[str] = []
    workers: dict[int, ProcessNodeWorker] = {}
    writers: list[EventLogWriter] = []
    stats: dict[int, dict] = {}
    auto = plan["data"] == "auto"
    with tempfile.TemporaryDirectory() as folder:
        table = Path(folder) / "table.yaml"
        rows = "".join(f"  {index}: {value}\n" for index, value in TABLE.items())
        table.write_text(f"snr_threshold_db:\n{rows}")
        ports = {1: (in1, out1, air1, relay1), 2: (in2, out2, air2, relay2)}

        def start(node: int, life: int) -> None:
            ingress, egress, listen, to = ports[node]
            writer = EventLogWriter(f"{folder}/{node}-{life}.events", node_id=node,
                                    sample_rate=profile.sample_rate)
            writers.append(writer)

            def listener(kind, value):
                if kind == "stats":
                    stats[node] = value
                elif kind == "failed":
                    failures.append(f"node {node}: {value}")
                writer.on_event(kind, value)

            spec = NodeSpec(
                node_id=node, peer_id=node_options.peer_id(node), mcs_index=24,
                control_mcs_index=config.la.robust_mcs, seed_range=node_options.SEED_RANGES[node],
                ingress_port=ingress, egress=("127.0.0.1", egress),
                la_spec="olla" if auto else "fixed", thresholds_path=str(table) if auto else None,
                la_log_path=f"{folder}/{node}-{life}.la", burst_events=True, v6_tx=True,
                robust_mcs=config.la.robust_mcs, robust_mcs_long=config.la.robust_mcs_long)
            worker = workers[node] = ProcessNodeWorker(replace(profile), spec, listener,
                                                       decode_workers=1)
            worker.start()
            worker.attach_from(UdpDuplexFactory(host="127.0.0.1", tx_port=to, rx_port=listen))

        def end(node: int) -> None:
            worker = workers.pop(node)
            try:
                worker.detach()
            finally:
                worker.stop()

        relays = [Relay(relay1, air2, snr(1), SEED), Relay(relay2, air1, snr(2), SEED + 1)]
        traffic = None
        try:
            for node in ports:
                start(node, 0)
            begin[0] = time.monotonic()
            if plan["data"] != "idle":
                traffic = Traffic({1: in1, 2: in2}, {1: out1, 2: out2})
            for at, act in ((plan.get("restart") or (None, None))[0], end), (
                    (plan.get("restart") or (None, None))[1], lambda node: start(node, 1)):
                if at is not None:
                    time.sleep(max(0.0, begin[0] + at - time.monotonic()))
                    act(2)
            last = plan["table"][-1][0] + plan.get("tail", 0.0)
            time.sleep(max(0.0, begin[0] + last - time.monotonic()))
            counters = {node: value["rx"] for node, value in stats.items()}
        finally:
            for node in list(workers):
                end(node)
            if traffic is not None:
                traffic.close()
            for item in (*relays, *writers):
                (item.close if isinstance(item, Relay) else item.stop)()
        logs = {node: _la_log(folder, node, begin[0]) for node in ports}
        bursts = {node: _bursts(folder, node) for node in ports}
    changes = {node: rows for node, (rows, _) in logs.items()}
    problems = failures + [
        f"node {node}: {problem}" for node in ports
        for problem in _judge(changes[node], plan["expect"].get(node), plan)]
    result = {
        "case": case, "seed": SEED, "timetable": [[str(v) if v == CUT else v for v in row]
                                                  for row in plan["table"]],
        "changes": changes,
        "reported_snr_db": {node: reports for node, (_, reports) in logs.items()},
        "bursts_received": bursts,
        "packets": None if traffic is None else {"sent": traffic.sent, "delivered": traffic.got},
        "long_samples_not_searched": {
            node: value["decoder"].long_rx_dropped_samples for node, value in counters.items()},
        "chunks_dropped_at_the_queue": {
            node: value["transport"]["chunks_dropped_overflow"]
            for node, value in counters.items() if value["transport"]},
        "problems": problems, "passed": not problems,
        "seconds": round(time.perf_counter() - started, 1),
    }
    write_result(out, case, result)
    print(json.dumps({key: result[key] for key in ("case", "changes", "packets", "problems")}))
    return result["passed"]


def _la_log(folder: str, node: int, begin: float) -> tuple[list[dict], list[tuple]]:
    """Changes of the node's control mode, and (time, SNR) of each report on how the peer
    hears it; seconds from the start of the timetable."""

    rows, reports = [], []
    for life in (0, 1):
        path = Path(folder) / f"{node}-{life}.la"
        if path.exists():
            for line in path.read_text().splitlines():
                record = json.loads(line)
                if record["event"] == "control_mode":
                    rows.append({"t": round(record["t"] - begin, 3), "life": life,
                                 "mode": record["mode"], "reason": record["reason"]})
                elif record["event"] == "feedback":
                    reports.append((round(record["t"] - begin, 3), record["snr_mean_db"]))
    return rows, reports


def _bursts(folder: str, node: int) -> dict[str, int]:
    """Bursts of the peer it decoded, by kind and rate."""

    counts: dict[str, int] = {}
    for path in sorted(Path(folder).glob(f"{node}-*.events")):
        for row in read_events(str(path)):
            if row["k"] == "burst" and row["kind"] in ("data", "control"):
                key = f"{row['kind']} mcs{row['mcs']}"
                counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _judge(changes: list[dict], expect: list[tuple] | None, plan: dict) -> list[str]:
    """Changes of mode after the start against what the case expects."""

    problems = []
    modes = [row for n, row in enumerate(changes) if n == 0 or any(
        row[key] != changes[n - 1][key] for key in ("mode", "life"))]
    settled = [row["t"] for row in modes if row["mode"] == "normal"]
    if not settled or settled[0] > SETTLED_S:
        problems.append("was not in normal after the start")
    if expect is None:  # the node that restarts: its second life starts long and leaves once
        second = [row for row in modes if row["life"] == 1]
        if [row["mode"] for row in second] != ["long", "normal"]:
            problems.append(f"changes after the restart: {[row['mode'] for row in second]}")
        elif second[1]["t"] > plan["restart"][1] + 1.0 + TO_NORMAL_S:
            problems.append(f"normal only at {second[1]['t']} s")
        return problems
    after = [row for row in modes if row["t"] > (settled[0] if settled else 0.0)]
    if plan.get("may_weaken") and [row["reason"] for row in after] == ["weak"]:
        return problems
    if [row["mode"] for row in after] != [mode for mode, *_ in expect]:
        return [*problems, f"changes {[(row['mode'], row['t']) for row in after]}, "
                           f"expected {[mode for mode, *_ in expect]}"]
    for row, (mode, earliest, latest) in zip(after, expect, strict=True):
        if not earliest <= row["t"] <= latest:
            problems.append(f"{mode} at {row['t']} s, not in {earliest}-{latest}")
    return problems


def report(folder: Path) -> None:
    print("| case | node 1: change at s (reason) | node 2 | packets 1->2 / 2->1 | passed |")
    print("|---|---|---|---|---|")
    for case in CASES:
        path = folder / f"{case}.json"
        if not path.exists():
            continue
        r = json.loads(path.read_text())
        cells = [", ".join(f"{row['mode']} {row['t']} ({row['reason']})" for row in rows)
                 for rows in r["changes"].values()]
        packets = "—"
        if r["packets"]:
            sent, got = r["packets"]["sent"], r["packets"]["delivered"]
            packets = f"{got['2']}/{sent['1']}, {got['1']}/{sent['2']}"
        print(f"| {case} | {cells[0]} | {cells[1]} | {packets} "
              f"| {'yes' if r['passed'] else 'NO: ' + '; '.join(r['problems'])} |")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", choices=CASES, metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    commands.add_parser("report").add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        print("\n".join(CASES))
    elif args.command == "run":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # through run()'s cleanup
        return 0 if run(args.case, args.out) else 1
    else:
        report(args.folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
