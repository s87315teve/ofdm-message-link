#!/usr/bin/env python3
"""Two node engines over localhost UDP, no radio: every packet both ways, byte for byte.

    two_nodes_udp.py list                        names of all cases, one per line
    two_nodes_udp.py run CASE --out DIR          one case -> DIR/CASE.json; exit 1 if it failed
    two_nodes_udp.py report DIR                  table of the cases found there

    taskset -c 13 python two_nodes_udp.py run mcs33 --out DIR

THIS STARTS NODES (two child processes a case, on ports the system picks).  Cases: ``mcsNN``
sends every packet at one rate; ``switch-12-33`` changes both nodes between the old and the new
format every --switch-s seconds while the packets keep coming.  At most --window packets are on
their way in each direction, so a case on one core is slow rather than lossy.  The samples travel
through a socket and a queue of 64 chunks at the receiver; with 48 packets on their way the slow
rates (8, 24) overran that queue now and then, 24 leave room.  With several --workers on few cores
the socket itself overran, so it asks the kernel for --buffer-mb; where net.core.rmem_max grants
less, fewer packets are on their way (the result has both numbers).  ``samples_way`` tells what
was lost there: a packet missing without it is the program's.
Ctrl-C or SIGTERM stops the nodes and leaves no result.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from batch import write_result  # noqa: E402

from ofdm_link.phy.mcs_table import mcs_entry, tx_entries  # noqa: E402
from ofdm_message_link import node_options  # noqa: E402
from ofdm_message_link.burst_events import EventLogWriter, read_events  # noqa: E402
from ofdm_message_link.link import build_phy_profile, load_link_config  # noqa: E402
from ofdm_message_link.node_engine import (  # noqa: E402
    NodeSpec,
    ProcessNodeWorker,
    UdpDuplexFactory,
)

SEED = 20261226
SWITCH = (12, 33)
CASES = [f"mcs{entry.index}" for entry in tx_entries(v6_tx=True)] + ["switch-12-33"]
OVERLAYS = [node_options.DEFAULT_NODE_OVERLAY, "configs/profiles/new_format_tx.yaml"]
STALL_S = 10.0
# At the slowest rate a packet on its way takes up to about 160 kB of the socket, as the kernel
# counts (4 workers on 4 cores, MCS 24: 24 packets filled 3.9 MB); twice that leaves room.
SOCKET_BYTES_PER_PACKET = 350_000


def payload(source: int, number: int) -> bytes:
    """Packet ``number`` of node ``source``: 60-900 bytes that depend on both."""

    rng = random.Random(SEED * 1_000_003 + source * 100_000_007 + number)
    return number.to_bytes(4, "big") + rng.randbytes(rng.randint(56, 896))


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    for item in sockets:
        item.bind(("127.0.0.1", 0))
    ports = [item.getsockname()[1] for item in sockets]
    for item in sockets:
        item.close()
    return ports


def granted_buffer(wanted: int) -> int:
    """The kernel's grant to a socket that asks for ``wanted`` bytes, as it counts: twice that."""

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, wanted)
        return probe.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)


def packets_that_fit(window: int, granted: int) -> int:
    return max(2, min(window, granted // SOCKET_BYTES_PER_PACKET))


class Direction:
    """Packets from ``source`` into its ingress, and what comes out at the other node."""

    def __init__(self, source: int, ingress: int, egress: int, packets: int, window: int) -> None:
        self.source, self.packets, self.window = source, packets, window
        self.sent = 0
        self.good: set[int] = set()
        self.wrong = self.duplicates = self.out_of_order = 0
        self.last = -1
        self.stalled = False
        self._ingress = ("127.0.0.1", ingress)
        self._in = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._out.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
        self._out.bind(("127.0.0.1", egress))
        self._out.settimeout(0.02)

    def step(self) -> bool:
        """Take what has arrived and fill the window; False once every packet is there."""

        try:
            while True:
                data = self._out.recvfrom(65536)[0]
                number = int.from_bytes(data[:4], "big")
                if number >= self.packets or data != payload(self.source, number):
                    self.wrong += 1
                    continue
                self.duplicates += number in self.good
                self.out_of_order += number < self.last
                self.last = max(self.last, number)
                self.good.add(number)
                if self.sent - len(self.good) < self.window // 2:
                    break
        except TimeoutError:
            pass
        while self.sent < self.packets and self.sent - len(self.good) < self.window:
            self._in.sendto(payload(self.source, self.sent), self._ingress)
            self.sent += 1
        return len(self.good) < self.packets

    def run(self) -> None:
        progress, since = -1, time.monotonic()
        while self.step():
            if len(self.good) != progress:
                progress, since = len(self.good), time.monotonic()
            elif time.monotonic() - since > STALL_S:  # packets are missing for good
                self.stalled = True
                return

    def close(self) -> None:
        self._in.close()
        self._out.close()

    def result(self) -> dict:
        return {"sent": self.sent, "delivered": len(self.good), "wrong_content": self.wrong,
                "duplicates": self.duplicates, "out_of_order": self.out_of_order,
                "stalled": self.stalled}


def run(case: str, out: Path, packets: int, window: int, switch_s: float, decode_workers: int = 1,
        buffer_bytes: int = 16 << 20) -> bool:
    started = time.perf_counter()
    granted = granted_buffer(buffer_bytes)
    asked, window = window, packets_that_fit(window, granted)
    if window < asked:
        print(f"the kernel grants {granted} bytes of socket buffer: {window} packets on their way, "
              f"not {asked}", file=sys.stderr, flush=True)
    rates = SWITCH if case.startswith("switch") else (int(case[3:]),)
    config = load_link_config(str(ROOT / "configs/default.yaml"), [str(ROOT / o) for o in OVERLAYS])
    profile = build_phy_profile(config)
    in1, out1, air1, in2, out2, air2 = free_ports(6)
    ports = {1: (in1, out1, air1, air2), 2: (in2, out2, air2, air1)}
    directions = [Direction(1, in1, out2, packets, window),
                  Direction(2, in2, out1, packets, window)]
    stats: dict[int, dict] = {}
    failures: list[str] = []
    workers: dict[int, ProcessNodeWorker] = {}
    writers: dict[int, EventLogWriter] = {}
    switches = 0
    with tempfile.TemporaryDirectory() as folder:
        try:
            for node, (ingress, egress, *_rest) in ports.items():
                writers[node] = EventLogWriter(f"{folder}/{node}.jsonl", node_id=node,
                                               sample_rate=profile.sample_rate)

                def listener(kind, value, node=node):
                    if kind == "stats":
                        stats[node] = value
                    elif kind == "failed":
                        failures.append(f"node {node}: {value}")
                    writers[node].on_event(kind, value)

                spec = NodeSpec(node_id=node, peer_id=node_options.peer_id(node),
                                mcs_index=rates[0], control_mcs_index=8,
                                seed_range=node_options.SEED_RANGES[node], ingress_port=ingress,
                                egress=("127.0.0.1", egress), la_spec="fixed", burst_events=True,
                                v6_tx=profile.v6_tx, robust_mcs=config.la.robust_mcs)
                workers[node] = ProcessNodeWorker(profile, spec, listener,
                                                  decode_workers=decode_workers)
                workers[node].start()
            for node, (_, _, listen, peer) in ports.items():
                workers[node].attach_from(
                    UdpDuplexFactory(host="127.0.0.1", tx_port=peer, rx_port=listen,
                                     receive_buffer_bytes=buffer_bytes))
            threads = [threading.Thread(target=d.run, daemon=True) for d in directions]
            for thread in threads:
                thread.start()
            turn = time.monotonic() + switch_s
            while any(thread.is_alive() for thread in threads):
                time.sleep(0.05)
                if len(rates) > 1 and time.monotonic() >= turn:
                    switches += 1
                    for worker in workers.values():
                        worker.select_mcs_entry(mcs_entry(rates[switches % len(rates)]))
                    turn = time.monotonic() + switch_s
            time.sleep(1.2)  # the last counters
            failed = list(failures)
            counters = {node: stats[node]["rx"] for node in ports}
            sinks = {node: stats[node]["tx"]["transport"] for node in ports}
        finally:
            for worker in workers.values():
                try:
                    worker.detach()
                finally:
                    worker.stop()
            for writer in writers.values():
                writer.stop()
            for direction in directions:
                direction.close()
        bursts: dict[str, int] = {}
        for node in ports:
            for row in read_events(f"{folder}/{node}.jsonl"):
                if row["k"] == "burst" and row["kind"] == "data":
                    key = f"mcs{row['mcs']}"
                    bursts[key] = bursts.get(key, 0) + 1
    result = {
        "case": case, "packets_each_way": packets, "seed": SEED, "switches": switches,
        "decode_workers": decode_workers, "window": window, "socket_buffer_granted": granted,
        "directions": {f"{d.source}->{3 - d.source}": d.result() for d in directions},
        "data_bursts": dict(sorted(bursts.items())),
        "payload_check_failures": sum(c["decoder"].crc_failures for c in counters.values()),
        "sequence_gaps": sum(c["receiver"].sequence_gaps for c in counters.values()),
        # What the samples' own way lost: datagrams the kernel dropped at a full socket
        # (sent - received), whole chunks at a full queue.  Such a packet is not the PHY's.
        "samples_way": {f"{node}->{3 - node}": {
            "datagrams_sent": sinks[node]["datagrams_sent"],
            **{key: counters[3 - node]["transport"][key] for key in
               ("datagrams_received", "bursts_incomplete", "chunks_dropped_overflow")},
        } for node in ports},
        "engine_failures": failed,
        "seconds": round(time.perf_counter() - started, 1),
    }
    result["passed"] = (
        all(d.sent == len(d.good) == packets and not d.wrong and not d.duplicates
            for d in directions)
        and not result["payload_check_failures"] and not failed
        and set(result["data_bursts"]) == {f"mcs{rate}" for rate in rates}
    )
    write_result(out, case, result)
    print(json.dumps(result))
    return result["passed"]


def report(folder: Path) -> None:
    print("| case | delivered 1->2 / 2->1 of | wrong | check failures "
          "| chunks dropped at the queue | datagrams sent - received | data bursts | switches "
          "| passed |")
    print("|---|---|---:|---:|---|---|---|---:|---|")
    for case in CASES:
        path = folder / f"{case}.json"
        if path.exists():
            r = json.loads(path.read_text())
            ways, samples = (list(r[key].values()) for key in ("directions", "samples_way"))
            missing = [w["datagrams_sent"] - w["datagrams_received"] for w in samples]
            print(f"| {case} | {ways[0]['delivered']} / {ways[1]['delivered']} of "
                  f"{r['packets_each_way']} | {sum(w['wrong_content'] for w in ways)} "
                  f"| {r['payload_check_failures']} "
                  f"| {' / '.join(str(w['chunks_dropped_overflow']) for w in samples)} "
                  f"| {' / '.join(map(str, missing))} "
                  f"| {r['data_bursts']} | {r['switches']} "
                  f"| {'yes' if r['passed'] else 'NO'} |")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", choices=CASES, metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--packets", type=int, default=10_000)
    one.add_argument("--window", type=int, default=24)
    one.add_argument("--workers", type=int, default=1, help="decode workers of each node")
    one.add_argument("--buffer-mb", type=int, default=16, help="receive buffer asked of the kernel")
    one.add_argument("--switch-s", type=float, default=0.5)
    table = commands.add_parser("report")
    table.add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        print("\n".join(CASES))
    elif args.command == "run":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # through run()'s cleanup
        return 0 if run(args.case, args.out, args.packets, args.window, args.switch_s, args.workers,
                        args.buffer_mb << 20) else 1
    else:
        report(args.folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
