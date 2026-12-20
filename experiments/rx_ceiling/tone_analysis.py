#!/usr/bin/env python3
"""Single-tone recordings: phase noise, TX/RX images, LO leakage, spurs and compression per TX gain step.

Reads the 2026-12-02 ``sdrtool.py`` recordings (``<label>.npz`` with 65536-sample
snapshots every 100 ms, ``<label>.json`` for the receiver, ``<label>.tx.json``
for the transmitter and its gain steps), or gb10_capture.py tone steps
(``--gb10 STEPDIR``: one ``.cf32`` per step plus ``meta.json``).

With a tone at +f_t in the TX baseband and a frequency offset D between the
TX and RX LOs, the RX baseband holds:

    +f_t + D   the tone
    -f_t + D   the TX image (TX IQ imbalance)
    -f_t - D   the RX image (RX IQ imbalance)
        + D    TX LO leakage
          0    RX DC offset

so D of a few kHz separates every term (resolution fs/65536 = 76 Hz at 5 MS/s).
With D = 0 (one radio, shared LO) the two images fall on the same bin.

Phase noise: the PSD around the tone, minus the TX-off PSD, divided by the
tone power, gives L(f) (both radios together).  For an OFDM symbol of length
T whose common phase is removed per symbol, the phase noise left as ICI is
sum L(f) (1 - sinc^2(f T)) over |f| up to the recorded span; the CPE part is
sum L(f) sinc^2(f T).

usage: python tone_analysis.py --dir DIR --label y_j2pc_r60 [--label ...] --out out.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

FS = 5e6
TONE = 300e3


def db(v):
    return float(10 * np.log10(max(float(v), 1e-30)))


def band(P, f, center, half):
    m = np.abs(f - center) <= half
    return float(P[m].sum())


def analyse_psd(P, Poff, f, fs, tone, numerologies):
    df = f[1] - f[0]
    near = np.abs(f - tone) < 20e3
    i = np.argmax(np.where(near, P, 0))
    ft = f[i]
    d = ft - tone
    half = 3.5 * df
    p_tone = band(P, f, ft, half)
    floor = np.median(P[(np.abs(f) < 0.45 * fs)])

    def rel(center):
        return db(max(band(P, f, center, half) - floor * 7, 0.0) / p_tone)

    out = {"tone_hz": float(ft), "lo_offset_hz": float(d), "tone_dbfs": db(p_tone),
           "tx_image_dbc": rel(-tone + d), "rx_image_dbc": rel(-tone - d),
           "tx_lo_dbc": rel(d), "rx_dc_dbc": rel(0.0) if abs(d) > 8 * df else None,
           "third_dbc": {"+3f": rel(3 * tone + d), "-3f": rel(-3 * tone + d), "+2f": rel(2 * tone + d), "-2f": rel(-2 * tone + d)},
           "separable_images": bool(abs(2 * d) > 8 * df)}
    # phase-noise PSD around the tone, other lines masked
    off = f - ft
    excess = np.maximum(P - Poff, 0.0) / p_tone if Poff is not None else P / p_tone
    mask = (np.abs(off) > half) & (np.abs(f) < 0.46 * fs)
    for c in (-tone + d, -tone - d, d, 0.0, 3 * tone + d, -3 * tone + d, 2 * tone + d, -2 * tone + d):
        mask &= np.abs(f - c) > 6 * df
    span = 0.46 * fs - abs(ft)
    sym = mask & (np.abs(off) <= span)
    out["pn_span_hz"] = float(span)
    for name, T in numerologies.items():
        w = np.sinc(off * T) ** 2
        # bins masked out inside the span are filled with the mean of their neighbours' density
        ici = float(np.sum(excess[sym] * (1 - w[sym])) * (np.abs(off) <= span).sum() / max(sym.sum(), 1))
        cpe = float(np.sum(excess[sym] * w[sym]) * (np.abs(off) <= span).sum() / max(sym.sum(), 1))
        out[f"pn_ici_dbc_{name}"] = db(ici)
        out[f"pn_cpe_outside_mainlobe_dbc_{name}"] = db(cpe)
    # L(f) in dBc/Hz at a few offsets (mean of both sides, +-10 % in offset)
    lf = {}
    for fo in (1e3, 3e3, 10e3, 30e3, 100e3, 300e3, 1e6):
        m = mask & (np.abs(np.abs(off) - fo) < 0.1 * fo + df)
        lf[str(int(fo))] = db(np.mean(excess[m]) / df) if m.any() else None
    out["L_dbc_hz"] = lf
    return out


def psd_blocks(snaps):
    n = snaps.shape[1]
    w = np.hanning(n)
    return (np.abs(np.fft.fftshift(np.fft.fft(snaps * w, axis=1), axes=1)) ** 2).mean(0) / np.sum(w**2) / n


def sdrtool_label(d: Path, label: str, numerologies):
    z = np.load(d / f"{label}.npz")
    rx = json.loads((d / f"{label}.json").read_text())
    tx = json.loads((d / f"{label}.tx.json").read_text())["tx"]
    targs = json.loads((d / f"{label}.tx.json").read_text())["args"]
    pk, tb, sn = z["pk"], z["tb"], z["snaps"]
    n = sn.shape[1]
    f = np.fft.fftshift(np.fft.fftfreq(n, 1 / FS))
    t0, t1 = tx["t_start"], tx["t_end"]
    offm = (tb + 0.1 < t0 - 0.1) | (tb > t1 + 0.3)
    offm[:3] = False
    Poff = psd_blocks(sn[offm]) if offm.any() else None
    res = {"label": label, "rx_serial": rx["args"]["serial"], "tx_serial": targs["serial"], "freq": rx["args"]["freq"],
           "rx_gain": rx["args"]["rx_gain"], "tone_amp": targs["amp"], "steps": []}
    if Poff is not None:
        res["noise_inband_dbfs"] = db(Poff[np.abs(f) < 2.4e6].sum())
        res["peak_off"] = float(pk[offm].max())
    steps = tx["steps"] + [[t1, None, None]]
    for (ts, g, ga), (te, _, _) in zip(steps[:-1], steps[1:]):
        b = (tb > ts + 0.1) & (tb + 0.1 < te - 0.05)
        if not b.any():
            continue
        r = analyse_psd(psd_blocks(sn[b]), Poff, f, FS, TONE, numerologies)
        r.update(tx_gain=ga, blocks=int(b.sum()), peak=float(pk[b].max()))
        res["steps"].append(r)
    return res


def gb10_steps(d: Path, numerologies, rate=10e6, tone_hz=1e6):
    """Tone steps of a gb10_capture.py run (steps.jsonl); TX-off reference = the noise step at the same RX gain."""

    steps = [json.loads(line) for line in (d / "steps.jsonl").read_text().splitlines() if line.startswith('{"step"')]

    def psd_file(name):
        iq = np.load(d / name)
        x = (iq[:, 0] + 1j * iq[:, 1]).astype(np.complex64) / 32767.0
        n = 65536
        seg = x[: x.size // n * n].reshape(-1, n)
        return psd_blocks(seg), n

    noise = {(s["config"]["name"], s["rx_gain"]): s["file"] for s in steps
             if s["tx_signal"] is None and "noise" in s["label"]}
    out = []
    for s in steps:
        if s["tx_signal"] != "tone":
            continue
        P, n = psd_file(s["file"])
        key = (s["config"]["name"], s["rx_gain"])
        Poff = psd_file(noise[key])[0] if key in noise else None
        f = np.fft.fftshift(np.fft.fftfreq(n, 1 / rate))
        r = analyse_psd(P, Poff, f, rate, tone_hz, numerologies)
        r.update(label=s["label"], tx_gain=s["tx_gain"], rx_gain=s["rx_gain"], config=s["config"]["name"], peak=s["peak_envelope"])
        out.append(r)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--label", action="append", default=[])
    ap.add_argument("--gb10", action="store_true", help="--dir is a gb10_capture.py output folder")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    numerologies = {"5MSps": 64 / 5e6, "10MSps": 64 / 10e6}
    if a.gb10:
        res = gb10_steps(Path(a.dir), numerologies)
        Path(a.out).write_text(json.dumps(res, indent=1))
        for s in res:
            print(f"  {s['label']} ({s['config']}): tone {s['tone_dbfs']:6.1f} dBFS D {s['lo_offset_hz']:6.0f} Hz | TXimg {s['tx_image_dbc']:6.1f} "
                  f"RXimg {s['rx_image_dbc']:6.1f} (same bin when D = 0) TXLO {s['tx_lo_dbc']:6.1f} | ICI10 {s['pn_ici_dbc_10MSps']:6.1f} dBc | L {s['L_dbc_hz']}")
        return 0
    out = [sdrtool_label(Path(a.dir), lab, numerologies) for lab in a.label]
    Path(a.out).write_text(json.dumps(out, indent=1))
    for r in out:
        print(f"== {r['label']}: TX {r['tx_serial']} -> RX {r['rx_serial']} @ {r['freq'] / 1e6:.0f} MHz, RX gain {r['rx_gain']}, amp {r['tone_amp']}, "
              f"noise {r.get('noise_inband_dbfs', float('nan')):.1f} dBFS")
        for s in r["steps"]:
            print(f"  TX {s['tx_gain']:5.2f}: tone {s['tone_dbfs']:6.1f} dBFS pk {s['peak']:.2f} D {s['lo_offset_hz']:7.0f} Hz | "
                  f"TXimg {s['tx_image_dbc']:6.1f} RXimg {s['rx_image_dbc']:6.1f} TXLO {s['tx_lo_dbc']:6.1f} | "
                  f"ICI5 {s['pn_ici_dbc_5MSps']:6.1f} ICI10 {s['pn_ici_dbc_10MSps']:6.1f} CPE5 {s['pn_cpe_outside_mainlobe_dbc_5MSps']:6.1f} | "
                  f"3rd {s['third_dbc']['-3f']:6.1f}/{s['third_dbc']['+3f']:6.1f} | L(10k,100k,1M) "
                  f"{s['L_dbc_hz']['10000']}, {s['L_dbc_hz']['100000']}, {s['L_dbc_hz']['1000000']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
