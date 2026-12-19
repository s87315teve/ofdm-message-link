"""Do back-to-back bursts without an end of burst behave on a real B210?  See README.md.

    probe.py --dry-run                                    the plan, and that everything imports
    probe.py pc-bench|pc-dwell|pc-kill|pc-soak --enable-rf --out DIR    on the PC: runs the item on the
                                                          radio's host over ssh, and listens from here
    probe.py bench|dwell|soak|kill|off --enable-rf        on the radio's host, without the other radio
    probe.py report DIR                                   verdict.json and the text

``--simulate`` in place of ``--enable-rf`` goes the same way without opening any radio.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import gc
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path[:0] = [str(HERE), str(REPO / "src")]

import analysis  # noqa: E402
import schedule as s  # noqa: E402

HW_LOCK = "/tmp/ofdm_hw.lock"
VEHICLE_SERIAL, PC_SERIAL = "3150380", "30FE782"
PR_SET_PDEATHSIG = 1
RF_LOCK_DIR = Path(f"/run/user/{os.getuid()}")  # the PC's turn between radio and tests, SAFETY.md 6
RF_WAIT_S = 900.0
REMOTE_EXTRA_S = 45.0  # of ssh and the waits, beyond the timers of an item and its off step
QUIET_S = 2.5  # of the other radio before an item and after it
NO_REFERENCE = 5  # the off step's exit code: nothing to compare its level with
KILL_WATCH_S = 2.0  # the air after a SIGKILL, before anything touches the radio again
CONFIRM_S = 1.3


def emit(event: str, **more: object) -> None:
    """One JSON line; a reader that is gone must not stop the clean-up."""

    try:
        print(json.dumps({"event": event, **more}, ensure_ascii=False), flush=True)
    except OSError:
        pass


def say(text: str) -> None:
    """To stderr, which may be gone or full: that must not end anything either."""

    try:
        print(text, file=sys.stderr, flush=True)
    except OSError:
        pass


def die_with_parent(sig: int) -> None:
    ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, sig)


# ---------------------------------------------------------------- the child: the only process with the radio

def open_bench(a: argparse.Namespace, tx_gain: float):
    import radio

    if a.simulate:
        return radio.SimBench(tx_gain)
    from ofdm_link.radio.uhd import RF_ENABLE_ACKNOWLEDGEMENT, acknowledge_rf_transmission

    if not a.enable_rf:
        raise SystemExit("--enable-rf is missing")
    return radio.Bench(a.serial, tx_gain, a.rx_gain, acknowledge_rf_transmission(RF_ENABLE_ACKNOWLEDGEMENT))


def follow(bench, until: int, marks: list[tuple[int, str]] = ()) -> None:
    """Wait for a device sample, reading the device clock and saying when each mark has passed."""

    marks, read_at = list(marks), time.monotonic()
    while (now := bench.now() * s.FS) < until:
        while marks and now >= marks[0][0]:
            emit(marks.pop(0)[1])
        if time.monotonic() - read_at > 0.5:
            bench.read_clock()
            read_at = time.monotonic()
        time.sleep(0.002)


def known_off_db(a: argparse.Namespace) -> float | None:
    """The LO level of a surely closed amplifier, if this folder's bench measured it like this."""

    try:
        found = json.loads((a.out / "bench.json").read_text())
        same = (found["settings"]["simulated"], found["settings"]["rx_gain_db"]) == (a.simulate, a.rx_gain)
        return found["lo_references_db"]["off"]["median"] if same else None
    except (OSError, ValueError, KeyError):
        return None


def child(a: argparse.Namespace) -> int:
    die_with_parent(signal.SIGKILL)
    if Path(f"/proc/{os.getppid()}/comm").read_text().strip() != "timeout":
        print("refused: not under its timer", file=sys.stderr)
        return 2
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def leave(*_: object) -> None:
        for sig in signals:  # timeout sends it twice; the second must not cut close() short
            signal.signal(sig, signal.SIG_IGN)
        sys.exit(3)

    for sig in signals:
        signal.signal(sig, leave)
    if a.cpus and not a.simulate:
        os.sched_setaffinity(0, {c for part in a.cpus.split(",") for low, _, high in [part.partition("-")]
                                 for c in range(int(low), int(high or low) + 1)})
    emit("opening", pid=os.getpid(), item=a.item)
    gc.disable()
    tx_gain = {"off": 0.0, "dwell": a.dwell_tx_gain}.get(a.item, s.TX_GAIN_DB)
    bench = open_bench(a, tx_gain)
    emit("readback", **bench.readback)
    try:
        bench.start()
        now = round(bench.now() * s.FS)
        idle = (now + s.FS // 5, now + s.FS * 7 // 10)
        first = now + s.FS
        if a.item == "off":
            bench.keep.append((now, first))
            follow(bench, first)
        elif a.item == "kill":
            pieces, block = s.chain_schedule(first, s.KILL_SIGNAL_MAX_S, s.KILL_ZEROS_S)
            bench.send(pieces)
            emit("idle")
            follow(bench, block.end + s.FS // 10, [(first, "zeros"), (block.bursts[0], "signal")])
        elif a.item == "soak":
            pieces, block = s.chain_schedule(first, a.soak_s)
            bench.keep += [(now, first + s.FS // 10), (block.end - s.FS // 5, block.end + s.FS // 10)]
            bench.send(pieces)
            # gr-uhd asks for events every 0.2 s
            follow(bench, block.end + s.FS // 2, [(block.bursts[0], "signal"), (block.end, "end")])
        elif a.item == "dwell":
            pieces, blocks = s.dwell_schedule(first)
            bench.send(pieces)
            emit("idle")
            follow(bench, blocks[-1].end + s.DWELL_PERIOD, [
                mark for b in blocks for mark in ((b.start, "zeros"), (b.bursts[0], "signal"), (b.end, "end"))])
        else:
            pieces, blocks = s.bench_schedule(first, a.repeats)
            bench.keep.append((now, blocks[-1].end + s.PERIOD))
            bench.send(pieces)
            follow(bench, blocks[-1].end + s.FS // 2, [(first, "signal"), (blocks[-1].end, "end")])
    finally:
        bench.close()
    emit("closed")
    if a.item == "kill":
        return 0
    if a.item == "off":
        x = bench.read(idle[0], s.FS // 50)
        level, floor = (None, None) if x is None else analysis.carrier_db(x, s.LO_RX_HZ)
        known = known_off_db(a)
        quiet = x is not None and level <= analysis.off_ceiling(floor if known is None else known, floor)
        emit("off-level", lo_db=level, floor_db=floor, reference_db=known, quiet=quiet)
        return 0 if quiet else NO_REFERENCE if known is None and x is not None else 4
    a.out.mkdir(parents=True, exist_ok=True)
    stretches = bench.save(a.out / f"{a.item}.iq16") if a.item in ("bench", "soak") else []
    faults = bench.faults()
    emit("counts", **{k: v for k, v in faults.items() if k != "events"})
    if a.item == "dwell":  # judged by the other radio; nothing here says the amplifier is off
        found = {point: analysis.verdict(None, "由另一台判定") for point in ("b_closed", "b_starved")}
        found.update(faults=faults, handed_over_before_air_ms=bench.margins_ms())
    elif a.item == "soak":
        found = analysis.soak(bench.read, block, idle, faults, bench.margins_ms())
    else:
        found = analysis.bench(bench.read, blocks, idle, faults, bench.readback["lo_rx_hz"])
        found["handed_over_before_air_ms"] = bench.margins_ms()
    found["schedule"] = {"first": first, "idle": idle, "iq_stretches": stretches}
    found["settings"] = {"tx_hz": s.TX_HZ, "tx_gain_db": tx_gain, "rx_hz": s.RX_HZ, "rx_gain_db": a.rx_gain,
                         "rate": s.FS, "simulated": a.simulate, "readback": bench.readback}
    (a.out / f"{a.item}.json").write_text(json.dumps(found, ensure_ascii=False, indent=1) + "\n")
    for point in ("a", "b_closed", "b_starved", "c", "d"):
        if point in found:
            emit(point, **found[point])
    return 0


# ---------------------------------------------------------------- the parent: lock, timer, clean-up

class Stop(Exception):
    pass


def supervise(a: argparse.Namespace, item: str, lock) -> int:
    """Run one child under its own SIGKILL timer; its lines go to our stdout.  Its exit code."""

    words = ["timeout", "-k", "3", "-s", "KILL", str(s.TIMER_S[item]), sys.executable, str(HERE / "probe.py"),
             "_child", item, "--serial", a.serial, "--rx-gain", f"{a.rx_gain:g}", "--cpus", a.cpus,
             "--out", str(a.out), "--dwell-tx-gain", f"{a.dwell_tx_gain:g}",
             "--soak-s", f"{a.soak_s:g}", "--repeats", str(a.repeats),
             "--simulate" if a.simulate else "--enable-rf"]
    proc = subprocess.Popen(words, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, errors="replace",
                            pass_fds=(lock.fileno(),), preexec_fn=lambda: die_with_parent(signal.SIGTERM))
    pid, kill_at = None, None
    lines: list[dict] = []

    def read() -> None:
        for line in proc.stdout:
            try:
                lines.append(json.loads(line))
            except ValueError:
                say(line.rstrip())  # UHD's own words

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    seen = 0
    try:
        while proc.poll() is None or reader.is_alive() or seen < len(lines):
            while seen < len(lines):
                event = lines[seen]
                seen += 1
                emit(**event)
                if event["event"] == "opening":
                    pid = event["pid"]
                if item == "kill" and event["event"] == "signal":
                    kill_at = time.monotonic() + s.KILL_SIGNAL_S
            if kill_at is not None and time.monotonic() >= kill_at and proc.poll() is None:
                os.kill(pid, signal.SIGKILL)
                emit("killed", pid=pid)
                kill_at = None
            if a.stopping.is_set() and item != "off":  # nothing cuts the off step short but its timer
                raise Stop
            time.sleep(0.005)
        return proc.wait()
    except Stop:
        proc.send_signal(signal.SIGTERM)  # timeout passes it on, and SIGKILL 3 s later
        raise
    finally:
        if proc.poll() is None:
            try:
                proc.wait(6)
            except subprocess.TimeoutExpired:
                os.kill(pid or proc.pid, signal.SIGKILL)
                proc.wait(5)


def switch_off(a: argparse.Namespace, lock) -> bool:
    """Open the radio at TX gain 0, send one zero sample with an end of burst, and look for a carrier.

    ``off_done``'s ``ok``: true, false, or null when there was no reference to judge the level by.
    """

    emit("off_start")
    code = supervise(a, "off", lock)
    if code == NO_REFERENCE:
        why = "缺參考值，無法確認：關閉步驟做完了（增益 0、已送 EOB），但這個資料夾沒有同樣設定的 bench.json 可以比"
        emit("off_done", ok=None, why=why)
        say(why)
    else:
        emit("off_done", ok=code == 0)
        if code != 0:
            say("!! 沒有確認發射已關掉：拔掉這台 USRP 的 USB 線")
    return code == 0


def take_lock():
    lock = open(HW_LOCK, "a")  # noqa: SIM115 (held until the process ends)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"{HW_LOCK} is held: this host's USRP is in use") from None
    return lock


def watch_for_stop(a: argparse.Namespace) -> None:
    a.stopping = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: a.stopping.set())
    if a.stop_on_eof:  # over ssh: the connection is gone

        def wait() -> None:
            while os.read(0, 4096):  # not sys.stdin: its lock would be held at exit
                pass
            a.stopping.set()

        threading.Thread(target=wait, daemon=True).start()


def run_item(a: argparse.Namespace) -> int:
    watch_for_stop(a)
    lock = take_lock()
    if a.item == "off":
        return 0 if switch_off(a, lock) else 1
    code = None
    try:
        code = supervise(a, a.item, lock)
        if a.item == "kill" and code != 0:
            a.stopping.wait(KILL_WATCH_S)
    except Stop:
        emit("stopped")
    finally:
        off = True
        if a.item == "kill" or code != 0 or not amplifier_off(a):
            off = switch_off(a, lock)
            if a.item == "kill":
                time.sleep(CONFIRM_S)
    return 0 if off and (code == 0 or a.item == "kill") else 1


def amplifier_off(a: argparse.Namespace) -> bool:
    """Does the item's own measurement say the amplifier was off in the end?"""

    found = json.loads((a.out / f"{a.item}.json").read_text())
    if a.item == "soak":
        return found.get("amplifier_off_after") is True
    return found["b_closed"]["holds"] is True and found["b_starved"]["holds"] is True


# ---------------------------------------------------------------- the PC: watch the kills

@contextmanager
def rf_turn(stopping: threading.Event, folder: Path = RF_LOCK_DIR, wait_s: float = RF_WAIT_S):
    """This PC's radio turn: ``lotus_rf_wanted`` (the tests wait), then ``lotus_rf.lock`` alone.

    A helper process takes ``lotus_rf_wanted`` away when its stdin closes, so it goes however this
    process ends, SIGKILL included.
    """

    wanted = folder / "lotus_rf_wanted"
    helper = subprocess.Popen(["sh", "-c", 'trap "" INT TERM HUP; echo; cat >/dev/null; rm -f -- "$1"', "sh", str(wanted)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    try:
        helper.stdout.readline()  # it is there, and deaf to signals
        wanted.touch()
        with open(folder / "lotus_rf.lock", "a") as lock:
            until = time.monotonic() + wait_s
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if stopping.wait(0.5) or time.monotonic() > until:
                        raise SystemExit(f"{lock.name}: no turn, a test is running; nothing was started") from None
            yield
    finally:
        helper.stdin.close()
        try:
            helper.wait(5)
        except subprocess.TimeoutExpired:
            wanted.unlink(missing_ok=True)


def pc_item(a: argparse.Namespace) -> int:
    """Run an item on the radio's host and listen to it from here; its end must be heard here too."""

    watch_for_stop(a)
    a.out.mkdir(parents=True, exist_ok=True)
    item = a.item.removeprefix("pc-")
    with nullcontext() if a.simulate else rf_turn(a.stopping):
        trials, observer = listen(a, item)
    found: dict = {"trials": trials, "observer": observer.info, "observer_errors": len(observer.errors),
                   "observer_peak_iq": round(observer.peak, 3)}
    if item == "kill":
        found["b_killed"] = analysis.kill_verdict(trials)
        if len(trials) < a.kills and found["b_killed"]["holds"]:
            found["b_killed"] = analysis.verdict(None, f"只做了 {len(trials)} 次，預定 {a.kills} 次")
    elif item == "dwell" and trials:
        found.update({k: trials[0].pop(k) for k in ("b_closed", "b_starved")})
    (a.out / f"pc_{item}.json").write_text(json.dumps(found, ensure_ascii=False, indent=1) + "\n")
    return 0 if trials and all(t["confirmed_off"] for t in trials) else 1


def listen(a: argparse.Namespace, item: str) -> tuple[list[dict], object]:
    import numpy as np
    import radio

    words = [item, "--stop-on-eof", "--dwell-tx-gain", f"{a.dwell_tx_gain:g}", "--soak-s", f"{a.soak_s:g}",
             "--repeats", str(a.repeats)]
    if a.simulate:
        command = [sys.executable, str(HERE / "probe.py"), *words, "--simulate", "--out", str(a.out)]
        lock, observer = None, radio.SimObserver()
    else:
        lock = take_lock()
        remote = [a.remote_python, "experiments/keyed_probe/probe.py", *words, "--enable-rf"]
        command = ["ssh", "-o", "BatchMode=yes", a.host, f"cd {shlex.quote(a.remote_repo)} && exec {shlex.join(remote)}"]
        observer = radio.Observer(a.serial, a.rx_gain)
    observer.start()
    trials: list[dict] = []
    many = a.kills if item == "kill" else 1
    for k in range(many):
        if a.stopping.wait(QUIET_S):  # what this radio hears while nobody has the other one open
            break
        errors, began = len(observer.errors), len(observer.rows)
        events: dict[str, float] = {}
        counts: dict = {}
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                start_new_session=True)
        # a dead connection must not hold the locks
        limit = threading.Timer(s.TIMER_S[item] + s.TIMER_S["off"] + REMOTE_EXTRA_S, proc.kill)
        limit.daemon = True
        limit.start()

        def stop(proc=proc) -> None:  # closing its stdin stops the remote side; it still switches off
            a.stopping.wait()
            proc.stdin.close()

        threading.Thread(target=stop, daemon=True).start()
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            events.setdefault(event["event"], time.monotonic())
            observer.state = event["event"]
            if event["event"] == "counts":
                counts = event
            if event["event"] not in ("zeros", "signal", "end") or item == "kill":
                print(f"[{item} {k + 1}/{many}] {line}", end="", flush=True)
        code = proc.wait()
        limit.cancel()
        ended = len(observer.rows)
        time.sleep(QUIET_S)
        n = min(len(observer.times), len(observer.rows))
        times, rows = np.array(observer.times[:n]), np.array(observer.rows[:n])
        np.savez(a.out / f"pc_{item}_{k + 1}.npz", times=times, rows=rows, began=began, ended=ended,
                 events=json.dumps(events))
        trial: dict = {"exit_code": code, "silent_again": analysis.silent_again(rows, began, ended)}
        if item == "kill":
            trial.update(analysis.kill_trial(times, rows, events))
            trial["confirmed_off"] = trial["state"] == "off" and bool(trial.get("off_step_confirmed"))
        else:
            trial["confirmed_off"] = code == 0 and trial["silent_again"]["ok"] is True
        if item == "dwell":
            trial.update(analysis.dwell(rows, began, s.CLOSERS * s.DWELL_REPEATS, counts, len(observer.errors) - errors))
        trials.append(trial)
        print(json.dumps(trial, ensure_ascii=False), flush=True)
        del observer.times[:ended], observer.rows[:ended]
        if not trial["confirmed_off"]:
            print("停在這裡：PC 沒有確認載波消失，後面的不要做", flush=True)
            break
    observer.finish()
    del lock
    return trials, observer


def report(a: argparse.Namespace) -> int:
    def load(name: str) -> dict:
        path = a.out / f"{name}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    bench, dwell = load("bench"), load("pc_dwell")
    found = {"a": bench.get("a"), "c": bench.get("c"), "d": load("soak").get("d"), "b_killed": load("pc_kill").get("b_killed"),
             **{k: analysis.both_views(dwell.get(k), bench.get(k)) for k in ("b_closed", "b_starved")}}
    result, text = analysis.conclusion(found)
    (a.out / "verdict.json").write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
    (a.out / "verdict.txt").write_text(text + "\n")
    print(text)
    return 0


def dry_run() -> int:
    import radio  # noqa: F401
    from gnuradio import gr, uhd  # noqa: F401
    import uhd as python_uhd

    import ofdm_message_link

    print(s.plan())
    print(f"imports fine: GNU Radio {gr.version()}, UHD {python_uhd.get_version_string()}, "
          f"{Path(ofdm_message_link.__file__).parent}; no radio was opened")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("item", nargs="?", choices=("bench", "dwell", "soak", "kill", "off", "pc-bench", "pc-dwell", "pc-soak",
                                              "pc-kill", "report", "_child"))
    p.add_argument("child_item", nargs="?", help=argparse.SUPPRESS)
    p.add_argument("--dry-run", action="store_true", help="print the plan, import everything, open nothing")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--enable-rf", action="store_true", help="transmit (or, for pc-*, let the host transmit)")
    mode.add_argument("--simulate", action="store_true", help="a model in place of every radio")
    p.add_argument("--out", type=Path, default=Path("runs/keyed_probe"))
    p.add_argument("--serial", help=f"default {VEHICLE_SERIAL}; pc-* {PC_SERIAL}")
    p.add_argument("--rx-gain", type=float, default=s.RX_GAIN_DB, help="0 to 76; lower it if peak_iq is near 1")
    p.add_argument("--cpus", default="5-9,15-19", help="of the process with the radio (the GB10's fast cores)")
    p.add_argument("--soak-s", type=float, default=s.SOAK_S)
    p.add_argument("--dwell-tx-gain", type=float, choices=s.DWELL_TX_GAINS_DB, default=s.DWELL_TX_GAINS_DB[0],
                   help="80 only when the PC could not tell on from off at 70")
    p.add_argument("--repeats", type=int, default=s.REPEATS)
    p.add_argument("--kills", type=int, default=s.KILLS)
    p.add_argument("--stop-on-eof", action="store_true", help="stop when stdin closes (over ssh)")
    p.add_argument("--host", default="steve_gb10@192.168.0.201")
    p.add_argument("--remote-repo", default="Desktop/ofdm-message-link-v3-keyed")
    p.add_argument("--remote-python", default="/home/steve_gb10/Desktop/miniforge3/envs/ofdm-message-link/bin/python")
    a = p.parse_args()
    if a.dry_run:
        return dry_run()
    if a.item is None:
        p.error("an item, or --dry-run")
    if not (0 <= a.rx_gain <= 76 and 0 < a.soak_s <= s.SOAK_S and 0 < a.repeats <= s.REPEATS
            and 0 < a.kills <= s.KILLS):
        p.error("beyond the plan")
    a.serial = a.serial or (PC_SERIAL if a.item.startswith("pc-") else VEHICLE_SERIAL)
    a.out = a.out.resolve()
    if a.item == "report":
        return report(a)
    if not (a.enable_rf or a.simulate):
        p.error("this transmits: --enable-rf, or --simulate")
    if a.item == "_child":
        a.item = a.child_item
        return child(a)
    return pc_item(a) if a.item.startswith("pc-") else run_item(a)


if __name__ == "__main__":
    raise SystemExit(main())
