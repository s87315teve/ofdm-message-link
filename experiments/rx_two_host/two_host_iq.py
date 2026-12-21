#!/usr/bin/env python3
"""PC and GB10 record each other's bursts (one ``iq_host.py`` on each, this steers both).  **Transmits** with --enable-rf.

    python two_host_iq.py --out DIR --plan                     the steps, frequencies, gains, seconds; starts nothing
    python two_host_iq.py --out DIR --dry-run [--local]        everything but the radio: both hosts' programs run with
                                                               simulated radios (--local: both here, no SSH)
    python two_host_iq.py --out DIR --enable-rf                the recording

While one transmitter is on, *both* hosts record it where the parts say so: the other host across the room, the sending
host itself on its second antenna.  Parts (``--parts``, in this order):

  survey  TX off, both receivers 1 s on each frequency.  Occupied more than 30 %: ends here.
  fdd     as deployed: PC sends 5816.5, GB10 5766.5 MHz, both at once, each records the other.  TX 60 ... --max-tx.
  oneway  only the PC sends (both receivers on 5816.5), then only the GB10 (both on 5766.5); a burst train and a tone.
  swap    as fdd with the two frequencies exchanged.
  thr     threshold recordings, frequencies as fdd, both ways at once: for each --mcs six TX gains whose SNR brackets
          the 10 % point of the old and the new receiver, 900 B bursts, --bursts per point and direction; then twice as
          many at the highest gain, for the analysis to add known noise to.  --shift-db moves the six (another recording).

Safety (PRISM experiments/lotus_pond/SAFETY.md): bench, no amplifier, TX <= 80 (checked again in ``iq_host.py``).  Each
host's program runs under its own ``timeout -s KILL --max-seconds``, holds /tmp/ofdm_hw.lock, and stops when its stdin
closes (this program or SSH gone).  This program holds the PC's lotus_rf.lock exclusively.  Ctrl-C once: both stop, and
the last lines say whether both USRPs were released.  A level above 0.7 of full scale ends the ladder at the gain before.

Written to DIR: ``pc/`` and ``gb10/`` (the recordings, copied from the GB10 at the end), ``run.jsonl`` (every order and
reply), ``meta.json``.  Analysis: ``two_host_analysis.py``.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
UP, DOWN = 5766.5e6, 5816.5e6
SIDES = ("pc", "gb10")
OTHER = {"pc": "gb10", "gb10": "pc"}
SERIAL = {"pc": "30FE782", "gb10": "3150380"}
GB10 = "steve_gb10@192.168.0.201"
GB10_REPO = "/home/steve_gb10/Desktop/ofdm-message-link-rx-two-host"
GB10_DATA = "/home/steve_gb10/Desktop/prism/lotus_rx_v2"
GB10_PYTHON = "/home/steve_gb10/Desktop/miniforge3/envs/ofdm-message-link/bin/python"
PARTS = ("survey", "fdd", "oneway", "swap", "thr")
LADDER = (60, 66, 70, 74, 77, 80)
RX, RX_SELF = 60, 54            # of the other host's signal; of its own
PEAK = 0.7                      # of full scale: higher ends the ladder, or lowers the RX gain of a self recording
STEP_S, SURVEY_S = 0.3, 1.0
# Preamble SNR (dB) near which v2.4.0 loses 10 % of single 900 B bursts: between the flat simulated channel and the
# 1-3 % points of 2026-12-14.  Only where to look; the new receiver needs 1.5-3.5 dB less.
OLD_10 = {8: 3.0, 10: 6.5, 12: 10.5, 13: 13.0, 14: 14.5, 15: 15.5, 16: 18.5, 17: 19.5}
OFFSETS = (3.5, 1.5, 0.0, -1.5, -3.5, -5.5)
BURST_S = {8: 1.96e-3, 10: 1.02e-3, 12: 0.70e-3, 13: 0.55e-3, 14: 0.49e-3, 15: 0.49e-3, 16: 0.39e-3, 17: 0.36e-3}
GAP_S = 0.5e-3                  # between the bursts of a train (gb10_capture.ofdm_train)
OVERHEAD_S = 0.45               # of a step beside the recording: settling 0.2 s, orders, writing the file
LOCKS = Path(f"/run/user/{os.getuid()}")


class Failed(Exception):
    pass


@contextmanager
def rf_turn(wait_s: float = 3600.0):
    """The PC's radio lock, exclusively (as PRISM bench_sweep.rf_turn)."""

    wanted = LOCKS / "lotus_rf_wanted"
    wanted.touch()
    handle = open(LOCKS / "lotus_rf.lock", "a")
    try:
        until, told = time.monotonic() + wait_s, False
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > until:
                    raise Failed("the RF lock stayed taken") from None
                if not told:
                    print("waiting for lotus_rf.lock (tests are running) ...", flush=True)
                    told = True
                time.sleep(1.0)
        yield
    finally:
        handle.close()
        wanted.unlink(missing_ok=True)


class Side:
    """One host's ``iq_host.py``: orders in, replies out."""

    def __init__(self, name: str, a, out: str) -> None:
        self.name, self.out, self.ended = name, out, None
        local = name == "pc" or a.local
        repo, python = (str(REPO), sys.executable) if local else (a.gb10_repo, a.gb10_python)
        words = ["timeout", "-s", "KILL", f"{a.max_seconds:g}", "env", f"PYTHONPATH={repo}/src", "PYTHONDONTWRITEBYTECODE=1",
                 "UHD_IMAGES_DIR=/usr/share/uhd/images" if local else "IQ_HOST=gb10", python,
                 f"{repo}/experiments/rx_two_host/iq_host.py", "--side", name, "--serial", SERIAL[name], "--out", out]
        if a.enable_rf:
            from ofdm_message_link.options import RF_ACKNOWLEDGEMENT

            words += ["--enable-rf", "--acknowledgement", RF_ACKNOWLEDGEMENT]
        else:
            words += ["--dry-run", "--fake", a.fake]
        if not local:
            words = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=2",
                     "-o", "ServerAliveCountMax=3", a.gb10, f"cd {shlex.quote(repo)} && exec {shlex.join(words)}"]
        # a session of its own: Ctrl-C reaches this program only, which stops both in order
        self.proc = subprocess.Popen(words, cwd=REPO if local else None, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     start_new_session=True)
        self._rest = b""

    def send(self, **order) -> None:
        try:
            self.proc.stdin.write((json.dumps(order) + "\n").encode())
            self.proc.stdin.flush()
        except OSError:
            pass                        # it has ended: answer() says why

    def answer(self, wait_s: float) -> dict:
        until = time.monotonic() + wait_s
        while b"\n" not in self._rest:
            left = until - time.monotonic()
            if left <= 0 or not select.select([self.proc.stdout], [], [], left)[0]:
                raise Failed(f"{self.name}: no answer in {wait_s:g} s")
            more = os.read(self.proc.stdout.fileno(), 65536)
            if not more:
                raise Failed(f"{self.name}: ended (exit code {self.proc.wait(5)})")
            self._rest += more
        line, _, self._rest = self._rest.partition(b"\n")
        try:
            said = json.loads(line)
        except ValueError:              # UHD's own lines on stdout
            return self.answer(max(0.0, until - time.monotonic()))
        if said.get("end"):
            self.ended = said
        if not said.get("ok"):
            raise Failed(f"{self.name}: {said.get('error')}")
        return said

    def stop(self) -> str:
        """Asks, then closes its stdin, then waits for the end; its ``timeout`` is what is left if this fails."""

        if self.ended is None:
            self.send(cmd="quit")
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        until = time.monotonic() + 20
        while self.ended is None and time.monotonic() < until:
            try:
                self.answer(until - time.monotonic())
            except Failed:
                if self.proc.poll() is not None or self.ended is not None:
                    break
        if self.ended and self.ended.get("released"):
            return f"{self.name}: TX off, USRP released, on the air {self.ended['on_air_s']} s"
        if self.name == "pc" and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
        return f"{self.name}: NOT CONFIRMED (exit code {self.proc.poll()}): look for iq_host.py there, else pull the USB cable"


class Recording:
    def __init__(self, a, sides: dict, log) -> None:
        self.a, self.sides, self.log = a, sides, log
        self.sending = {s: {"signal": None, "gain": 0.0, "freq": None} for s in SIDES}
        self.freq: dict = {}
        self.snr: dict = {}             # receiving side -> (TX gain, SNR) of the ladder's good low steps
        self.top = None

    def both(self, orders: dict, wait_s: float = 15.0) -> dict:
        """One order to each host at the same time; both answers."""

        for s, order in orders.items():
            self.sides[s].send(**order)
        said = {s: self.sides[s].answer(wait_s) for s in orders}
        self.log.write(json.dumps({"wall": round(time.time(), 2), "orders": orders, "said": said}) + "\n")
        self.log.flush()
        return said

    def config(self, name: str, tx: dict, rx: dict) -> None:
        self.both({s: {"cmd": "config", "name": name, "tx_freq": tx[s], "rx_freq": rx[s]} for s in SIDES})
        self.freq = tx
        self.sending = {s: {"signal": None, "gain": 0.0, "freq": tx[s]} for s in SIDES}

    def tx(self, signals: dict, gains: dict) -> None:
        want = {s: {"signal": signals.get(s), "gain": gains.get(s, 0.0), "freq": self.freq[s]} for s in SIDES}
        changed = {s: {"cmd": "tx", "signal": want[s]["signal"], "gain": want[s]["gain"]} for s in SIDES if want[s] != self.sending[s]}
        self.both(changed)
        self.sending = want

    def record(self, label: str, kind: str, rx: dict, seconds: float, again: bool = True) -> dict:
        order = {"cmd": "record", "label": label, "kind": kind, "seconds": seconds, "scene": self.sending}
        said = self.both({s: {**order, "rx_gain": rx[s]} for s in SIDES}, wait_s=15 + seconds)
        sends = "  ".join(f"{s} {self.sending[s]['signal']} TX {self.sending[s]['gain']:g}" for s in SIDES if self.sending[s]["signal"])
        print(f"{label:24} {sends or 'TX off':38} " + "  ".join(
            f"{s}: peak {r['peak_envelope']:.3f} SNR~{r['snr_est_db'] if r['snr_est_db'] is not None else '-'}"
            f"{' ' + str(r['problem']) if r['problem'] else ''}{' tx_broken ' + str(r['tx_broken']) if r['tx_broken'] else ''}"
            f"{' CLIP' if r['clip_fraction'] else ''}{' foreign %.1f%%' % (100 * r['hit_fraction']) if r['hit_fraction'] > 0.01 else ''}"
            for s, r in said.items()), flush=True)
        if again and any(r["problem"] or r["tx_broken"] for r in said.values()):
            return self.record(label + "_again", kind, rx, seconds, again=False)
        return said

    # ---- the parts
    def survey(self) -> None:
        for f in (UP, DOWN):
            self.config(f"S{f / 1e6:.1f}", {s: f for s in SIDES}, {s: f for s in SIDES})
            said = self.record(f"survey_noise_{f / 1e6:.1f}", "noise", {s: RX for s in SIDES}, SURVEY_S)
            if (busy := max(r["hit_fraction"] for r in said.values())) > 0.3:
                raise Failed(f"{f / 1e6:.1f} MHz is {busy:.0%} busy before any TX")

    def deployed(self, name: str = "F", swap: bool = False) -> None:
        up, down = (DOWN, UP) if swap else (UP, DOWN)
        self.config(name, {"pc": down, "gb10": up}, {"pc": up, "gb10": down})
        self.record(f"{name}_noise", "noise", {s: RX for s in SIDES}, STEP_S)

    def fdd(self) -> None:
        self.deployed()
        for gain in [g for g in LADDER if g <= self.a.max_tx]:
            self.tx({s: "ofdm" for s in SIDES}, {s: gain for s in SIDES})
            said = self.record(f"F_ofdm_tx{gain}", "ofdm", {s: RX for s in SIDES}, STEP_S)
            for s, r in said.items():
                if gain <= 66 and r["snr_est_db"] is not None:
                    self.snr[s] = (gain, r["snr_est_db"])
            if max(r["peak_envelope"] for r in said.values()) > PEAK:
                print(f"   peak above {PEAK}: the ladder ends")
                break
            self.top = gain
        if self.top is None:
            raise Failed("no usable TX gain")

    def oneway(self) -> None:
        top = self.top or min(self.a.max_tx, 80)
        for sender, f in (("pc", DOWN), ("gb10", UP)):
            name = {"pc": "D", "gb10": "U"}[sender]
            self.config(name, {sender: f, OTHER[sender]: UP + DOWN - f}, {s: f for s in SIDES})
            for own in (RX_SELF, RX_SELF - 12):             # lower when its own signal is too strong
                rx = {sender: own, OTHER[sender]: RX}
                self.record(f"{name}_noise_rx{own}", "noise", rx, STEP_S)
                self.tx({sender: "ofdm"}, {sender: top})
                said = self.record(f"{name}_ofdm_tx{top}_rx{own}", "ofdm", rx, STEP_S)
                if said[sender]["peak_envelope"] <= PEAK:
                    break
                self.tx({}, {})
            self.tx({sender: "tone"}, {sender: top})
            self.record(f"{name}_tone_tx{top}", "tone", rx, STEP_S)
            self.tx({}, {})

    def swap(self) -> None:
        top = self.top or min(self.a.max_tx, 80)
        self.deployed("X", swap=True)
        self.tx({s: "ofdm" for s in SIDES}, {s: top for s in SIDES})
        self.record(f"X_ofdm_tx{top}", "ofdm", {s: RX for s in SIDES}, STEP_S)

    def thr(self) -> None:
        self.deployed("T")
        if len(self.snr) < 2:                               # without fdd: the level has to be known first
            self.tx({s: "ofdm" for s in SIDES}, {s: 66 for s in SIDES})
            said = self.record("T_ofdm_tx66", "ofdm", {s: RX for s in SIDES}, STEP_S)
            self.snr = {s: (66, r["snr_est_db"]) for s, r in said.items()}
        for mcs in self.a.mcs:
            for offset in OFFSETS:
                offset += self.a.shift_db
                gains = {}
                for receiver, (gain, snr) in self.snr.items():
                    want = gain + OLD_10[mcs] + offset - snr
                    gains[OTHER[receiver]] = min(max(round(4 * want) / 4, 20.0), self.top or self.a.max_tx)
                self.tx({s: f"thr{mcs}" for s in SIDES}, gains)
                self.record(f"T_thr{mcs}_{offset:+g}", "thr", {s: RX for s in SIDES}, thr_seconds(self.a, mcs))
            self.tx({s: f"thr{mcs}" for s in SIDES}, {s: self.top or self.a.max_tx for s in SIDES})
            self.record(f"T_thr{mcs}_top", "thr", {s: RX for s in SIDES}, 2 * thr_seconds(self.a, mcs))

    def run(self) -> None:
        for part in PARTS:
            if part in self.a.parts:
                getattr(self, part)()
        self.tx({}, {})


def thr_seconds(a, mcs: int) -> float:
    return round(a.bursts * (BURST_S[mcs] + GAP_S), 2)


def plan(a) -> str:
    """The steps and how long the transmitters are on (both at once counts once)."""

    ladder = [g for g in LADDER if g <= a.max_tx]
    step = STEP_S + OVERHEAD_S
    rows = {"survey": ("TX off; 5766.5, then 5816.5 MHz, both receive, RX 60", 0.0, 2 * (SURVEY_S + OVERHEAD_S)),
            "fdd": (f"PC 5816.5 and GB10 5766.5 MHz at once, TX {', '.join(map(str, ladder))}, RX {RX}, MCS 17 train",
                    len(ladder) * step, step),
            "oneway": (f"PC alone 5816.5, then GB10 alone 5766.5 MHz, TX {ladder[-1]}, RX {RX} (its own {RX_SELF}); train, tone",
                       4 * step, 2 * step),
            "swap": (f"PC 5766.5 and GB10 5816.5 MHz at once, TX {ladder[-1]}, RX {RX}", step, step),
            "thr": (f"as fdd, MCS {', '.join(map(str, a.mcs))}, {len(OFFSETS)} TX gains each (from the measured SNR; shift {a.shift_db:+g} dB) and "
                    f"TX {ladder[-1]}, RX {RX}, {a.bursts} (highest: {2 * a.bursts}) bursts of 900 B each",
                    sum((len(OFFSETS) + 2) * thr_seconds(a, m) + (len(OFFSETS) + 1) * OVERHEAD_S for m in a.mcs), step)}
    out, on = [], 0.0
    for part in PARTS:
        if part in a.parts:
            what, tx_s, quiet_s = rows[part]
            on += tx_s
            out.append(f"  {part:7} TX on {tx_s:5.1f} s, off {quiet_s:4.1f} s  {what}")
    return "\n".join(["LO of each transmitter 8 MHz above its frequency; 10 MS/s; analog filter 29 MHz", *out,
                      f"  total   TX on about {on:.0f} s; each host is killed after {a.max_seconds:g} s whatever happens"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="a new folder")
    ap.add_argument("--parts", default=",".join(PARTS))
    ap.add_argument("--mcs", default="8,10,12,13,14,15,16,17", help="of thr")
    ap.add_argument("--bursts", type=int, default=300, help="of thr, per point and direction")
    ap.add_argument("--shift-db", type=float, default=0.0, help="of thr: move the SNR of its six points")
    ap.add_argument("--max-tx", type=float, default=80.0)
    ap.add_argument("--max-seconds", type=float, default=180.0, help="of each host's program (timeout -s KILL)")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--local", action="store_true", help="dry run: the GB10's program here")
    ap.add_argument("--fake", default="{}", help="dry run: the simulated impairments (iq_host.py --fake)")
    ap.add_argument("--enable-rf", action="store_true")
    ap.add_argument("--gb10", default=GB10)
    ap.add_argument("--gb10-repo", default=GB10_REPO)
    ap.add_argument("--gb10-python", default=GB10_PYTHON)
    ap.add_argument("--gb10-data", default=GB10_DATA)
    a = ap.parse_args()
    a.parts = a.parts.split(",")
    a.mcs = [int(m) for m in a.mcs.split(",")]
    if set(a.parts) - set(PARTS) or set(a.mcs) - set(OLD_10):
        ap.error(f"parts are {PARTS}, MCS {tuple(OLD_10)}")
    if not 60 <= a.max_tx <= 80:
        ap.error("--max-tx is 60 to 80")
    print(plan(a), flush=True)
    if a.plan:
        return 0
    if a.dry_run == a.enable_rf or a.local and a.enable_rf:
        ap.error("one of --plan, --dry-run and --enable-rf (--local only with --dry-run)")
    out = Path(a.out).resolve()
    out.mkdir(parents=True)
    there = str(out / "gb10") if a.local else f"{a.gb10_data}/{out.name}"
    sides: dict = {}
    code, why = 0, "done"

    def on_signal(signum, _frame):
        raise Failed(f"signal {signal.Signals(signum).name}")

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, on_signal)
    turn = rf_turn() if a.enable_rf else open(os.devnull)
    with turn, open(out / "run.jsonl", "a") as log:
        started = time.time()
        try:
            for name, folder in (("gb10", there), ("pc", str(out / "pc"))):
                sides[name] = Side(name, a, folder)
            for side in sides.values():
                print(f"{side.name}: {side.answer(40.0)}", flush=True)
            Recording(a, sides, log).run()
        except Failed as error:
            code, why = 2, str(error)
        except Exception as error:  # noqa: BLE001 - said below; both hosts are stopped either way
            code, why = 1, repr(error)
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)
        print("stopping:", why, flush=True)
        ends = [side.stop() for side in sides.values()]
        print("\n".join(ends), flush=True)
        if any("NOT CONFIRMED" in end for end in ends):
            code = code or 2
    (out / "meta.json").write_text(json.dumps({"args": vars(a), "started": started, "seconds": time.time() - started, "exit_code": code,
                                               "why": why, "ends": ends}, indent=1) + "\n")
    if not a.local and "gb10" in sides:
        done = subprocess.run(["rsync", "-a", f"{a.gb10}:{there}/", f"{out}/gb10/"], check=False)
        print("copied from the GB10" if done.returncode == 0 else f"NOT copied: {a.gb10}:{there}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
