#!/usr/bin/env python3
"""Self-loop IQ recording on one B210 (RF A transmits, RF B receives) for the SINR-ceiling analysis.

What it records (each step one ``.npy`` of int16 I/Q, full scale 32767, as the
2026-11-11 captures, plus a line in ``steps.jsonl``):

  P0 noise    TX not streaming; RX gain 60, 50, 40: additive noise per carrier.
  P1 C        "as deployed": TX LO 8 MHz off the carrier (TX image out of band), RX LO on
              the carrier.  OFDM (MCS 17, peak 0.7 per burst) TX-gain ladder from 30 dB up
              (RX gain lowered when the ADC would get too full), then an RX-gain ladder at
              the reference TX gain.  -> floor vs TX gain (TX nonlinearity), RX image,
              phase noise, ADC level.
  P2 E        TX LO on the carrier, RX LO 8 MHz off: only the TX image is in band.
  P3 D        both LOs on the carrier: TX + RX images together.
  P4 tone     CW at +1 MHz (amplitude 0.3) in C and E: phase-noise PSD, images, LO leakage.
  P5 uplink   OFDM on the uplink frequency (5766.5 MHz, TX LO 8 MHz off), RX on the downlink
              frequency: the node's own transmission as noise in its receiver (FDD leakage).

Limits of a self loop (written into meta.json too): TX and RX share the 40 MHz
reference, so there is no CFO/SFO between them and the close-in phase noise
that both synthesizers take from the reference cancels (the two-radio link
has more phase noise than measured here); the antennas are centimetres apart.

Safety (all hard limits, any violation stops TX and exits):
* TX gain <= 80 (``--max-tx-gain`` can only lower it); RF needs ``--enable-rf`` and
  the repository's exact acknowledgement phrase (acknowledge_rf_transmission).
* RX port power: B210 RX maximum input -15 dBm (Ettus manual; the KB says 0 dBm,
  the lower value is used); a step is refused if its predicted peak port power is
  above ``--port-limit-dbm`` (-20).  Before anything is measured the prediction is the
  datasheet bound (TX >10 dBm, taken as 20 dBm at 89.75 dB as in PRISM rf_check, minus
  a 7.7 dB worst-case antenna coupling), which allows TX <= 57.  Above that, the
  measured in-band level of the previous steps is extrapolated (never more than
  10 dB past a measured TX gain) and converted to dBm with an upper-bound ADC
  calibration from the TX-off noise (NF 12 dB assumed + 10 dB margin).  A measured
  step above the limit + 3 dB aborts.
* Every way out -- normal end, Ctrl-C, SIGTERM, an exception, the ``--max-seconds``
  alarm -- runs the same cleanup: TX gain 0, TX stream ended (end of burst), RX
  stopped, device released; a watchdog thread hard-exits 20 s after the limit.
  Before releasing, a short RX capture checks that the in-band level fell back.
* Refuses to start while a node_app / link_boot (the resident link) runs, unless --dry-run.

``--dry-run`` replaces the USRP with a simulated one (coupling, IQ imbalance,
phase noise, clipping) and runs every step, decision and file write; no UHD.
``--plan`` prints the planned steps and the datasheet bound, opens nothing.

usage (GB10):
  PYTHONPATH=src python experiments/rx_ceiling/gb10_capture.py --out ~/Desktop/prism/lotus_rx_v2/ceiling_YYYYMMDD_HHMM \\
      --enable-rf --acknowledgement 'I acknowledge that this process will transmit RF'
"""

from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import argparse  # noqa: E402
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
RX_MAX_INPUT_DBM = -15.0
PEAK_AMPLITUDE = 0.7
TX_CH, RX_CH = 0, 1                 # RF A transmits, RF B receives, as node_app (DEFAULT_UHD_RX_CHANNEL = 1)
LO_OFFSET = 8e6


class Abort(Exception):
    pass


def db10(x):
    return 10 * math.log10(max(x, 1e-30))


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
    for i in range(n_bursts):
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
        self.rx_on = False
        self._rx_lock = threading.Lock()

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
        return {"tx_lo_locked": str(self.u.get_tx_sensor("lo_locked", TX_CH)), "rx_lo_locked": str(self.u.get_rx_sensor("lo_locked", RX_CH))}

    def set_gains(self, txg, rxg):
        if txg > HARD_MAX_TX_GAIN:
            raise Abort(f"TX gain {txg} above {HARD_MAX_TX_GAIN}")
        self.u.set_tx_gain(float(txg), TX_CH)
        self.u.set_rx_gain(float(rxg), RX_CH)

    def start_tx(self, buf):
        self.stop_tx()
        self._tx_stop.clear()
        data = np.ascontiguousarray(buf.reshape(1, -1).astype(np.complex64))

        def loop():
            md = self.uhd.types.TXMetadata()
            md.start_of_burst, md.end_of_burst = True, False
            while not self._tx_stop.is_set():
                self.txs.send(data, md)
                md.start_of_burst = False
            md.end_of_burst = True
            self.txs.send(np.zeros((1, 16), np.complex64), md)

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
                errors[str(md.error_code)] = errors.get(str(md.error_code), 0) + 1
            take = min(k, n - got)
            out[got:got + take] = buf[0, :take]
            got += take
        return out[:got], errors

    def close(self):
        try:
            self.u.set_tx_gain(0.0, TX_CH)
        finally:
            self.stop_tx()
            del self.txs, self.rxs, self.u


class FakeRadio:
    """Dry run: coupling + TX/RX IQ imbalance + phase noise + noise + 12-bit clipping."""

    def __init__(self, serial, rate, token, coupling_db=-120.0, seed=3):
        self.rate = rate
        self.rng = np.random.default_rng(seed)
        self.coupling_db = coupling_db      # dBFS of a full-scale TX at TX 0 dB, RX 0 dB
        self.txg = self.rxg = 0.0
        self.buf = None
        self.pos = 0
        self.tx_on = False
        self.cfg = {}

    def info(self):
        return {"fake": True, "tx_gain": self.txg, "rx_gain": self.rxg, **self.cfg}

    def tune(self, tx_freq, tx_lo_off, rx_freq, rx_lo_off, tx_bw, rx_bw):
        self.cfg = dict(tx_freq=tx_freq, tx_lo_off=tx_lo_off, rx_freq=rx_freq, rx_lo_off=rx_lo_off)
        return {"tx_lo_locked": "fake", "rx_lo_locked": "fake"}

    def set_gains(self, txg, rxg):
        if txg > HARD_MAX_TX_GAIN:
            raise Abort(f"TX gain {txg} above {HARD_MAX_TX_GAIN}")
        self.txg, self.rxg = float(txg), float(rxg)

    def start_tx(self, buf):
        self.buf, self.pos, self.tx_on = buf, 0, True

    def stop_tx(self):
        self.tx_on = False

    def capture(self, n):
        noise = 10 ** ((-110 + self.rxg) / 20) * (self.rng.normal(size=n) + 1j * self.rng.normal(size=n)) / np.sqrt(2)
        y = noise.astype(np.complex128)
        if self.tx_on and self.buf is not None:
            idx = (self.pos + np.arange(n)) % self.buf.size
            self.pos = (self.pos + n) % self.buf.size
            x = self.buf[idx].astype(np.complex128)
            same = self.cfg.get("tx_freq") == self.cfg.get("rx_freq")
            if self.cfg.get("tx_lo_off", 0) == 0:
                x = x + 0.02 * np.exp(0.7j) * np.conj(x)               # TX image in band
            x = x * (1 - 0.05 * np.abs(x) ** 2)                          # mild compression
            g = 10 ** ((self.coupling_db + self.txg + self.rxg) / 20) * (1.0 if same else 1e-4)
            theta = np.cumsum(self.rng.normal(0, 0.004, n))
            z = g * x * np.exp(1j * theta)
            if self.cfg.get("rx_lo_off", 0) == 0:
                z = z + 0.004 * np.conj(z)                               # RX image in band
            y = y + z
        y = np.clip(y.real, -1, 1) + 1j * np.clip(y.imag, -1, 1)
        return np.round(y * 2047) / 2047, {}

    def close(self):
        self.tx_on = False


# --------------------------------------------------------------------------- run

class Run:
    def __init__(self, a):
        self.a = a
        self.out = Path(a.out).expanduser()
        self.t0 = time.monotonic()
        self.radio = None
        self.steps = []
        self.A = None          # dBFS of in-band average = A + txg + rxg (worst seen)
        self.papr_db = 10.0
        self.max_measured_tx = None
        self.fs0_dbm = None    # port dBm at ADC full scale (average power 1.0) = fs0 - rxg
        self.log = None
        self.index = 0

    # ---- safety
    def datasheet_port_peak_dbm(self, txg):
        return DATASHEET_TX_DBM_AT_FULL - (TX_GAIN_FULL - txg) + 20 * math.log10(PEAK_AMPLITUDE) - WORST_COUPLING_DB

    def predict(self, txg, rxg):
        """(port peak dBm upper bound, ADC peak dBFS) for a step; None where unknown."""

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
        if self.A is None or self.fs0_dbm is None:
            if port > a.port_limit_dbm:
                return False, f"datasheet bound {port:.1f} dBm > {a.port_limit_dbm}"
            if adc is not None and adc > a.adc_peak_dbfs:
                return False, f"predicted ADC peak {adc:.1f} dBFS > {a.adc_peak_dbfs}"
            return True, f"datasheet bound {port:.1f} dBm"
        if self.max_measured_tx is not None and txg > self.max_measured_tx + 10:
            return False, "more than 10 dB past the last measured TX gain"
        if port > a.port_limit_dbm:
            return False, f"predicted port peak {port:.1f} dBm > {a.port_limit_dbm}"
        if adc is not None and adc > a.adc_peak_dbfs:
            return False, f"predicted ADC peak {adc:.1f} dBFS > {a.adc_peak_dbfs}"
        return True, f"predicted port peak {port:.1f} dBm, ADC peak {adc:.1f} dBFS"

    def rx_for(self, txg, rx_start):
        """Highest RX gain <= rx_start (6 dB steps, >= --min-rx-gain) whose predicted ADC peak fits."""

        rxg = rx_start
        while rxg >= self.a.min_rx_gain:
            _, adc = self.predict(txg, rxg)
            if adc is None or adc <= self.a.adc_peak_dbfs:
                return rxg
            rxg -= 6
        return None

    def check_time(self):
        if time.monotonic() - self.t0 > self.a.max_seconds:
            raise Abort("time limit")

    # ---- steps
    def record(self, label, txg, rxg, *, tx_signal, config, ofdm=True):
        self.check_time()
        r = self.radio
        r.set_gains(txg if tx_signal is not None else 0.0, rxg)
        time.sleep(self.a.settle_s)
        x, errors = r.capture(int(self.a.capture_s * r.rate))
        self.index += 1
        name = f"step{self.index:02d}_{label}"
        iq = np.empty((x.size, 2), np.int16)
        iq[:, 0] = np.clip(np.round(x.real * 32767), -32768, 32767)
        iq[:, 1] = np.clip(np.round(x.imag * 32767), -32768, 32767)
        np.save(self.out / f"{name}.npy", iq)
        p = np.abs(x) ** 2
        n4 = p.size // 4096 * 4096
        blocks = p[:n4].reshape(-1, 4096).mean(1)
        active = blocks > 10 * np.percentile(blocks, 10)
        avg_dbfs = db10(blocks[active].mean() if ofdm and active.any() else blocks.mean())
        peak = float(np.max(np.maximum(np.abs(x.real), np.abs(x.imag))))
        clip = float(np.mean(np.maximum(np.abs(x.real), np.abs(x.imag)) >= 0.99))
        rec = {"step": self.index, "file": f"{name}.npy", "label": label, "t": round(time.monotonic() - self.t0, 2), "tx_gain": txg if tx_signal is not None else None,
               "rx_gain": rxg, "config": config, "avg_dbfs": avg_dbfs, "peak": peak, "clip_fraction": clip, "rx_errors": errors,
               "tx_signal": tx_signal}
        if tx_signal is not None and self.fs0_dbm is not None:
            rec["port_avg_dbm_est"] = avg_dbfs + self.fs0_dbm - rxg
            rec["port_peak_dbm_est"] = 20 * math.log10(max(peak, 1e-9) * math.sqrt(2)) + self.fs0_dbm - rxg
        self.log.write(json.dumps(rec) + "\n")
        self.log.flush()
        print(f"  {name}: TX {rec['tx_gain']} RX {rxg} avg {avg_dbfs:6.1f} dBFS peak {peak:.2f} clip {clip:.4f}"
              f"{'  port~' + format(rec.get('port_peak_dbm_est'), '.1f') + ' dBm peak' if 'port_peak_dbm_est' in rec else ''}", flush=True)
        return rec

    def learn(self, rec):
        """Update the coupling model from a clean OFDM step well above the noise."""

        if rec["tx_gain"] is None or rec["clip_fraction"] > 0 or rec["config"]["same_freq"] is False:
            return
        if rec["avg_dbfs"] < self.noise_dbfs.get(rec["rx_gain"], -200) + 15:
            return
        A = rec["avg_dbfs"] - rec["tx_gain"] - rec["rx_gain"]
        self.A = A if self.A is None else max(self.A, A)
        papr = 20 * math.log10(max(rec["peak"], 1e-9) * math.sqrt(2)) - rec["avg_dbfs"]
        self.papr_db = max(self.papr_db, papr)
        self.max_measured_tx = max(self.max_measured_tx or 0.0, rec["tx_gain"])
        if self.fs0_dbm is not None:
            port = rec["avg_dbfs"] + self.papr_db + self.fs0_dbm - rec["rx_gain"]
            if port > self.a.port_limit_dbm + 3:
                raise Abort(f"measured port peak {port:.1f} dBm above the limit")

    def config(self, name, *, tx_freq, tx_lo, rx_freq, rx_lo):
        r = self.radio
        r.stop_tx()
        r.set_gains(0.0, 60.0)
        tx_bw = max(29e6, 2 * abs(tx_lo) * 1.1 + r.rate * 1.1)
        rx_bw = 29e6 if rx_lo else r.rate
        lock = r.tune(tx_freq, tx_lo, rx_freq, rx_lo, tx_bw, rx_bw)
        cfg = {"name": name, "tx_freq": tx_freq, "tx_lo_offset": tx_lo, "rx_freq": rx_freq, "rx_lo_offset": rx_lo, "tx_bw": tx_bw, "rx_bw": rx_bw,
               "same_freq": tx_freq == rx_freq, **lock}
        print(f"== config {name}: TX {tx_freq / 1e6:.3f} MHz (LO {tx_lo / 1e6:+g}), RX {rx_freq / 1e6:.3f} MHz (LO {rx_lo / 1e6:+g}) {lock}", flush=True)
        return cfg

    def run(self):
        a = self.a
        self.out.mkdir(parents=True, exist_ok=True)
        self.log = open(self.out / "steps.jsonl", "a")
        train, bursts = ofdm_train(a.rate)
        np.save(self.out / "tx_train.npy", train)
        (self.out / "tx_bursts.json").write_text(json.dumps(bursts))
        cw = tone(a.rate)
        f_dl, f_ul = a.rx_freq, a.uplink_freq
        self.noise_dbfs = {}

        # P0: noise, TX not streaming
        cfg = self.config("C", tx_freq=f_dl, tx_lo=LO_OFFSET, rx_freq=f_dl, rx_lo=0.0)
        for rxg in (60, 50, 40):
            rec = self.record(f"noise_rx{rxg}", 0.0, rxg, tx_signal=None, config=cfg, ofdm=False)
            self.noise_dbfs[rxg] = rec["avg_dbfs"]
        # ADC calibration, upper bound: noise in dBm with NF 12 dB, plus a margin
        n_dbm = -174 + 10 * math.log10(a.rate) + a.nf_db
        step = self.noise_dbfs[60] - self.noise_dbfs[50]
        if step < 7.0:
            # the RX-60 noise is not the front end's thermal noise: the calibration would read low
            print(f"   noise RX 60 - RX 50 = {step:.1f} dB (< 7): no measured calibration, the datasheet bound stays (TX <= 60)")
        else:
            self.fs0_dbm = n_dbm - self.noise_dbfs[60] + 60 + a.cal_margin_db
            print(f"   ADC full scale at RX 60 taken as <= {self.fs0_dbm - 60:.1f} dBm (noise {self.noise_dbfs[60]:.1f} dBFS, "
                  f"RX 60 - RX 50 {step:.1f} dB, NF {a.nf_db} dB, +{a.cal_margin_db} dB)")

        # P1: TX ladder, deployed-like
        self.radio.start_tx(train)
        ladder = [g for g in range(30, 81, 5) if g <= a.max_tx_gain]
        rxg = 60
        t_ref, t_max, rx_at_max = None, None, None
        for txg in ladder:
            rx_try = self.rx_for(txg, rxg)
            if rx_try is None:
                print(f"   TX {txg}: stop (no RX gain >= {a.min_rx_gain} keeps the ADC in range)")
                break
            ok, why = self.allowed(txg, rx_try)
            if not ok:
                print(f"   TX {txg}: stop ({why})")
                break
            rxg = rx_try
            rec = self.record(f"C_ofdm_tx{txg}_rx{rxg}", txg, rxg, tx_signal="ofdm", config=cfg)
            self.learn(rec)
            if rxg == 60:
                t_ref = txg
            t_max, rx_at_max = txg, rxg
        if t_ref is None:
            raise Abort("no usable TX step at RX 60")
        # RX ladder at the reference TX gain (RX input fixed, ADC level changes)
        for rx_l in (54, 48, 42):
            self.record(f"C_ofdm_tx{t_ref}_rx{rx_l}", t_ref, rx_l, tx_signal="ofdm", config=cfg)
        # tone in C
        self.radio.start_tx(cw)
        self.record(f"C_tone_tx{t_ref}_rx60", t_ref, 60, tx_signal="tone", config=cfg, ofdm=False)
        if t_max != t_ref:
            self.record(f"C_tone_tx{t_max}_rx{rx_at_max}", t_max, rx_at_max, tx_signal="tone", config=cfg, ofdm=False)

        # P2: TX image only
        cfg = self.config("E", tx_freq=f_dl, tx_lo=0.0, rx_freq=f_dl, rx_lo=LO_OFFSET)
        self.radio.start_tx(train)
        self.record(f"E_ofdm_tx{t_ref}_rx60", t_ref, 60, tx_signal="ofdm", config=cfg)
        if t_max != t_ref:
            self.record(f"E_ofdm_tx{t_max}_rx{rx_at_max}", t_max, rx_at_max, tx_signal="ofdm", config=cfg)
        self.radio.start_tx(cw)
        self.record(f"E_tone_tx{t_ref}_rx60", t_ref, 60, tx_signal="tone", config=cfg, ofdm=False)

        # P3: both images
        cfg = self.config("D", tx_freq=f_dl, tx_lo=0.0, rx_freq=f_dl, rx_lo=0.0)
        self.radio.start_tx(train)
        self.record(f"D_ofdm_tx{t_ref}_rx60", t_ref, 60, tx_signal="ofdm", config=cfg)

        # P5: own uplink as noise in the downlink receiver; the port sees the uplink
        # with about the same coupling as the downlink, so the same port bound applies
        cfg = self.config("U", tx_freq=f_ul, tx_lo=LO_OFFSET, rx_freq=f_dl, rx_lo=0.0)
        self.radio.start_tx(train)
        for txg in sorted({t_ref, min(t_ref + 10, t_max), t_max}):
            port, _ = self.predict(txg, 60)
            if port > a.port_limit_dbm:
                print(f"   uplink TX {txg}: skipped (predicted port {port:.1f} dBm)")
                continue
            self.record(f"U_ofdm_tx{txg}_rx60", txg, 60, tx_signal="ofdm_uplink", config=cfg)
        self.radio.stop_tx()
        self.record("U_txoff_rx60", 0.0, 60, tx_signal=None, config=cfg, ofdm=False)

    def cleanup(self):
        r = self.radio
        if r is None:
            return
        try:
            r.set_gains(0.0, 60.0)
        except Exception as e:  # noqa: BLE001
            print("cleanup: set gain failed:", e)
        try:
            r.stop_tx()
            time.sleep(0.2)
            x, _ = r.capture(int(0.02 * r.rate))
            lvl = db10(float(np.mean(np.abs(x) ** 2))) if x.size else None
            print(f"cleanup: TX stream ended, TX gain 0; RX level after stop {lvl if lvl is None else round(lvl, 1)} dBFS "
                  f"(noise at RX 60 was {getattr(self, 'noise_dbfs', {}).get(60)})", flush=True)
            if self.log:
                self.log.write(json.dumps({"cleanup": True, "rx_level_after_stop_dbfs": lvl, "t": round(time.monotonic() - self.t0, 2)}) + "\n")
                self.log.flush()
        except Exception as e:  # noqa: BLE001
            print("cleanup: check failed:", e)
        finally:
            try:
                r.close()
            finally:
                self.radio = None
                print("cleanup: device released", flush=True)


def resident_running() -> list[str]:
    out = subprocess.run(["pgrep", "-af", "ofdm_message_link.node_app|link_boot.py serve|gb10_capture.py"],
                         capture_output=True, text=True).stdout.splitlines()
    mine = {str(os.getpid()), str(os.getppid())}
    return [line for line in out if line.split()[0] not in mine]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--serial", default="3150380")
    ap.add_argument("--rate", type=float, default=10e6)
    ap.add_argument("--rx-freq", type=float, default=5816.5e6)
    ap.add_argument("--uplink-freq", type=float, default=5766.5e6)
    ap.add_argument("--max-tx-gain", type=float, default=80.0)
    ap.add_argument("--min-rx-gain", type=float, default=30.0)
    ap.add_argument("--port-limit-dbm", type=float, default=-20.0)
    ap.add_argument("--adc-peak-dbfs", type=float, default=-4.0, help="highest predicted ADC peak (0.63 of full scale)")
    ap.add_argument("--nf-db", type=float, default=12.0)
    ap.add_argument("--cal-margin-db", type=float, default=10.0)
    ap.add_argument("--capture-s", type=float, default=0.2)
    ap.add_argument("--settle-s", type=float, default=0.2)
    ap.add_argument("--max-seconds", type=float, default=600.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--enable-rf", action="store_true")
    ap.add_argument("--acknowledgement", default="")
    a = ap.parse_args()
    if a.max_tx_gain > HARD_MAX_TX_GAIN:
        raise SystemExit(f"--max-tx-gain above {HARD_MAX_TX_GAIN} is not allowed")
    run = Run(a)
    if a.plan:
        print("datasheet bound of the port peak (dBm) per TX gain, limit", a.port_limit_dbm)
        for g in range(30, 81, 5):
            print(f"  TX {g}: {run.datasheet_port_peak_dbm(g):6.1f}")
        print("steps: P0 noise RX 60/50/40; P1 C ladder 30..80 (5 dB, RX lowered by 6 dB as needed) + RX 54/48/42 at T_ref + tone;"
              " P2 E (TX image) OFDM T_ref, T_max + tone; P3 D OFDM T_ref; P5 uplink T_ref..T_max + TX off")
        return 0
    if a.dry_run:
        radio = FakeRadio(a.serial, a.rate, None)
    else:
        from ofdm_message_link.options import RF_ACKNOWLEDGEMENT

        if not a.enable_rf or a.acknowledgement != RF_ACKNOWLEDGEMENT:
            raise SystemExit(f"transmitting needs --enable-rf and --acknowledgement {RF_ACKNOWLEDGEMENT!r}")
        busy = resident_running()
        if busy:
            raise SystemExit("the resident link (or another capture) is running; stop it first:\n  " + "\n  ".join(busy))
        from ofdm_link.radio import acknowledge_rf_transmission

        token = acknowledge_rf_transmission(a.acknowledgement)
        radio = None

    def on_signal(signum, _frame):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise Abort(f"signal {signum}")

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGALRM, on_signal)
    signal.alarm(int(a.max_seconds) + 5)

    def watchdog():
        time.sleep(a.max_seconds + 20)
        print("watchdog: hard exit", flush=True)
        os._exit(3)

    threading.Thread(target=watchdog, daemon=True).start()
    meta = {"args": vars(a), "started": time.strftime("%Y-%m-%d %H:%M:%S"), "host": os.uname().nodename,
            "limits": ["TX and RX share the B210 reference: no CFO/SFO, close-in phase noise partly cancels (two radios have more)",
                       "antennas centimetres apart: near-field coupling, not the link's channel",
                       "TX images: C has the TX image 16 MHz out of band (as deployed); E has only the TX image in band; D has both"]}
    code = 0
    try:
        if radio is None:
            radio = UhdRadio(a.serial, a.rate, token)
        run.radio = radio
        Path(a.out).expanduser().mkdir(parents=True, exist_ok=True)
        meta["device"] = radio.info()
        (Path(a.out).expanduser() / "meta.json").write_text(json.dumps(meta, indent=1, default=str))
        run.run()
        print("done", flush=True)
    except Abort as e:
        print("ABORT:", e, flush=True)
        code = 2
    except Exception as e:  # noqa: BLE001
        print("ERROR:", repr(e), flush=True)
        code = 1
    finally:
        signal.alarm(0)
        run.cleanup()
        meta["ended"] = time.strftime("%Y-%m-%d %H:%M:%S")
        meta["exit_code"] = code
        meta["noise_dbfs"] = getattr(run, "noise_dbfs", None)
        meta["fs0_dbm"] = run.fs0_dbm
        meta["coupling_A_dbfs"] = run.A
        out = Path(a.out).expanduser()
        if out.exists():
            (out / "meta.json").write_text(json.dumps(meta, indent=1, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
