#!/usr/bin/env python3
"""Analysis of a ``two_host_iq.py`` folder DIR (no radio).

    python two_host_analysis.py ceiling DIR          error budget of every OFDM recording, the fitted ceiling per
                                                     direction, and what differs: transmitter, receiver or frequency
    PYTHONPATH=<v2.4.0>/src python two_host_analysis.py decode DIR --label v1      the threshold recordings through
    PYTHONPATH=<v3-rx>/src  python two_host_analysis.py decode DIR --label v3rx    one receiver (its own defaults)
    python two_host_analysis.py thresholds DIR --labels v1,v3rx                    10 % points, both SNR scales

Written to ``DIR/analysis/``.  The two SNR scales, both per payload sample (carrier SNR x 52/64, as ``link_snr``):

* preamble: ``snr_db`` of the burst events, the LTF pair's difference; what the threshold table and OLLA use now.
* effective: signal power / max(nv_sig, nv_dec), the noise the decoder works with; it sees the errors that grow with the
  signal (phase noise, channel estimation), the preamble SNR does not.

``ceiling`` uses ``rx_ceiling/capture_analysis.py`` (genie budget) as it is.  "floor" is the total error without the
additive noise of the TX-off recording; "fitted" is ``rx_ceiling/log_analysis.py``'s model, nv_sig = a nv_dec + S /
ceiling, the one behind the 30.0 / 26.4 dB of the 2026-12-14 logs.
"""

from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import argparse  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import multiprocessing as mp  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "rx_ceiling"), str(HERE.parent / "rx_ab")]
SIDES = ("pc", "gb10")
WHO = {"pc": "PC", "gb10": "GB10"}
CARRIER_TO_SAMPLE_DB = 10 * math.log10(52 / 64)
TARGET = 0.1
BOOT = 300


def db(x) -> float:
    return 10 * math.log10(max(float(x), 1e-30))


def steps(folder: Path, side: str) -> list[dict]:
    return [json.loads(line) for line in (folder / side / "steps.jsonl").read_text().splitlines()]


def sender(step: dict) -> str:
    return next(s for s, tx in step["scene"].items() if tx["signal"] and tx["freq"] == step["config"]["rx_freq"])


# ---------------------------------------------------------------- the ceiling

def ceiling(folder: Path) -> None:
    from log_analysis import fit_floor

    out = folder / "analysis"
    out.mkdir(exist_ok=True)
    tools = HERE.parent / "rx_ceiling"
    for side in SIDES:
        subprocess.run([sys.executable, str(tools / "capture_analysis.py"), "--steps", str(folder / side), "--out", str(out / "genie"),
                        "--max-bursts", "100"], check=True, cwd=HERE.parents[1])
        subprocess.run([sys.executable, str(tools / "tone_analysis.py"), "--gb10", "--dir", str(folder / side), "--out",
                        str(out / f"tone_{side}.json")], check=True)
    rows, fits = [], {}
    for side in SIDES:
        pairs = []
        for step in steps(folder, side):
            path = out / "genie" / f"{side}_{Path(step['file']).stem}.json"
            if step["kind"] != "ofdm" or not path.exists():
                continue
            found = json.loads(path.read_text())
            if not found["bursts"]:
                continue
            sums, bursts = found["sums"], found["bursts"]
            signal = sum(sums["signal"])
            part = {k: sum(v) / signal for k, v in sums.items() if k != "signal"}
            noise = sum(found["noise"]) / (signal / len(bursts))
            pn = np.array([10 ** (b["pn_ici_db"] / 10) for b in bursts])
            rows.append({"rx": side, "tx": sender(step), "config": step["config"]["name"], "mhz": step["config"]["rx_freq"] / 1e6,
                         "tx_gain": step["tx_gain"], "rx_gain": step["rx_gain"], "n": len(bursts), "total": part["total"], "noise": noise,
                         "floor": max(part["total"] - noise, 1e-9), "pn_ici": part["pn_ici"],
                         "pn_se": float(pn.std() / math.sqrt(pn.size)), "nonlinear": part.get("tx_nonlinear", 0.0),
                         "image": sum(part.get(k, 0.0) for k in ("iq_image", "tx_image", "rx_image")),
                         "cfo_hz": float(np.median([b["cfo_sc"] for b in bursts])) * 10e6 / 64,
                         "evm_db": float(np.median([b["rx_evm_db"] for b in bursts])), "file": step["file"]})
            if step["config"]["name"] == "F":
                pairs += [(b["ltf_snr_db"], b["sig_snr_db"]) for b in bursts if b["ltf_snr_db"] and b["sig_snr_db"]]
        if len({r["tx_gain"] for r in rows if r["rx"] == side and r["config"] == "F"}) >= 3:
            ltf, sig = (10 ** (-np.array(v) / 10) for v in zip(*pairs))
            alpha, beta, ci = fit_floor(np.ones_like(ltf), ltf, sig, np.random.default_rng(0))
            fits[side] = {"alpha": alpha, "ceiling_db": -db(beta), "ci90_db": sorted([-db(ci[0][1]), -db(ci[1][1])]), "n": len(pairs)}
    text = ["| 設定 | 發→收 | MHz | TX／RX gain | n | 全部 | 熱雜訊 | 扣掉熱雜訊 | 相位雜訊 ICI | 非線性 | 鏡像 | CFO Hz | 接收端 EVM |",
            "|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        text.append(f"| {r['config']} | {WHO[r['tx']]}→{WHO[r['rx']]} | {r['mhz']:.1f} | {r['tx_gain']:g}／{r['rx_gain']:g} | {r['n']} | "
                    + " | ".join(f"{db(r[k]):.1f}" for k in ("total", "noise", "floor", "pn_ici", "nonlinear", "image"))
                    + f" | {r['cfo_hz']:+.0f} | {r['evm_db']:.1f} |")
    text += ["", "和日誌同一個模型擬合的上限（每子載波；2026-12-14 日誌：PC 收 30.0、GB10 收 26.4 dB）："]
    text += [f"- {WHO[s]} 收：{f['ceiling_db']:.1f} dB（90% {f['ci90_db'][0]:.1f}–{f['ci90_db'][1]:.1f}），α {f['alpha']:.2f}，n={f['n']}"
             for s, f in fits.items()]
    text += ["", *differences(rows)]
    (out / "ceiling.json").write_text(json.dumps({"rows": rows, "fits": fits}, indent=1))
    (out / "ceiling.md").write_text("\n".join(text) + "\n")
    print("\n".join(text))


def differences(rows: list[dict]) -> list[str]:
    """Where the two directions differ.  Errors of independent parts add as powers, so the differences are of powers."""

    top = {}
    for r in rows:                          # the highest TX gain of each configuration, direction
        key = (r["config"], r["tx"], r["rx"])
        if key not in top or r["tx_gain"] >= top[key]["tx_gain"]:
            top[key] = r
    text = []
    for what, name in (("floor", "扣掉熱雜訊的誤差"), ("pn_ici", "相位雜訊 ICI")):
        def at(config, tx, rx, what=what):
            row = top.get((config, tx, rx))
            return None if row is None else row[what]

        said = []
        for config, label in (("F", "部署頻率"), ("X", "頻率對調")):
            a, b = at(config, "pc", "gb10"), at(config, "gb10", "pc")
            if a and b:
                said.append(f"{label}：GB10 收比 PC 收多 {db(a) - db(b):+.1f} dB")
        pg, gp, pp, gg = at("D", "pc", "gb10"), at("U", "gb10", "pc"), at("D", "pc", "pc"), at("U", "gb10", "gb10")
        if all((pg, gp, pp, gg)):
            tx, rx = ((pg - gg) + (pp - gp)) / 2, ((pg - pp) + (gg - gp)) / 2
            said.append(f"單向時 GB10 收比 PC 收多 {db(pg) - db(gp):+.1f} dB；誤差功率的差 {pg - gp:+.2e} 裡，"
                        f"PC 的發射比 GB10 的多 {tx:+.2e}、GB10 的接收比 PC 的多 {rx:+.2e}（靠兩台各自錄自己；自錄共用時鐘）")
        if said:
            text.append(f"- {name}：" + "；".join(said))
    return text


# ---------------------------------------------------------------- the thresholds

_STATE: dict = {}


def _decode(job):
    """One recording through this process's receiver: outcome per expected burst, and both SNRs."""

    import common
    from ofdm_link.phy.streaming import StreamingBurstDecoder
    from ofdm_message_link.link import build_burst_config, select_frame_decoder

    folder, side, step = job
    mcs = int(step["tx_signal_name"][3:])
    if mcs not in _STATE:
        _STATE[mcs] = common.resolve([], mcs)[0]
    cfg = _STATE[mcs]
    x = common.load_int16_iq(folder / side / step["file"])
    chosen = select_frame_decoder(cfg)
    decoder = StreamingBurstDecoder(build_burst_config(cfg), frame_decoder=chosen.frame_decoder, symbol_demapper=chosen.symbol_demapper)
    got = []
    for i in range(0, x.size, 8192):
        for burst in decoder.feed(x[i:i + 8192]):
            got.append((burst, decoder.snr_at(burst.burst_start)))
    sent = json.loads((folder / side / "tx_bursts.json").read_text())[step["tx_signal_name"]]
    period = json.loads((folder / side / "tx_sizes.json").read_text())[step["tx_signal_name"]]
    # where the train starts in the recording: every header that decoded votes through its scrambler seed
    votes = [(b.burst_start - one["offset"]) % period for b, _ in got for one in sent if one["seed"] == b.scrambler_seed]
    shift = max(votes, key=lambda v: sum(abs(v - w) < 40 for w in votes)) if votes else 0
    expected = sorted((shift + k * period + one["offset"], one) for k in range(-1, x.size // period + 2) for one in sent)
    expected = [(at, one) for at, one in expected if at >= 100 and at + one["length"] + 500 <= x.size
                and not any(s < at + one["length"] and e > at for s, e in step["hit_segments"])]
    ok = np.zeros(len(expected), bool)
    starts = np.array([at for at, _ in expected])
    pre, eff = [], []
    for burst, snr in got:
        k = int(np.argmin(np.abs(starts - burst.burst_start)))
        if abs(starts[k] - burst.burst_start) > 40:
            continue
        ok[k] |= bool(burst.result.fcs_ok) and bytes(burst.body).hex() == expected[k][1]["body_hex"]
        d = burst.diagnostics
        noise = max(d.header_noise_variance or 0.0, d.ltf_noise_variance or 0.0)
        if snr is not None and noise > 0:
            pre.append(snr)
            eff.append(db(np.mean(np.abs(np.asarray(d.channel_estimate.coefficients)) ** 2) / noise) + CARRIER_TO_SAMPLE_DB)
    return {"side": side, "tx": sender(step), "mcs": mcs, "file": step["file"], "tx_gain": step["tx_gain"], "n": len(expected),
            "aligned": bool(votes), "out": "".join("o" if v else "x" for v in ok),
            "snr_pre": float(np.median(pre)) if pre else None, "snr_eff": float(np.median(eff)) if eff else None, "snr_n": len(pre)}


def decode(folder: Path, label: str, procs: int) -> None:
    import ofdm_link

    print("receiver:", ofdm_link.__file__, flush=True)
    os.chdir(Path(ofdm_link.__file__).parents[2])           # its own configs/default.yaml
    jobs = []
    for side in SIDES:
        for step in steps(folder, side):
            if step["kind"] == "thr" and step["usable"]:
                step["tx_signal_name"] = step["heard"][0]
                jobs.append((folder, side, step))
    import common

    common.resolve([], 8)               # a bad configuration ends here, not in the pool (it would wait for ever)
    with mp.get_context("fork").Pool(procs) as pool:
        rows = pool.map(_decode, jobs, chunksize=1)          # 4 processes: about 2 min
    out = folder / "analysis"
    out.mkdir(exist_ok=True)
    (out / f"thr_{label}.json").write_text(json.dumps({"receiver": ofdm_link.__file__, "rows": rows}, indent=1))
    for r in rows:
        print(f"{r['side']:5} MCS {r['mcs']:2} TX {r['tx_gain']:5.2f}: loss {r['out'].count('x') / max(r['n'], 1):.3f} of {r['n']}, "
              f"preamble {r['snr_pre']}, effective {r['snr_eff']}")


def thresholds(folder: Path, labels: list[str]) -> None:
    from analyze import crossing

    rng = np.random.default_rng(7)
    data = {lab: json.loads((folder / "analysis" / f"thr_{lab}.json").read_text())["rows"] for lab in labels}
    ref = labels[0]
    text = [f"10% 錯誤率的 SNR（dB，900 B 單筆一個 burst，兩個接收端解同一批錄音；參考 {ref}）。`<`／`>` 是落在量到的範圍之外。", "",
            "| 方向 | MCS | " + " | ".join(f"{lab} 前導／有效" for lab in labels) + f" | 比 {ref} 少需要（90% 區間） | 每點 n |",
            "|---|---:|" + "---|" * (len(labels) + 2)]
    result = []
    for side in SIDES:
        for mcs in sorted({r["mcs"] for r in data[ref]}):
            cells, curves = [], {}
            for lab in labels:
                rows = [r for r in data[lab] if r["side"] == side and r["mcs"] == mcs and r["n"]]
                # the recordings are the same, so the scale is the reference receiver's reading where it has one
                for r in rows:
                    twin = next((q for q in data[ref] if q["side"] == side and q["file"] == r["file"]), r)
                    r["x"] = twin["snr_pre"] if twin["snr_pre"] is not None else r["snr_pre"]
                rows = sorted((r for r in rows if r["x"] is not None), key=lambda r: r["x"])
                if len(rows) < 2:
                    cells.append("—")
                    continue
                n = min(r["n"] for r in rows)
                err = [np.frombuffer(r["out"][:n].encode(), np.uint8) == ord("x") for r in rows]
                curves[lab] = ([r["x"] for r in rows], err, n)
                both = {}
                for scale in ("x", "snr_eff"):
                    use = [(r[scale], e.mean()) for r, e in zip(rows, err) if r[scale] is not None]
                    both[scale] = crossing([u[0] for u in use], [u[1] for u in use], TARGET, n)
                cells.append("／".join("<" if v is None else ">" if math.isinf(v) else f"{v:.1f}" for v in both.values()))
                result.append({"rx": side, "mcs": mcs, "label": lab, "n": n, "pre_db": both["x"], "eff_db": both["snr_eff"],
                               "loss": [float(e.mean()) for e in err], "snr": curves[lab][0]})
            gains = []
            for lab in labels[1:]:
                if not {ref, lab} <= curves.keys():
                    continue
                (xa, ea, na), (xb, eb, nb) = curves[ref], curves[lab]
                n, found = min(na, nb), []
                for k in range(BOOT + 1):
                    pick = np.arange(n) if k == 0 else rng.integers(0, n, n)
                    a, b = crossing(xa, [e[pick].mean() for e in ea], TARGET, n), crossing(xb, [e[pick].mean() for e in eb], TARGET, n)
                    found.append(a - b if a is not None and b is not None and math.isfinite(a) and math.isfinite(b) else None)
                sure = [f for f in found[1:] if f is not None]
                gains.append("—" if found[0] is None or len(sure) < BOOT // 2 else
                             f"{found[0]:+.1f}（{np.percentile(sure, 5):+.1f} 到 {np.percentile(sure, 95):+.1f}）")
            counts = [c[2] for c in curves.values()]
            text.append(f"| {'下行' if side == 'gb10' else '上行'} | {mcs} | " + " | ".join(cells) + f" | {'；'.join(gains) or '—'} | "
                        f"{min(counts) if counts else 0} |")
    (folder / "analysis" / "thresholds.json").write_text(json.dumps(result, indent=1))
    (folder / "analysis" / "thresholds.md").write_text("\n".join(text) + "\n")
    print("\n".join(text))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("ceiling", "decode", "thresholds"))
    ap.add_argument("folder", type=Path)
    ap.add_argument("--label", help="decode: the name of the receiver on PYTHONPATH")
    ap.add_argument("--labels", default="v1,v3rx", help="thresholds: the first is the reference")
    ap.add_argument("--procs", type=int, default=4)
    a = ap.parse_args()
    folder = a.folder.resolve()
    if a.what == "ceiling":
        ceiling(folder)
    elif a.what == "decode":
        if not a.label:
            ap.error("decode needs --label")
        decode(folder, a.label, a.procs)
    else:
        thresholds(folder, a.labels.split(","))
    return 0


if __name__ == "__main__":
    sys.exit(main())
