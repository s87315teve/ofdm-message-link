#!/usr/bin/env python3
"""Gate R over UDP: what does sending lost blocks again (link.retx) save, and what does it cost?

    gate_r_udp.py list                      names of all cases, one per line
    gate_r_udp.py run CASE --out DIR        one case (25 s) -> DIR/CASE.json; exit 1 if it failed
    gate_r_udp.py report DIR                tables of the cases found there

    taskset -c 0-1 python gate_r_udp.py run bursts-arq --out DIR

THIS STARTS NODES (two child processes a case, on ports the system picks); no radio.  The
samples go through a relay in this program that brings every burst 20 ms later, as the TX lead
of a USRP does, and spoils some.  Every case runs with ``link.retx.mode`` ``arq`` and ``off``:

    clean     nothing is lost
    blocks    35 % of the bursts have a stretch of 15 % of their samples replaced by noise
    bursts    20 % of the bursts are lost, either way
    outage    nothing gets through for 60 ms of every 400 ms, either way
    status    nothing at all gets from node 2 to node 1; 15 % of the bursts are lost the other way
    stall     15 % lost; twice, what node 2 sends within one second arrives only at the end of it
    restart1  15 % lost; node 1, which sends most, is gone from 6 s to 9 s
    restart2  15 % lost; the same with node 2
    alone     15 % lost; only node 1 has link.retx
    slow      nothing is lost on the way, 40 s; for 25 of them node 2 takes 4.5 times as long as
              it should for every burst it receives: with ``off`` it just keeps up
    overload  the same with 6.5 times: with ``off`` it does not keep up either

Traffic, both kinds at once, MCS 33: node 1 sends 80 reliable packets a second of 60-900 bytes
and 40 ordinary ones; node 2 40 and 20 (none in ``status``).  With ``off`` the node takes them
all for ordinary.

A case passes if every packet arrives unchanged and at most once, traffic goes on to the end, and
with ``arq`` the reliable packets come in order unless one came after the 150 ms wait, nothing is
kept 1.5 s after the last packet, and what was kept meanwhile stayed within the limits.
"""

from __future__ import annotations

import argparse
import bisect
import itertools
import json
import os
import queue
import random
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "experiments/v6_link")]

import numpy as np  # noqa: E402
from batch import write_result  # noqa: E402
from two_nodes_udp import OVERLAYS, free_ports  # noqa: E402

from ofdm_link.config import RetxConfig  # noqa: E402
from ofdm_message_link import node_options  # noqa: E402
from ofdm_message_link.burst_events import EventLogWriter, read_events  # noqa: E402
from ofdm_message_link.link import build_phy_profile, load_link_config  # noqa: E402
from ofdm_message_link.node_engine import (  # noqa: E402
    NodeSpec,
    ProcessNodeWorker,
    UdpDuplexFactory,
)

SEED = 20261226
MCS = 33
LEAD_S = 0.020
RUN_S = 15.0
QUIET_S = 1.5
RESTART = (6.0, 9.0)
SLOW = {"slow": 4.5, "overload": 6.5}
SLOW_RUN_S = 40.0
SLOW_S = (5.0, 30.0)
AFTER_RESTART_S = 1.0  # packets are counted again from here on
HEADER = struct.Struct(">IHH")  # of a datagram of the UDP transport: burst, number, count
SILENCE = np.zeros(1000, np.complex64).tobytes()
PACKET = struct.Struct("!BBI")  # source, reliable, number
RATES = {1: {1: 80, 0: 40}, 2: {1: 40, 0: 20}}  # node -> reliable? -> packets a second
CASES = [f"{fault}-{mode}" for fault in (
    "clean", "blocks", "bursts", "outage", "status", "stall", "restart1", "restart2", "alone",
    "slow", "overload",
) for mode in ("arq", "off")]
# What a RetxNode may keep (docs/01): bursts at the sender, numbers and packets at the receiver.
LIMITS = {"buffered_bursts": 256, "known_bursts": 512, "held_packets": 2048}


def content(source: int, reliable: int, number: int) -> bytes:
    rng = random.Random(SEED * 1_000_003 + source * 200_000_007 + reliable * 100_000_007 + number)
    return PACKET.pack(source, reliable, number) + rng.randbytes(rng.randint(54, 894))


@dataclass(frozen=True)
class SlowReceiver(UdpDuplexFactory):
    """The receive thread also sleeps, ``factor`` times what a burst costs it, from ``between[0]``
    to ``between[1]`` (monotonic).  So the bursts queue as they would on a computer too slow, the
    same in every run and whatever else this one does."""

    factor: float = 0.0
    between: tuple[float, float] = (0.0, 0.0)

    def __call__(self):
        endpoint = super().__call__()
        source = endpoint.source
        recv = source.recv

        def slow(timeout: float):
            chunk = recv(timeout)
            idle = chunk is None or not chunk.any()
            if not idle and self.between[0] <= time.monotonic() < self.between[1]:
                # Measured: 1.0-1.1 ms for a control burst, 1.4 and 1.6 for 480 and 900 bytes.
                time.sleep(self.factor * (1e-3 + 0.42 * chunk.size / 5e6))
            return chunk

        source.recv = slow
        return endpoint


class Relay:
    """One direction: whole bursts from ``listen`` to ``port``, ``LEAD_S`` later, or not."""

    def __init__(self, listen: int, port: int, source: int, fault: str, begin: list[float]) -> None:
        self._in = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._in.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 24)
        self._in.bind(("127.0.0.1", listen))
        self._in.settimeout(0.1)
        self._out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._to = ("127.0.0.1", port)
        self._source, self._fault, self._begin = source, fault, begin
        self._rng = np.random.default_rng(SEED + source)
        self._waiting: queue.SimpleQueue = queue.SimpleQueue()
        self._stop = threading.Event()
        self.bursts = self.lost = self.damaged = 0
        self._threads = [threading.Thread(target=target, daemon=True)
                         for target in (self._take, self._pass_on)]
        for thread in self._threads:
            thread.start()

    def _take(self) -> None:
        parts: list[bytes] = []
        while not self._stop.is_set():
            try:
                packet = self._in.recv(1 << 16)
            except TimeoutError:
                continue
            _, index, count = HEADER.unpack_from(packet)
            parts = [*parts, packet] if index else [packet]
            if len(parts) == count == index + 1:
                self._burst(parts, time.monotonic())

    def _burst(self, parts: list[bytes], now: float) -> None:
        elapsed, chance = now - self._begin[0], self._rng.random()
        self.bursts += 1
        due = now + LEAD_S
        fault = self._fault
        lost = {
            "bursts": chance < 0.20,
            "outage": elapsed % 0.4 < 0.06,
            "status": self._source == 2 or chance < 0.15,
            "stall": chance < 0.15, "restart1": chance < 0.15, "restart2": chance < 0.15,
            "alone": chance < 0.15,
        }.get(fault, False)
        if lost:
            self.lost += 1
            return
        if fault == "blocks" and chance < 0.35:
            self.damaged += 1
            parts = self._damage(parts)
        if fault == "stall" and self._source == 2 and int(elapsed) in (4, 10):
            due += int(elapsed) + 1 - elapsed
        number = HEADER.unpack_from(parts[0])[0]
        # Silence after it, as from a radio; the detector looks a little ahead.
        self._waiting.put((due, [*parts, HEADER.pack(number | 1 << 31, 0, 1) + SILENCE]))

    def _damage(self, parts: list[bytes]) -> list[bytes]:
        samples = [np.frombuffer(part[HEADER.size:], np.complex64).copy() for part in parts]
        whole = np.concatenate(samples)
        length = int(0.15 * whole.size)
        start = int(self._rng.integers(0, whole.size - length))
        noise = self._rng.normal(size=(length, 2)) @ [1, 1j]
        whole[start:start + length] = noise * np.sqrt(np.mean(np.abs(whole) ** 2) / 2)
        cuts = np.cumsum([part.size for part in samples])[:-1]
        return [old[:HEADER.size] + new.tobytes()
                for old, new in zip(parts, np.split(whole, cuts), strict=True)]

    def _pass_on(self) -> None:
        while not self._stop.is_set():
            try:
                due, parts = self._waiting.get(timeout=0.1)
            except queue.Empty:
                continue
            time.sleep(max(0.0, due - time.monotonic()))
            for part in parts:
                self._out.sendto(part, self._to)

    def close(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join()
        self._in.close()
        self._out.close()


class Traffic:
    """Packets into both nodes at a steady rate, and when each came out at the other."""

    def __init__(self, inputs: dict[tuple[int, int], int], egress: dict[int, int],
                 sources: tuple[int, ...]) -> None:
        self.sent: dict[tuple[int, int], list[float]] = {
            (source, reliable): [] for source in sources for reliable in (1, 0)}
        self.got: dict[tuple[int, int], list[tuple[int, float]]] = {key: [] for key in self.sent}
        self.wrong = 0
        self._inputs = inputs
        self._sending, self._stop = threading.Event(), threading.Event()
        self._sending.set()
        self._threads = [threading.Thread(target=self._send, args=(key,), daemon=True)
                         for key in self.sent]
        self._outs = {}
        for node, port in egress.items():
            out = self._outs[node] = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            out.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
            out.bind(("127.0.0.1", port))
            out.settimeout(0.1)
            self._threads.append(threading.Thread(target=self._take, args=(node,), daemon=True))
        for thread in self._threads:
            thread.start()

    def _send(self, key: tuple[int, int]) -> None:
        rng = random.Random(f"{SEED} {key}")
        due = time.monotonic()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
            while self._sending.is_set():
                due += rng.expovariate(RATES[key[0]][key[1]])
                time.sleep(max(0.0, due - time.monotonic()))
                packet = content(*key, len(self.sent[key]))
                self.sent[key].append(time.monotonic())
                out.sendto(packet, ("127.0.0.1", self._inputs[key]))

    def _take(self, node: int) -> None:
        while not self._stop.is_set():
            try:
                packet = self._outs[node].recv(1 << 16)
            except TimeoutError:
                continue
            now = time.monotonic()
            source, reliable, number = PACKET.unpack_from(packet)
            if source == node or packet != content(source, reliable, number):
                self.wrong += 1
            else:
                self.got[source, reliable].append((number, now))

    def stop_sending(self) -> None:
        self._sending.clear()

    def close(self) -> None:
        self._sending.clear()
        self._stop.set()
        for thread in self._threads:
            thread.join()
        for out in self._outs.values():
            out.close()


def run(case: str, out: Path) -> bool:
    fault, mode = case.split("-")
    run_s = SLOW_RUN_S if fault in SLOW else RUN_S
    modes = {1: mode, 2: "off" if fault == "alone" else mode}
    started = time.perf_counter()
    config = load_link_config(str(ROOT / "configs/default.yaml"), [str(ROOT / o) for o in OVERLAYS])
    profile = build_phy_profile(config)
    in1, rel1, out1, air1, in2, rel2, out2, air2, relay1, relay2 = free_ports(10)
    ports = {1: (in1, rel1, out1, air1, relay1), 2: (in2, rel2, out2, air2, relay2)}
    begin = [time.monotonic()]
    failures: list[str] = []
    workers: dict[int, ProcessNodeWorker] = {}
    writers: list[EventLogWriter] = []
    stats: dict[int, list[dict]] = {1: [], 2: []}
    slow = tuple(begin[0] + 3.0 + at for at in SLOW_S)  # about SLOW_S from the first packet
    with tempfile.TemporaryDirectory() as folder:

        def start(node: int, life: int) -> None:
            ingress, reliable, egress, listen, to = ports[node]
            writer = EventLogWriter(f"{folder}/{node}-{life}.events", node_id=node,
                                    sample_rate=profile.sample_rate)
            writers.append(writer)

            def listener(kind, value):
                if kind == "stats":
                    stats[node].append({"life": life, **value})
                elif kind == "failed":
                    failures.append(f"node {node}: {value}")
                writer.on_event(kind, value)

            spec = NodeSpec(
                node_id=node, peer_id=node_options.peer_id(node), mcs_index=MCS,
                control_mcs_index=config.la.robust_mcs, seed_range=node_options.SEED_RANGES[node],
                ingress_port=ingress, reliable_ingress_port=reliable,
                egress=("127.0.0.1", egress), la_spec="fixed", burst_events=True, v6_tx=True,
                robust_mcs=config.la.robust_mcs, robust_mcs_long=config.la.robust_mcs_long,
                retx=RetxConfig(mode=modes[node]))
            worker = workers[node] = ProcessNodeWorker(replace(profile), spec, listener,
                                                       decode_workers=1)
            worker.start()
            factory = UdpDuplexFactory(host="127.0.0.1", tx_port=to, rx_port=listen)
            if fault in SLOW and node == 2:
                factory = SlowReceiver(host="127.0.0.1", tx_port=to, rx_port=listen,
                                       factor=SLOW[fault], between=slow)
            worker.attach_from(factory)

        def end(node: int) -> None:
            worker = workers.pop(node)
            try:
                worker.detach()
            finally:
                worker.stop()

        relays = {1: Relay(relay1, air2, 1, fault, begin), 2: Relay(relay2, air1, 2, fault, begin)}
        traffic = None
        try:
            for node in ports:
                start(node, 0)
            time.sleep(1.0)
            begin[0] = time.monotonic()
            traffic = Traffic(
                {(node, kind): ports[node][1 if kind and modes[node] == "arq" else 0]
                 for node in ports for kind in (0, 1)},
                {node: ports[node][2] for node in ports}, (1,) if fault == "status" else (1, 2))
            if fault.startswith("restart"):
                node = int(fault[-1])
                for at, act in zip(RESTART, (end, lambda node: start(node, 1)), strict=True):
                    time.sleep(max(0.0, begin[0] + at - time.monotonic()))
                    act(node)
            time.sleep(max(0.0, begin[0] + run_s - time.monotonic()))
            traffic.stop_sending()
            time.sleep(QUIET_S)
        finally:
            for node in list(workers):
                end(node)
            if traffic is not None:
                traffic.close()
            for relay in relays.values():
                relay.close()
            for writer in writers:
                writer.stop()
        events = {(node, life): read_events(str(path)) for node in ports for life in (0, 1)
                  if (path := Path(folder) / f"{node}-{life}.events").exists()}
    result = {
        "case": case, "seed": SEED, "seconds_of_traffic": run_s,
        "relay": {f"{node}->{3 - node}": {
            "bursts": relay.bursts, "lost": relay.lost, "damaged": relay.damaged}
            for node, relay in relays.items()},
        "directions": {}, "air": {}, "retx": {}, "wrong_content": traffic.wrong,
    }
    problems = list(failures) + ([f"{traffic.wrong} packets changed"] if traffic.wrong else [])
    for (source, reliable), sent in traffic.sent.items():
        name = f"{source}->{3 - source} {'reliable' if reliable else 'ordinary'}"
        first = None
        both = set(modes.values()) == {"arq"}
        if both and reliable and not fault.startswith("restart"):
            first = {seq + i for row in events[3 - source, 0]
                     if row["k"] == "burst" and row.get("try") == 1
                     for seq, count in row.get("rel", ()) for i in range(count)}
        numbers = _direction(sent, traffic.got[source, reliable], begin[0], first,
                             fault.startswith("restart"))
        result["directions"][name] = numbers
        # A receiver that starts again cannot know what its first life has delivered.
        if numbers["duplicates"] and not (fault == "restart2" and source == 1 and reliable):
            problems.append(f"{name}: {numbers['duplicates']} delivered twice")
        if numbers["last_delivered_before_end_s"] > 1.0:
            problems.append(f"{name}: stopped {numbers['last_delivered_before_end_s']} s early")
        if reliable and both and numbers["out_of_order"]:
            late = sum(row["retx"]["rx"].get("late_packets", 0) for row in _last(stats[3 - source]))
            if numbers["out_of_order"] > late:
                problems.append(f"{name}: {numbers['out_of_order']} out of order, {late} late")
        if first is not None:
            numbers["again"] = _again(sent, dict(traffic.got[source, reliable]), first,
                                      [row for row in events[source, 0] if row["k"] == "sent"])
    for node in ports:
        rows = [row for (owner, _), rows in events.items() if owner == node for row in rows
                if row["k"] == "sent"]
        result["air"][str(node)] = _air(rows, profile)
        if modes[node] == "off":
            if any("retx" in row for row in stats[node]):
                problems.append(f"node {node} has retransmission counters")
            continue
        last = _last(stats[node])
        result["retx"][str(node)] = {side: {
            key: round(sum(row["retx"][side].get(key, 0) for row in last), 4)
            for key in sorted(set().union(*(row["retx"][side] for row in last)))}
            for side in ("tx", "rx")}
        result["retx"][str(node)]["last_repeat_s"] = max(
            (round(row["mono"] - begin[0], 2) for row in rows if row["try"] > 1), default=None)
        most = {key: max(row["retx"][side].get(key, 0) for row in stats[node]
                         for side in ("tx", "rx")) for key in LIMITS}
        result["retx"][str(node)]["most_kept"] = most
        problems += [f"node {node} kept {most[key]} {key}"
                     for key, limit in LIMITS.items() if most[key] > limit]
        kept = {**last[-1]["retx"]["tx"], **last[-1]["retx"]["rx"]}
        problems += [f"node {node} still has {kept[key]} {key} at the end"
                     for key in ("buffered_bursts", "in_flight", "held_packets") if kept[key]]
    if fault in SLOW:
        result["slow"] = _slowed(traffic, slow, begin[0],
                                 [row for row in events[1, 0] if row["k"] == "sent"], profile)
        if result["slow"]["normal_again_after_s"] > 1.0:
            problems.append("not normal 1 s after the slow time")
    result |= {"problems": problems, "passed": not problems,
               "seconds": round(time.perf_counter() - started, 1)}
    write_result(out, case, result)
    print(json.dumps({key: result[key] for key in ("case", "directions", "problems")}))
    return result["passed"]


def _last(rows: list[dict]) -> list[dict]:
    """The last counters of each life."""

    return [list(group)[-1] for _, group in itertools.groupby(rows, lambda row: row["life"])]


def _spread(delays: list[float]) -> dict | None:
    if not delays:
        return None
    ms = np.asarray(delays) * 1e3
    return {"n": len(delays), **{name: round(float(value), 1) for name, value in zip(
        ("p50", "p95", "p99", "max"), (*np.percentile(ms, (50, 95, 99)), ms.max()), strict=True)}}


def _direction(sent: list[float], got: list[tuple[int, float]], begin: float,
               first: set[int] | None, restart: bool) -> dict:
    """``first``: the packets whose first transmission was decoded, when that is known."""

    away = (begin + RESTART[0] - 0.3, begin + RESTART[1] + AFTER_RESTART_S)
    counted = [n for n, at in enumerate(sent) if not (restart and away[0] < at < away[1])]
    times: dict[int, float] = {}
    for number, at in got:
        times.setdefault(number, at)
    arrived = [n for n in counted if n in times]
    order = [number for number, _ in got]
    tops = list(itertools.accumulate(order, max))
    result = {
        "sent": len(counted), "delivered": len(arrived),
        "lost_pct": round(100 * (1 - len(arrived) / len(counted)), 2),
        "duplicates": len(got) - len(times),
        "out_of_order": sum(n < top for n, top in zip(order[1:], tops, strict=False)),
        "last_delivered_before_end_s": round(sent[-1] - max(times.values(), default=0.0), 2),
        "delay_ms": _spread([times[n] - sent[n] for n in arrived]),
    }
    if first is not None:
        result |= {
            "lost_first_pct": round(100 * (1 - len(first & set(counted)) / len(counted)), 2),
            "delay_first_ms": _spread([times[n] - sent[n] for n in arrived if n in first]),
            "delay_again_ms": _spread([times[n] - sent[n] for n in arrived if n not in first]),
        }
    if restart:
        after = bisect.bisect_left(sent, begin + RESTART[1])
        back = [at for number, at in got if number >= after]
        result["first_delivered_after_restart_s"] = (
            round(min(back) - begin - RESTART[1], 2) if back else None)
    return result


def _slowed(traffic: Traffic, slow: tuple[float, float], begin: float, rows: list[dict],
            profile) -> dict:
    """What node 1 sent while node 2 was slow, and when things were normal again: the last
    ordinary packet lost, or later than 60 ms."""

    result: dict = {"from_s": round(slow[0] - begin, 2), "to_s": round(slow[1] - begin, 2)}
    for name, reliable in (("ordinary", 0), ("reliable", 1)):
        sent, got = traffic.sent[1, reliable], dict(traffic.got[1, reliable])
        during = [n for n, at in enumerate(sent) if slow[0] <= at < slow[1]]
        result[name] = {
            "sent": len(during), "lost": sum(n not in got for n in during),
            "lost_pct": round(100 * sum(n not in got for n in during) / len(during), 2),
            "lost_by_5_s": [sum(int((sent[n] - slow[0]) // 5) == part for n in during
                                if n not in got) for part in range(5)],
            "delay_ms": _spread([got[n] - sent[n] for n in during if n in got])}
        if not reliable:
            bad = [at for n, at in enumerate(sent)
                   if at >= slow[1] and (n not in got or got[n] - at > 0.060)]
            result["normal_again_after_s"] = round(max(bad, default=slow[1]) - slow[1], 2)
    # Blocks are not in the events; nearly every burst here has one reliable block at most.
    first, again, control = [0] * 8, [0] * 8, [0] * 8
    for row in rows:
        part = int((row["mono"] - slow[0]) // 5)
        if row.get("rel") and 0 <= part < 8:
            first[part] += 1
        elif (row.get("try") or 1) > 1 and 0 <= part < 8:
            again[part] += 1
        elif row["control_only"] and 0 <= part < 8:
            control[part] += 1
    result["node_1_sent"] = _air([row for row in rows if slow[0] <= row["mono"] < slow[1]],
                                 profile)
    result["bursts_by_5_s"] = {"first": first, "again": again, "control": control}
    return result


def _again(sent: list[float], got: dict[int, float], first: set[int], rows: list[dict]) -> dict:
    """Where the time went, ms: from a burst's first sending to its last, and of the packet
    delivered after the longest delay.  The node starts with the traffic, so a packet's number
    is its reliable sequence."""

    sendings: dict[int, list[float]] = {}  # by burst number: the newest of that number
    bursts, of_packet = [], {}
    for row in rows:
        if row["bid"] is None:
            continue
        if row["try"] > 1:
            if row["orig_bid"] in sendings:
                sendings[row["orig_bid"]].append(row["mono"])
            continue
        sendings[row["bid"]] = [row["mono"]]
        bursts.append(sendings[row["bid"]])
        for sequence, count in row["rel"]:
            of_packet.update(dict.fromkeys(range(sequence, sequence + count), bursts[-1]))
    result = {"first_to_last_sending_ms": _spread([at[-1] - at[0] for at in bursts if at[1:]])}
    delays = {n: got[n] - sent[n] for n in got if n not in first and n in of_packet}
    if delays:
        n = max(delays, key=delays.get)
        steps = (sent[n], *of_packet[n], got[n])
        result["longest"] = [round(1e3 * (b - a), 1) for a, b in itertools.pairwise(steps)]
    return result


def _air(rows: list[dict], profile) -> dict:
    """Air time by what the bursts were; ``status``: control bursts with a STATUS in them."""

    kinds = {"data": 0, "control": 0, "status": 0, "again": 0}
    bursts = dict.fromkeys(kinds, 0)
    for row in rows:
        kind = "again" if (row.get("try") or 1) > 1 else (
            "data" if not row["control_only"] else "status" if row.get("status") else "control")
        kinds[kind] += row["sample_count"]
        bursts[kind] += 1
    return {kind: {"bursts": bursts[kind], "ms": round(1e3 * n / profile.sample_rate, 1)}
            for kind, n in kinds.items()}


def report(folder: Path) -> None:
    found = {case: json.loads(path.read_text()) for case in CASES
             if (path := folder / f"{case}.json").exists()}

    def spread(value: dict | None) -> str:
        if value is None:
            return "—"
        return f"{value['p50']:.0f} / {value['p95']:.0f} / {value['max']:.0f}"

    print("Reliable packets with arq; delays are median / 95 % / longest, ms\n")
    print("| case | way | sent | first try lost % | lost % | off: lost % | delay, first try "
          "| delay, sent again | twice | passed |")
    print("|---|---|---:|---:|---:|---:|---|---|---:|---|")
    for case, r in found.items():
        if not case.endswith("-arq"):
            continue
        other = found.get(case.replace("-arq", "-off"), {"directions": {}})["directions"]
        for name, d in r["directions"].items():
            if name.endswith("reliable"):
                first = d.get("delay_first_ms", d["delay_ms"])
                print(f"| {case[:-4]} | {name[:4]} | {d['sent']} | {d.get('lost_first_pct', '—')} "
                      f"| {d['lost_pct']} | {other.get(name, {}).get('lost_pct', '—')} "
                      f"| {spread(first)} | {spread(d.get('delay_again_ms'))} | {d['duplicates']} "
                      f"| {'yes' if r['passed'] else 'NO: ' + '; '.join(r['problems'])} |")
    print("\nFrom a burst's first sending to its last (median / 95 % / longest, ms), and of the "
          "packet with the longest delay: until its first sending, between the sendings, until it "
          "came out\n")
    print("| case | way | first to last sending | the longest delay, step by step |")
    print("|---|---|---|---|")
    for case, r in found.items():
        for name, d in r["directions"].items():
            if "again" in d and d["again"]["first_to_last_sending_ms"]:
                print(f"| {case[:-4]} | {name[:4]} | "
                      f"{spread(d['again']['first_to_last_sending_ms'])} "
                      f"| {' + '.join(map(str, d['again'].get('longest', ())))} |")
    if any("slow" in r for r in found.values()):
        print("\nWhile node 2 was slow, 1->2 (delays: median / 95 % / longest, ms); sent again: "
              "bursts in each 5 s from the start of it, of the reliable ones in the same time\n")
        print("| case | ordinary: lost % | delay | reliable: lost % | delay | sent again "
              "| normal again after, s | passed |")
        print("|---|---:|---|---:|---|---|---:|---|")
        for case, r in found.items():
            if "slow" in r:
                d = r["slow"]
                bursts = d["bursts_by_5_s"]
                again = ", ".join(f"{a}/{f}" for a, f in zip(bursts["again"], bursts["first"],
                                                            strict=True))
                print(f"| {case} | {d['ordinary']['lost_pct']} "
                      f"| {spread(d['ordinary']['delay_ms'])} | {d['reliable']['lost_pct']} "
                      f"| {spread(d['reliable']['delay_ms'])} | {again} "
                      f"| {d['normal_again_after_s']} | {'yes' if r['passed'] else 'NO'} |")
    print("\nOrdinary packets, and air time (ms) of both nodes together\n")
    print("| case | lost % 1->2 | delay 1->2 | data | control | control with STATUS "
          "(bursts; % of the time, node 1 / 2) | sent again | all | against off "
          "| control of either kind, more than off: % of a node's time |")
    print("|---|---:|---|---:|---:|---:|---:|---:|---:|---:|")
    totals = {case: {kind: sum(r["air"][node][kind]["ms"] for node in r["air"])
                     for kind in ("data", "control", "status", "again")}
              for case, r in found.items()}
    for case, r in found.items():
        d, air = r["directions"]["1->2 ordinary"], totals[case]
        off = totals.get(case.split("-")[0] + "-off")
        more = control = "—"
        if off is not None and case.endswith("arq"):
            more = f"{100 * (sum(air.values()) / sum(off.values()) - 1):+.1f} %"
            extra = air["control"] + air["status"] - off["control"]
            control = f"{extra / 20 / r['seconds_of_traffic']:.2f}"
        status = [r["air"][node]["status"] for node in ("1", "2")]
        shares = " / ".join(f"{s['ms'] / 10 / r['seconds_of_traffic']:.2f}" for s in status)
        print(f"| {case} | {d['lost_pct']} | {spread(d['delay_ms'])} | {air['data']:.0f} "
              f"| {air['control']:.0f} | {air['status']:.0f} "
              f"({sum(s['bursts'] for s in status)}; {shares}) | {air['again']:.0f} "
              f"| {sum(air.values()):.0f} | {more} | {control} |")


def main() -> int:
    global SEED
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    one = commands.add_parser("run")
    one.add_argument("case", choices=CASES, metavar="CASE")
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--seed", type=int, default=SEED, help="another draw of losses and traffic")
    commands.add_parser("report").add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "list":
        print("\n".join(CASES))
    elif args.command == "run":
        SEED = args.seed
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # through run()'s cleanup
        return 0 if run(args.case, args.out) else 1
    else:
        report(args.folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
