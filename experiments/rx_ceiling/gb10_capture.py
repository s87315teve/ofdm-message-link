#!/usr/bin/env python3
"""Self-loop IQ recording on one B210 (RF A transmits, RF B receives) for the SINR-ceiling analysis.

Every step writes one ``.npy`` of int16 I/Q (full scale 32767, as the 2026-11-11 captures) and one line in
``steps.jsonl``. Every OFDM step names ``noise_file``: the TX-off recording made in the same configuration
at the same RX gain. It also names ``hit_segments``: sample ranges hit by a foreign signal.
``capture_analysis.py --steps DIR`` pairs the noise and skips the hit bursts.

  S  Survey before any TX: 2 s at RX 60 on each of 5766.5 and 5816.5 MHz.
     Prints the occupancy (share of 0.1 ms blocks more than 10 dB above the quiet level),
     the largest level and the clipping. Aborts before TX if the measuring frequency is
     more than --max-occupancy busy.
  C  As deployed: TX LO 8 MHz off the carrier (TX image out of band), RX LO on the carrier.
     - TX-off at RX 60 and 50 (calibration).
     - OFDM (MCS 17, peak 0.7 per burst) at TX 60, 66, 70, 74, 78, 80, up to --max-tx-gain.
       Before each step the RX gain is chosen from the previous step's measured level, so the
       predicted ADC peak is <= 0.5. The RX gain is only ever lowered.
     - Any step that clips, peaks above 0.5, or peaks more than 3 dB above the prediction ends
       the ladder. The step before it becomes the top, and the reason is printed. No further RX
       lowering to go on up.
     - At the top step: RX -6 and -12 dB (same port signal, lower ADC level).
     - Control pair: TX top -10 dB with RX +10 dB. It has the same ADC level as the top step,
       10 dB less TX drive and 10 dB less port power.
     - A tone at the top step.
  E  TX LO on the carrier, RX LO 8 MHz off: only the TX image is in band.
     OFDM and a tone at the top step.
  D  Both LOs on the carrier: the two images together. OFDM at the top step.
  U  The vehicle's own uplink: TX 5766.5 MHz (LO 8 MHz off), received at 5816.5 MHz.
     TX 70 and the top step: noise rise over TX-off.

The measuring frequency (``--freq``) is 5766.5 MHz by default, transmitted and received on the same frequency:
* W2 measured this coupling there on 2026-12-18 (TX 60/RX 60 SNR about 15 dB, TX 66 about 21 dB, peak 0.47
  with traffic).
* It is not the PC RSU's TX frequency.
* The B210's IQ and phase-noise properties do not change over 50 MHz.

Self-loop limits, also in meta.json:
* TX and RX share the reference: no CFO or SFO, and the close-in phase noise cancels. The two-radio link has
  more phase noise.
* The antennas are centimetres apart: near-field coupling.

Safety. Any violation stops TX and exits.
* TX gain <= 80. ``--max-tx-gain`` can only lower it.
* RF needs ``--enable-rf`` plus the repository's acknowledgement phrase (acknowledge_rf_transmission).
* The program refuses to start while an ``ofdm_message_link.node_app`` runs or ``/tmp/ofdm_hw.lock`` is held,
  and holds that lock for the whole run.
* RX port power. The B210 RX maximum input is -15 dBm (Ettus manual). A step is refused if its predicted
  peak port power is above ``--port-limit-dbm`` (-20).
  - Datasheet bound before anything is measured: 20 dBm at TX 89.75, minus a 7.7 dB worst-case coupling.
    That allows TX <= 60.
  - After that, the measured level is extrapolated, never more than 10 dB past a measured TX gain. It is
    converted to dBm with an upper-bound ADC calibration from the quietest 80% of the TX-off noise
    (NF 12 dB assumed, plus 10 dB).
  - Every TX step is checked after the fact on its measured peak. On a clipped step the measured peak is
    only a lower bound, so the prediction is checked as well. Above the limit + 3 dB, the run aborts.
* Every way out runs the same cleanup: normal end, Ctrl-C, SIGTERM, SIGHUP, an exception, the
  ``--max-seconds`` alarm, or a TX-thread error. The cleanup sets TX gain 0, ends the TX stream, checks
  the RX level against the noise, and releases the device.
* A watchdog thread sets TX gain 0 and hard-exits (code 3) when the main thread has made no progress for
  30 s, or 20 s past the limit.
* stdout may disappear (``tee`` killed); everything also goes to ``run.log``.
* Overflow or short receive: the step is recorded again once; if it is still bad, it is kept with
  ``usable`` false.

``--dry-run`` uses a simulated radio calibrated to W2's numbers. The options ``--fake-jump-at``/``-db``
(a level jump at a TX gain, e.g. to force clipping), ``--fake-interference``, ``--fake-overflow`` and
``--fake-hang-at`` exercise the stops. ``--plan`` prints the steps and the datasheet bound and opens nothing.
"""

from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import argparse  # noqa: E402
import fcntl  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import signal  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402

HARD_MAX_TX_GAIN = 80.0
TX_GAIN_FULL = 89.75
DATASHEET_TX_DBM_AT_FULL = 20.0     # conservative (spec ">10 dBm"), PRISM rf_check TX_MAX_DBM
WORST_COUPLING_DB = 7.7             # 4 cm free space at 5.8 GHz (19.7) - 2 x 3 dBi - 6 dB near field
PEAK_AMPLITUDE = 0.7
TX_CH, RX_CH = 0, 1                 # RF A transmits, RF B receives, as node_app (DEFAULT_UHD_RX_CHANNEL = 1)
LO_OFFSET = 8e6
C_LADDER = (60, 66, 70, 74, 78, 80)
PAIR_DB = 10                        # control pair: TX -10, RX +10
MAX_RX_GAIN = 76.0
JUMP_DB = 3.0                       # measured peak above the prediction by more: the ladder stops
HW_LOCK = "/tmp/ofdm_hw.lock"
STALL_S = 30.0
BLOCK = 1000                        # 0.1 ms at 10 MS/s: the unit of the foreign-signal marking

LOG = {"file": None}


def say(*parts):
    """print, and run.log; a closed stdout (tee killed, terminal gone) is ignored from then on."""

    text = " ".join(str(p) for p in parts)
    if LOG["file"] is not None:
        try:
            LOG["file"].write(text + "\n")
            LOG["file"].flush()
        except OSError:
            pass
    try:
        print(text, flush=True)
    except (BrokenPipeError, OSError):
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass


class Abort(Exception):
    pass


def db10(x):
    return 10 * math.log10(max(float(x), 1e-30))


def quiet_power(x, block=4096, keep=0.8):
    """Mean power of the quietest ``keep`` of the blocks: TX-off noise without Wi-Fi bursts."""

    p = np.abs(x) ** 2
    n = p.size // block
    if n == 0:
        return float(p.mean()) if p.size else 0.0
    b = np.sort(p[: n * block].reshape(n, block).mean(1))
    return float(b[: max(1, int(n * keep))].mean())


def segments(flags):
    """[start, end) sample ranges of consecutive flagged blocks."""

    out, start = [], None
    for i, f in enumerate(list(flags) + [False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append([start * BLOCK, i * BLOCK])
            start = None
    return out


def foreign(x, tx_on):
    """Blocks hit by a foreign signal.

    TX off: power more than 10 dB above the quiet level. TX on: block peak more than twice the median block
    peak of the blocks that carry our bursts; our own OFDM peaks stay within about 1.4 times that."""

    n = x.size // BLOCK
    if n == 0:
        return np.zeros(0, bool)
    blk = x[: n * BLOCK].reshape(n, BLOCK)
    if not tx_on:
        return (np.abs(blk) ** 2).mean(1) > 10 * quiet_power(x)
    pk = np.abs(blk).max(1)
    ours = pk[pk > 0.5 * np.percentile(pk, 90)]
    return pk > 2 * float(np.median(ours))


# --------------------------------------------------------------------------- signals

def ofdm_train(rate: float, n_bursts: int = 24, body_bytes: int = 4000, mcs: int = 17, seed: int = 7):
    """A looped train of v5 bursts, each scaled to peak 0.7, 0.5 ms apart."""

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import common
    from ofdm_link.phy.burst_v5 import encode_burst_v5
    from ofdm_link.phy.mcs_table import mcs_entry

    _, bc = common.resolve([], mcs)
    rng = np.random.default_rng(seed)
    gap = np.zeros(int(0.5e-3 * rate), np.complex64)
    parts, meta = [gap], []
    for _ in range(n_bursts):
        body = rng.integers(0, 256, body_bytes, dtype=np.uint8).tobytes()
        s = int(rng.integers(1, 128))
        x = np.asarray(encode_burst_v5(body, mcs_entry(mcs), bc, scrambler_seed=s).samples, np.complex64)
        x = (x * (PEAK_AMPLITUDE / np.max(np.abs(x)))).astype(np.complex64)
        meta.append({"offset": int(sum(p.size for p in parts)), "length": int(x.size), "seed": s, "body_hex": body.hex()})
        parts += [x, gap]
    return np.concatenate(parts), meta


def tone(rate: float, freq: float = 1e6, amp: float = 0.3, n: int = 100_000):
    """CW at ``freq``; ``n`` must hold whole periods (1 MHz at 10 MS/s: 10 samples)."""

    t = np.arange(n) / rate
    return (amp * np.exp(2j * np.pi * freq * t)).astype(np.complex64)


# --------------------------------------------------------------------------- radios

class UhdRadio:
    def __init__(self, serial: str, rate: float, token):
        import uhd

        self.uhd = uhd
        self.token = token
        from ofdm_message_link.devices import ensure_images_dir, uhd_access_lock

        ensure_images_dir()
        with uhd_access_lock():
            self.u = uhd.usrp.MultiUSRP(f"serial={serial}")
        self.u.set_rx_subdev_spec(uhd.usrp.SubdevSpec("A:A A:B"))
        self.u.set_tx_subdev_spec(uhd.usrp.SubdevSpec("A:A A:B"))
        self.u.set_tx_gain(0.0, TX_CH)
        self.u.set_tx_rate(rate, TX_CH)
        self.u.set_rx_rate(rate, RX_CH)
        self.u.set_tx_antenna("TX/RX", TX_CH)
        self.u.set_rx_antenna("TX/RX", RX_CH)
        self.rate = rate
        sa = uhd.usrp.StreamArgs("fc32", "sc16")
        sa.channels = [TX_CH]
        self.txs = self.u.get_tx_stream(sa)
        sa = uhd.usrp.StreamArgs("fc32", "sc16")
        sa.channels = [RX_CH]
        self.rxs = self.u.get_rx_stream(sa)
        self._tx_thread = None
        self._tx_stop = threading.Event()
        self.tx_on = False
        self.tx_error = None

    def info(self):
        return {"master_clock": self.u.get_master_clock_rate(), "tx_rate": self.u.get_tx_rate(TX_CH), "rx_rate": self.u.get_rx_rate(RX_CH),
                "tx_freq": self.u.get_tx_freq(TX_CH), "rx_freq": self.u.get_rx_freq(RX_CH),
                "tx_bw": self.u.get_tx_bandwidth(TX_CH), "rx_bw": self.u.get_rx_bandwidth(RX_CH),
                "tx_gain": self.u.get_tx_gain(TX_CH), "rx_gain": self.u.get_rx_gain(RX_CH)}

    def tune(self, tx_freq, tx_lo_off, rx_freq, rx_lo_off, tx_bw, rx_bw):
        uhd = self.uhd
        self.u.set_tx_bandwidth(tx_bw, TX_CH)
        self.u.set_rx_bandwidth(rx_bw, RX_CH)
        self.u.set_tx_freq(uhd.types.TuneRequest(tx_freq, tx_lo_off), TX_CH)
        self.u.set_rx_freq(uhd.types.TuneRequest(rx_freq, rx_lo_off), RX_CH)
        time.sleep(0.3)
        return {"tx_lo_locked": bool(self.u.get_tx_sensor("lo_locked", TX_CH).to_bool()),
                "rx_lo_locked": bool(self.u.get_rx_sensor("lo_locked", RX_CH).to_bool())}

    def set_gains(self, txg, rxg):
        if txg > HARD_MAX_TX_GAIN:
            raise Abort(f"TX gain {txg} above {HARD_MAX_TX_GAIN}")
        self.u.set_tx_gain(float(txg), TX_CH)
        self.u.set_rx_gain(float(rxg), RX_CH)

    def zero_tx_gain(self):
        self.u.set_tx_gain(0.0, TX_CH)

    def start_tx(self, buf):
        self.stop_tx()
        self._tx_stop.clear()
        data = np.ascontiguousarray(buf.reshape(1, -1).astype(np.complex64))

        def loop():
            try:
                md = self.uhd.types.TXMetadata()
                md.start_of_burst, md.end_of_burst = True, False
                while not self._tx_stop.is_set():
                    sent = self.txs.send(data, md)
                    if sent != data.shape[1]:
                        raise RuntimeError(f"send took {sent} of {data.shape[1]} samples")
                    md.start_of_burst = False
                md.end_of_burst = True
                self.txs.send(np.zeros((1, 16), np.complex64), md)
            except Exception as e:  # noqa: BLE001 -- reported to the main thread, which aborts
                self.tx_error = repr(e)

        self._tx_thread = threading.Thread(target=loop, daemon=True)
        self._tx_thread.start()
        self.tx_on = True

    def stop_tx(self):
        if self._tx_thread is not None:
            self._tx_stop.set()
            self._tx_thread.join(3.0)
            self._tx_thread = None
        self.tx_on = False

    def capture(self, n):
        uhd = self.uhd
        out = np.zeros(n, np.complex64)
        buf = np.zeros((1, 50_000), np.complex64)
        md = uhd.types.RXMetadata()
        cmd = uhd.types.StreamCMD(uhd.types.StreamMode.num_done)
        cmd.num_samps = n
        cmd.stream_now = True
        self.rxs.issue_stream_cmd(cmd)
        got, errors = 0, {}
        deadline = time.monotonic() + n / self.rate + 2.0
        while got < n and time.monotonic() < deadline:
            k = self.rxs.recv(buf, md, 1.0)
            if md.error_code != uhd.types.RXMetadataErrorCode.none:
                key = str(md.error_code).split(".")[-1]
                errors[key] = errors.get(key, 0) + 1
            take = min(k, n - got)
            out[got:got + take] = buf[0, :take]
            got += take
        if got < n:   # a num_done command that ended early: stop it before the next one
            self.rxs.issue_stream_cmd(uhd.types.StreamCMD(uhd.types.StreamMode.stop_cont))
        return out[:got], errors

    def close(self):
        try:
            self.u.set_tx_gain(0.0, TX_CH)
        finally:
            self.stop_tx()
            del self.txs, self.rxs, self.u


class FakeRadio:
    """Dry run, calibrated to W2's measurement on this B210 (TX 66/RX 60: SNR about 21 dB)."""

    def __init__(self, rate, *, coupling_db=-141.3, noise_db=-109.0, seed=3, overflow_p=0.05, jump_at=0.0,
                 jump_db=0.0, interference=0.0):
        self.rate = rate
        self.rng = np.random.default_rng(seed)
        self.coupling_db = coupling_db      # amplitude of a full-scale TX at TX 0 dB, RX 0 dB, in dBFS
        self.noise_db = noise_db            # noise power at RX 0 dB, dBFS
        self.overflow_p = overflow_p
        self.jump_at, self.jump_db = jump_at, jump_db
        self.interference = interference    # chance per 0.1 ms block of a foreign burst (amplitude 1.0)
        self.txg = self.rxg = 0.0
        self.buf = None
        self.pos = 0
        self.tx_on = False
        self.tx_error = None
        self.cfg = {}

    def info(self):
        return {"fake": True, "master_clock": 4 * self.rate if self.cfg.get("rx_lo_off") else 2 * self.rate,
                "tx_gain": self.txg, "rx_gain": self.rxg, **self.cfg}

    def tune(self, tx_freq, tx_lo_off, rx_freq, rx_lo_off, tx_bw, rx_bw):
        self.cfg = dict(tx_freq=tx_freq, tx_lo_off=tx_lo_off, rx_freq=rx_freq, rx_lo_off=rx_lo_off)
        return {"tx_lo_locked": True, "rx_lo_locked": True}

    def set_gains(self, txg, rxg):
        if txg > HARD_MAX_TX_GAIN:
            raise Abort(f"TX gain {txg} above {HARD_MAX_TX_GAIN}")
        self.txg, self.rxg = float(txg), float(rxg)

    def zero_tx_gain(self):
        self.txg = 0.0

    def start_tx(self, buf):
        self.buf, self.pos, self.tx_on = buf, 0, True

    def stop_tx(self):
        self.tx_on = False

    def capture(self, n):
        errors = {}
        if self.rng.random() < self.overflow_p:
            errors["overflow"] = 1
        noise = 10 ** ((self.noise_db + self.rxg) / 20) * (self.rng.normal(size=n) + 1j * self.rng.normal(size=n)) / np.sqrt(2)
        y = noise.astype(np.complex128)
        if self.tx_on and self.buf is not None:
            idx = (self.pos + np.arange(n)) % self.buf.size
            self.pos = (self.pos + n) % self.buf.size
            x = self.buf[idx].astype(np.complex128)
            same = self.cfg.get("tx_freq") == self.cfg.get("rx_freq")
            if self.cfg.get("tx_lo_off", 0) == 0:
                x = x + 0.02 * np.exp(0.7j) * np.conj(x)                           # TX image in band (-34 dB)
            x = x * (1 - 0.3 * 10 ** ((self.txg - 80) / 10) * np.abs(x) ** 2)       # compression growing with TX gain
            jump = self.jump_db if self.jump_at and self.txg >= self.jump_at else 0.0
            g = 10 ** ((self.coupling_db + self.txg + self.rxg + jump) / 20) * (1.0 if same else 1e-4)
            theta = np.cumsum(self.rng.normal(0, 0.004, n))
            z = g * x * np.exp(1j * theta)
            if self.cfg.get("rx_lo_off", 0) == 0:
                z = z + 0.004 * np.conj(z)                                           # RX image in band (-48 dB)
            y = y + z
        if self.interference:
            for b in np.flatnonzero(self.rng.random(n // BLOCK) < self.interference):
                m = min(2 * BLOCK, n - b * BLOCK)      # full scale at RX 60, follows the RX gain
                y[b * BLOCK:b * BLOCK + m] += 10 ** ((self.rxg - 60) / 20) * np.exp(2j * np.pi * self.rng.random(m))
        y = np.clip(y.real, -1, 1) + 1j * np.clip(y.imag, -1, 1)
        return np.round(y * 2047) / 2047, errors

    def close(self):
        self.tx_on = False


# --------------------------------------------------------------------------- run

class Stop(Exception):
    """The TX ladder ends here (clip, peak above 0.5 or a jump); not an abort."""


class Run:
    def __init__(self, a, train, cw):
        self.a = a
        self.out = Path(a.out).expanduser()
        self.t0 = time.monotonic()
        self.progress = time.monotonic()
        self.radio = None
        self.train, self.cw = train, cw
        self.A = None          # in-band average dBFS = A + txg + rxg (highest seen)
        self.papr_db = 10.0
        self.max_measured_tx = None
        self.fs0_dbm = None    # port dBm at ADC full scale (average power 1.0) = fs0 - rxg
        self.log = None
        self.index = 0
        self.noise_dbfs = {}   # (config, rx gain) -> quiet noise dBFS
        self.noise_file = {}   # (config, rx gain) -> file
        self.signal = None     # what the TX sends now: None, "ofdm", "tone"
        self.cfg = None
        self.survey = {}

    def touch(self):
        self.progress = time.monotonic()

    # ---- safety
    def datasheet_port_peak_dbm(self, txg):
        return DATASHEET_TX_DBM_AT_FULL - (TX_GAIN_FULL - txg) + 20 * math.log10(PEAK_AMPLITUDE) - WORST_COUPLING_DB

    def predict(self, txg, rxg):
        """(port peak dBm upper bound, ADC peak dBFS or None)."""

        if self.A is None:
            return self.datasheet_port_peak_dbm(txg), None
        adc_peak = self.A + txg + rxg + self.papr_db
        if self.fs0_dbm is None:            # ADC level known, port power only from the datasheet
            return self.datasheet_port_peak_dbm(txg), adc_peak
        return adc_peak + self.fs0_dbm - rxg, adc_peak

    def allowed(self, txg, rxg):
        a = self.a
        if txg > min(a.max_tx_gain, HARD_MAX_TX_GAIN):
            return False, "above the TX cap"
        port, adc = self.predict(txg, rxg)
        if self.A is not None and self.fs0_dbm is not None and txg > self.max_measured_tx + 10:
            return False, "more than 10 dB past the last measured TX gain"
        if port > a.port_limit_dbm:
            return False, f"predicted port peak {port:.1f} dBm > {a.port_limit_dbm}"
        if adc is not None and adc > a.adc_peak_dbfs:
            return False, f"predicted ADC peak {adc:.1f} dBFS > {a.adc_peak_dbfs:.1f}"
        return True, f"predicted port peak {port:.1f} dBm"

    def rx_for(self, txg, rx_start):
        """Highest RX gain <= rx_start (6 dB steps, >= --min-rx-gain) whose predicted ADC peak fits."""

        rxg = rx_start
        while rxg >= self.a.min_rx_gain:
            _, adc = self.predict(txg, rxg)
            if adc is None or adc <= self.a.adc_peak_dbfs:
                return rxg
            rxg -= 6
        return None

    def check(self):
        if time.monotonic() - self.t0 > self.a.max_seconds:
            raise Abort("time limit")
        if self.radio is not None and self.radio.tx_error:
            raise Abort(f"TX thread: {self.radio.tx_error}")

    # ---- steps
    def _capture_once(self, txg, rxg, seconds):
        r = self.radio
        r.set_gains(txg, rxg)
        time.sleep(self.a.settle_s)
        n = int(seconds * r.rate)
        x, errors = r.capture(n)
        self.touch()
        problem = [k for k in errors if k != "none"]
        if x.size < n:
            problem.append(f"short {x.size}/{n}")
        return x, errors, problem

    def record(self, label, txg, rxg, *, kind, seconds=None):
        """kind: "noise" or "survey" (TX not streaming), "ofdm", "ofdm_uplink" or "tone"."""

        self.check()
        tx = kind not in ("noise", "survey")
        self.set_signal(None if not tx else ("tone" if kind == "tone" else "ofdm"))
        predicted = None
        if tx:
            ok, why = self.allowed(txg, rxg)
            if not ok and kind != "ofdm_uplink":
                raise Abort(f"{label}: {why}")
            predicted = self.predict(txg, rxg)
        seconds = seconds or self.a.capture_s
        x, errors, problem = self._capture_once(txg if tx else 0.0, rxg, seconds)
        retried = False
        if problem:
            say(f"   {label}: {problem}, recording again")
            retried = True
            x, errors, problem = self._capture_once(txg if tx else 0.0, rxg, seconds)
        self.check()
        self.index += 1
        name = f"step{self.index:02d}_{label}"
        iq = np.empty((x.size, 2), np.int16)
        iq[:, 0] = np.clip(np.round(x.real * 32767), -32768, 32767)
        iq[:, 1] = np.clip(np.round(x.imag * 32767), -32768, 32767)
        np.save(self.out / f"{name}.npy", iq)

        hit = foreign(x, tx)
        mask = np.ones(x.size, bool)
        for s, e in segments(hit):
            mask[s:e] = False
        xc = x[mask] if mask.any() else x[:0]
        p = np.abs(x) ** 2
        n4 = p.size // 4096 * 4096
        blocks = p[:n4].reshape(-1, 4096).mean(1) if n4 else p
        if n4:   # level from the blocks no foreign signal touched
            keep = mask[:n4].reshape(-1, 4096).all(1)
            blocks = blocks[keep] if keep.any() else blocks
        active = blocks > 10 * np.percentile(blocks, 10) if blocks.size else blocks
        if not tx:
            avg_dbfs = db10(quiet_power(x))
        else:
            avg_dbfs = db10(blocks[active].mean() if kind.startswith("ofdm") and active.any() else blocks.mean())
        clipped = np.maximum(np.abs(x.real), np.abs(x.imag)) >= 0.99
        peak_all = float(np.sqrt(p.max())) if p.size else 0.0
        peak_clean = float(np.abs(xc).max()) if xc.size else 0.0
        clip_all = float(clipped.mean()) if x.size else 0.0
        clip_clean = float(clipped[mask].mean()) if mask.any() else 0.0
        rec = {"step": self.index, "file": f"{name}.npy", "label": label, "t": round(time.monotonic() - self.t0, 2),
               "tx_gain": txg if tx else None, "rx_gain": rxg, "config": self.cfg, "tx_signal": kind if tx else None,
               "kind": kind, "avg_dbfs": avg_dbfs, "peak_envelope": peak_all, "peak_envelope_clean": peak_clean,
               "clip_fraction": clip_all, "clip_fraction_clean": clip_clean, "hit_segments": segments(hit),
               "hit_fraction": float(hit.mean()) if hit.size else 0.0, "rx_errors": errors, "samples": int(x.size),
               "retried": retried, "problem": problem}
        if predicted is not None:
            rec["predicted_port_peak_dbm"], rec["predicted_adc_peak_dbfs"] = predicted
        rec["usable"] = not problem and clip_clean == 0.0 and (not tx or peak_clean <= self.a.adc_peak)
        key = (self.cfg["name"], rxg)
        if kind == "noise":
            self.noise_dbfs[key] = avg_dbfs
            self.noise_file[key] = rec["file"]
        elif kind.startswith("ofdm"):
            rec["noise_file"] = self.noise_file.get(key)
        if tx and self.fs0_dbm is not None:
            rec["port_avg_dbm_est"] = avg_dbfs + self.fs0_dbm - rxg
            rec["port_peak_dbm_est"] = db10(peak_all ** 2) + self.fs0_dbm - rxg
        self.log.write(json.dumps(rec) + "\n")
        self.log.flush()
        pred = rec.get("predicted_adc_peak_dbfs")
        say(f"  {name}: TX {rec['tx_gain']} RX {rxg} avg {avg_dbfs:6.1f} dBFS peak {peak_clean:.3f}"
            f"{' (pred ' + format(10 ** (pred / 20), '.3f') + ')' if pred is not None else ''} clip {clip_clean:.4f}"
            f"{'  port~' + format(rec['port_peak_dbm_est'], '.1f') + ' dBm peak' if 'port_peak_dbm_est' in rec else ''}"
            f"{'  foreign ' + format(rec['hit_fraction'], '.1%') if rec['hit_fraction'] else ''}"
            f"{'  NOT USABLE' if not rec['usable'] else ''}{' ' + str(problem) if problem else ''}")
        # port power after the fact, on every TX step; a clipped one only bounds it from below, so the
        # prediction counts too
        if tx:
            limit = self.a.port_limit_dbm + 3
            measured = rec.get("port_peak_dbm_est")
            if measured is not None and measured > limit:
                raise Abort(f"measured port peak {measured:.1f} dBm above {limit} dBm")
            if clip_all > 0 and predicted is not None and predicted[0] > limit:
                raise Abort(f"clipped, and the predicted port peak {predicted[0]:.1f} dBm is above {limit} dBm")
        return rec

    def ladder_check(self, rec):
        """Raise Stop when a ladder step clipped, peaked above 0.5 or jumped above the prediction."""

        if rec["clip_fraction_clean"] > 0:
            raise Stop(f"clipping ({rec['clip_fraction_clean']:.4f} of the samples outside foreign blocks)")
        if rec["peak_envelope_clean"] > self.a.adc_peak:
            raise Stop(f"ADC peak {rec['peak_envelope_clean']:.3f} > {self.a.adc_peak}")
        pred = rec.get("predicted_adc_peak_dbfs")
        if pred is not None and db10(rec["peak_envelope_clean"] ** 2) > pred + JUMP_DB:
            raise Stop(f"peak {db10(rec['peak_envelope_clean'] ** 2):.1f} dBFS is more than {JUMP_DB} dB above "
                       f"the prediction {pred:.1f}")

    def ensure_noise(self, rxg):
        """The TX-off recording of this configuration at this RX gain, made before the step that needs it."""

        if (self.cfg["name"], rxg) not in self.noise_file:
            self.record(f"{self.cfg['name']}_noise_rx{rxg:g}", 0.0, rxg, kind="noise")

    def ofdm(self, label, txg, rxg, kind="ofdm"):
        self.ensure_noise(rxg)
        return self.record(label, txg, rxg, kind=kind)

    def set_signal(self, want):
        r = self.radio
        if want == self.signal and (want is None or r.tx_on):
            return
        r.zero_tx_gain()
        r.stop_tx()
        if want == "ofdm":
            r.start_tx(self.train)
        elif want == "tone":
            r.start_tx(self.cw)
        self.signal = want

    def learn(self, rec):
        """Update the coupling model from a clean OFDM step above the noise."""

        if not rec["usable"] or not rec["config"]["same_freq"] or rec["hit_fraction"] > 0.2:
            return
        noise = self.noise_dbfs.get((rec["config"]["name"], rec["rx_gain"]), -200)
        if rec["avg_dbfs"] < noise + 6:
            return
        A = rec["avg_dbfs"] - rec["tx_gain"] - rec["rx_gain"]
        self.A = A if self.A is None else max(self.A, A)
        self.papr_db = max(self.papr_db, db10(rec["peak_envelope_clean"] ** 2) - rec["avg_dbfs"])
        self.max_measured_tx = max(self.max_measured_tx or 0.0, rec["tx_gain"])

    def config(self, name, *, tx_freq, tx_lo, rx_freq, rx_lo):
        r = self.radio
        self.set_signal(None)
        r.set_gains(0.0, 60.0)
        tx_bw = max(29e6, 2 * abs(tx_lo) * 1.1 + r.rate * 1.1)
        rx_bw = 29e6 if rx_lo else r.rate
        lock = r.tune(tx_freq, tx_lo, rx_freq, rx_lo, tx_bw, rx_bw)
        self.touch()
        self.cfg = {"name": name, "tx_freq": tx_freq, "tx_lo_offset": tx_lo, "rx_freq": rx_freq, "rx_lo_offset": rx_lo,
                    "tx_bw": tx_bw, "rx_bw": rx_bw, "same_freq": tx_freq == rx_freq, **lock, "device": r.info()}
        say(f"== config {name}: TX {tx_freq / 1e6:.3f} MHz (LO {tx_lo / 1e6:+g}), RX {rx_freq / 1e6:.3f} MHz (LO {rx_lo / 1e6:+g}) "
            f"locked TX {lock['tx_lo_locked']} RX {lock['rx_lo_locked']}, master clock {self.cfg['device'].get('master_clock')}")
        if not (lock["tx_lo_locked"] is True and lock["rx_lo_locked"] is True):
            raise Abort(f"LO not locked in {name}: {lock}")

    def do_survey(self):
        a = self.a
        for f in sorted({a.freq, a.u_rx_freq, a.u_tx_freq}):
            self.config(f"S{f / 1e6:.1f}", tx_freq=f, tx_lo=LO_OFFSET, rx_freq=f, rx_lo=0.0)
            rec = self.record(f"survey_{f / 1e6:.1f}", 0.0, 60, kind="survey", seconds=a.survey_s)
            self.survey[f] = {"occupancy": rec["hit_fraction"], "max_envelope": rec["peak_envelope"], "clip": rec["clip_fraction"],
                              "quiet_dbfs": rec["avg_dbfs"], "file": rec["file"], "hit_segments": len(rec["hit_segments"])}
            say(f"   survey {f / 1e6:.1f} MHz: occupancy {rec['hit_fraction']:.2%} (0.1 ms blocks > quiet + 10 dB), largest "
                f"{rec['peak_envelope']:.3f} of full scale, clip {rec['clip_fraction']:.5f}, quiet {rec['avg_dbfs']:.1f} dBFS")
        (self.out / "survey.json").write_text(json.dumps({f"{k / 1e6:.1f}": v for k, v in self.survey.items()}, indent=1))
        occ = self.survey[a.freq]["occupancy"]
        if occ > a.max_occupancy:
            raise Abort(f"{a.freq / 1e6:.1f} MHz is {occ:.0%} busy before any TX (> {a.max_occupancy:.0%}); "
                        f"try the other frequency (--freq) or later")

    def run(self):
        a = self.a
        f = a.freq
        self.do_survey()

        # C: noise and calibration
        self.config("C", tx_freq=f, tx_lo=LO_OFFSET, rx_freq=f, rx_lo=0.0)
        self.ensure_noise(60)
        self.ensure_noise(50)
        n_dbm = -174 + 10 * math.log10(a.rate) + a.nf_db
        step = self.noise_dbfs[("C", 60)] - self.noise_dbfs[("C", 50)]
        if step < 7.0:
            # the RX-60 noise is not the front end's thermal noise: the calibration would read low
            say(f"   noise RX 60 - RX 50 = {step:.1f} dB (< 7): no measured calibration, the datasheet bound stays (TX <= 60)")
        else:
            self.fs0_dbm = n_dbm - self.noise_dbfs[("C", 60)] + 60 + a.cal_margin_db
            say(f"   ADC full scale at RX 60 taken as <= {self.fs0_dbm - 60:.1f} dBm (quiet noise {self.noise_dbfs[('C', 60)]:.1f} dBFS, "
                f"RX 60 - RX 50 {step:.1f} dB, NF {a.nf_db} dB, +{a.cal_margin_db} dB); expected -45 ... -25")

        # C: TX ladder; the RX gain only goes down, chosen from what the step before measured
        rxg, top = 60, None
        for txg in [g for g in C_LADDER if g <= a.max_tx_gain]:
            rx_try = self.rx_for(txg, rxg)
            if rx_try is None:
                say(f"   TX {txg}: ladder ends (no RX gain >= {a.min_rx_gain} keeps the predicted ADC peak <= {a.adc_peak})")
                break
            ok, why = self.allowed(txg, rx_try)
            if not ok:
                say(f"   TX {txg}: ladder ends ({why})")
                break
            rxg = rx_try
            rec = self.ofdm(f"C_ofdm_tx{txg}_rx{rxg}", txg, rxg)
            try:
                self.ladder_check(rec)
            except Stop as e:
                say(f"   TX {txg} RX {rxg}: {e}; the ladder ends, back to "
                    f"{'nothing' if top is None else 'TX %g RX %g' % top}")
                break
            self.learn(rec)
            top = (txg, rxg)
        if top is None:
            raise Abort("no usable TX step")
        t_max, rx_top = top
        say(f"   top step: TX {t_max} RX {rx_top}")
        # RX ladder at the top: the same port signal at lower ADC levels
        for rx_l in (rx_top - 6, rx_top - 12):
            if rx_l >= a.min_rx_gain:
                self.ofdm(f"C_ofdm_tx{t_max}_rx{rx_l}", t_max, rx_l)
        # control pair: the same ADC level with 10 dB less TX drive (and 10 dB less port power)
        t_low, rx_high = t_max - PAIR_DB, rx_top + PAIR_DB
        if t_low >= C_LADDER[0] and rx_high <= MAX_RX_GAIN:
            self.ofdm(f"C_pair_tx{t_low}_rx{rx_high}", t_low, rx_high)
        else:
            say(f"   control pair skipped (TX {t_low} / RX {rx_high} out of range)")
        self.record(f"C_tone_tx{t_max}_rx{rx_top}", t_max, rx_top, kind="tone")

        # E: TX image only
        self.config("E", tx_freq=f, tx_lo=0.0, rx_freq=f, rx_lo=LO_OFFSET)
        self.ofdm(f"E_ofdm_tx{t_max}_rx{rx_top}", t_max, rx_top)
        self.record(f"E_tone_tx{t_max}_rx{rx_top}", t_max, rx_top, kind="tone")

        # D: both images
        self.config("D", tx_freq=f, tx_lo=0.0, rx_freq=f, rx_lo=0.0)
        self.ofdm(f"D_ofdm_tx{t_max}_rx{rx_top}", t_max, rx_top)

        # U: the vehicle's own uplink as noise in its downlink receiver
        self.config("U", tx_freq=a.u_tx_freq, tx_lo=LO_OFFSET, rx_freq=a.u_rx_freq, rx_lo=0.0)
        for txg in sorted({min(70, t_max), t_max}):
            port, _ = self.predict(txg, 60)
            if port > a.port_limit_dbm:
                say(f"   uplink TX {txg}: skipped (predicted port {port:.1f} dBm)")
                continue
            self.ofdm(f"U_ofdm_tx{txg}_rx60", txg, 60, kind="ofdm_uplink")
        self.set_signal(None)

    def cleanup(self):
        r = self.radio
        if r is None:
            return
        try:
            r.zero_tx_gain()
        except Exception as e:  # noqa: BLE001
            say("cleanup: TX gain 0 failed:", e)
        try:
            r.stop_tx()
            r.set_gains(0.0, 60.0)
            time.sleep(0.2)
            x, _ = r.capture(int(0.05 * r.rate))
            lvl = db10(quiet_power(x)) if x.size else None
            ref = self.noise_dbfs.get(((self.cfg or {}).get("name"), 60))
            say(f"cleanup: TX stream ended, TX gain 0; RX level after stop {lvl if lvl is None else round(lvl, 1)} dBFS "
                f"(TX-off noise at RX 60 here: {ref if ref is None else round(ref, 1)})")
            if self.log:
                self.log.write(json.dumps({"cleanup": True, "rx_level_after_stop_dbfs": lvl, "noise_rx60_dbfs": ref,
                                           "t": round(time.monotonic() - self.t0, 2)}) + "\n")
                self.log.flush()
        except Exception as e:  # noqa: BLE001
            say("cleanup: check failed:", e)
        finally:
            try:
                r.close()
            finally:
                self.radio = None
                say("cleanup: device released")


def node_running() -> list[str]:
    out = subprocess.run(["pgrep", "-af", "ofdm_message_link.node_app"], capture_output=True, text=True).stdout.splitlines()
    mine = {str(os.getpid()), str(os.getppid())}
    return [line for line in out if line.split()[0] not in mine and "pgrep" not in line]


def take_hw_lock(path):
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise SystemExit(f"{path} is held (the node's guard or another hardware job): nothing opened") from None
    return handle


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--serial", default="3150380")
    ap.add_argument("--rate", type=float, default=10e6)
    ap.add_argument("--freq", type=float, default=5766.5e6, help="C, E, D: TX and RX on this frequency")
    ap.add_argument("--u-tx-freq", type=float, default=5766.5e6, help="U: the vehicle's uplink")
    ap.add_argument("--u-rx-freq", type=float, default=5816.5e6, help="U: the vehicle's downlink receiver")
    ap.add_argument("--max-tx-gain", type=float, default=80.0)
    ap.add_argument("--min-rx-gain", type=float, default=30.0)
    ap.add_argument("--port-limit-dbm", type=float, default=-20.0)
    ap.add_argument("--adc-peak", type=float, default=0.5, help="highest ADC peak envelope, of full scale")
    ap.add_argument("--nf-db", type=float, default=12.0)
    ap.add_argument("--cal-margin-db", type=float, default=10.0)
    ap.add_argument("--capture-s", type=float, default=0.3)
    ap.add_argument("--survey-s", type=float, default=2.0)
    ap.add_argument("--max-occupancy", type=float, default=0.3)
    ap.add_argument("--settle-s", type=float, default=0.2)
    ap.add_argument("--max-seconds", type=float, default=300.0)
    ap.add_argument("--hw-lock", default=None, help=f"default {HW_LOCK} with RF; none in a dry run unless given")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--fake-overflow", type=float, default=0.05, help="dry run: chance of an overflow per capture")
    ap.add_argument("--fake-jump-at", type=float, default=0.0, help="dry run: from this TX gain on the level jumps")
    ap.add_argument("--fake-jump-db", type=float, default=0.0)
    ap.add_argument("--fake-interference", type=float, default=0.0, help="dry run: chance per 0.1 ms of a foreign burst")
    ap.add_argument("--fake-hang-at", type=int, default=0, help="dry run: the main thread hangs at this step (watchdog test)")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--enable-rf", action="store_true")
    ap.add_argument("--acknowledgement", default="")
    a = ap.parse_args()
    a.adc_peak_dbfs = 20 * math.log10(a.adc_peak)
    if a.max_tx_gain > HARD_MAX_TX_GAIN:
        raise SystemExit(f"--max-tx-gain above {HARD_MAX_TX_GAIN} is not allowed")
    if (a.fake_hang_at or a.fake_jump_at or a.fake_interference) and not a.dry_run:
        raise SystemExit("--fake-* options are for the dry run")
    if a.plan:
        print("datasheet bound of the port peak (dBm) per TX gain, limit", a.port_limit_dbm)
        for g in (55, 60, 66, 70, 74, 78, 80):
            print(f"  TX {g}: {DATASHEET_TX_DBM_AT_FULL - (TX_GAIN_FULL - g) + 20 * math.log10(PEAK_AMPLITUDE) - WORST_COUPLING_DB:6.1f}")
        print(f"S: survey {sorted({a.freq, a.u_rx_freq, a.u_tx_freq})} Hz, {a.survey_s} s each, TX off."
              f" C at {a.freq / 1e6:.1f} MHz: TX-off RX 60/50; OFDM TX {[g for g in C_LADDER if g <= a.max_tx_gain]} (RX only lowered,"
              f" ADC peak <= {a.adc_peak}); RX -6/-12 at the top; pair TX -{PAIR_DB}/RX +{PAIR_DB}; tone."
              " E: OFDM and tone at the top. D: OFDM at the top. U: uplink OFDM TX 70 and top."
              " A TX-off recording before the first step of each (config, RX gain).")
        return 0

    token = None
    if not a.dry_run:
        from ofdm_message_link.options import RF_ACKNOWLEDGEMENT

        if not a.enable_rf or a.acknowledgement != RF_ACKNOWLEDGEMENT:
            raise SystemExit(f"transmitting needs --enable-rf and --acknowledgement {RF_ACKNOWLEDGEMENT!r}")
        busy = node_running()
        if busy:
            raise SystemExit("a node_app is running (the resident link?); stop it first:\n  " + "\n  ".join(busy))
        from ofdm_link.radio import acknowledge_rf_transmission

        token = acknowledge_rf_transmission(a.acknowledgement)
    lock_path = a.hw_lock or (None if a.dry_run else HW_LOCK)
    hw = take_hw_lock(lock_path) if lock_path else None

    out = Path(a.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    LOG["file"] = open(out / "run.log", "a")
    train, bursts = ofdm_train(a.rate)
    np.save(out / "tx_train.npy", train)
    (out / "tx_bursts.json").write_text(json.dumps(bursts))
    run = Run(a, train, tone(a.rate))
    run.log = open(out / "steps.jsonl", "a")
    meta = {"args": vars(a), "started": time.strftime("%Y-%m-%d %H:%M:%S"), "host": os.uname().nodename, "hw_lock": lock_path,
            "limits": ["TX and RX share the B210 reference: no CFO/SFO, close-in phase noise partly cancels (two radios have more)",
                       "antennas centimetres apart: near-field coupling, not the link's channel",
                       "C has the TX image 16 MHz out of band (as deployed); E has only the TX image in band; D has both",
                       "control pair: same ADC level, but 10 dB less port power too; the low-TX one is closer to thermal noise"]}

    def write_meta(code):
        meta.update(ended=time.strftime("%Y-%m-%d %H:%M:%S"), exit_code=code,
                    noise_dbfs={f"{k[0]}_rx{k[1]:g}": v for k, v in run.noise_dbfs.items()},
                    fs0_dbm=run.fs0_dbm, coupling_A_dbfs=run.A, papr_db=run.papr_db,
                    survey={f"{k / 1e6:.1f}": v for k, v in run.survey.items()})
        (out / "meta.json").write_text(json.dumps(meta, indent=1, default=str))

    def on_signal(signum, _frame):
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
            signal.signal(s, signal.SIG_IGN)
        raise Abort(f"signal {signal.Signals(signum).name}")

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
        signal.signal(s, on_signal)
    signal.alarm(int(a.max_seconds) + 5)

    def watchdog():
        while True:
            time.sleep(0.5)
            now = time.monotonic()
            stalled = now - run.progress > STALL_S
            if stalled or now - run.t0 > a.max_seconds + 20:
                why = f"no progress for {now - run.progress:.0f} s" if stalled else "past the time limit"
                try:
                    if run.radio is not None:
                        run.radio.zero_tx_gain()
                        run.radio.stop_tx()
                except Exception:  # noqa: BLE001
                    pass
                say(f"watchdog: {why}: TX gain 0, hard exit")
                try:
                    run.log.write(json.dumps({"watchdog": why, "t": round(now - run.t0, 2)}) + "\n")
                    run.log.flush()
                    write_meta(3)
                finally:
                    os._exit(3)

    code = 0
    try:
        if a.dry_run:
            run.radio = FakeRadio(a.rate, overflow_p=a.fake_overflow, jump_at=a.fake_jump_at, jump_db=a.fake_jump_db,
                                  interference=a.fake_interference)
        else:
            run.radio = UhdRadio(a.serial, a.rate, token)
        run.touch()
        threading.Thread(target=watchdog, daemon=True).start()
        if a.fake_hang_at:
            orig = run.record

            def hanging(*args, **kw):
                if run.index + 1 >= a.fake_hang_at:
                    time.sleep(3600)
                return orig(*args, **kw)

            run.record = hanging
        write_meta(None)
        run.run()
        say("done")
    except Abort as e:
        say("ABORT:", e)
        code = 2
    except Exception as e:  # noqa: BLE001
        say("ERROR:", repr(e))
        code = 1
    finally:
        signal.alarm(0)
        run.cleanup()
        write_meta(code)
        if hw is not None:
            hw.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
