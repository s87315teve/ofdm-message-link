#!/usr/bin/env python3
"""Analysis of a ``two_host_iq.py`` folder DIR (no radio).

    python two_host_analysis.py ceiling DIR          error budget of every OFDM recording, the fitted ceiling per
                                                     direction, and what differs: transmitter, receiver or frequency
    PYTHONPATH=<v2.4.0>/src python two_host_analysis.py decode DIR --label v1      the threshold recordings through
    PYTHONPATH=<v3-rx>/src  python two_host_analysis.py decode DIR --label v3rx    one receiver (its own defaults)
    PYTHONPATH=<v3-rx>/src  python two_host_analysis.py dips DIR --label v3rx      bursts hit by a fall of the RX gain
    python two_host_analysis.py thresholds DIR --labels v1,v3rx                    10 % and 1 % points, both SNR scales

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
BOOT = 300
DIP = 0.88                              # of the burst's median gain: -1.1 dB
ADDED = np.arange(-5.5, 8.1, 1.0)       # dB from two_host_iq.OLD_10: the SNRs that noise is added for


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


def _expected(x_size: int, shift: int, sent: list, period: int, hits) -> list:
    """(start, burst) of every burst wholly in the recording and clear of foreign signals."""

    found = sorted((shift + k * period + one["offset"], one) for k in range(-1, x_size // period + 2) for one in sent)
    return [(at, one) for at, one in found if at >= 100 and at + one["length"] + 500 <= x_size
            and not any(s < at + one["length"] and e > at for s, e in hits)]


def _decode(job):
    """One recording through this process's receiver: outcome per expected burst, and both SNRs.  With ``added`` (SNR
    in dB, repetition) white noise brings it down to about that SNR first; the same noise for every receiver."""

    import common
    from ofdm_link.phy.streaming import StreamingBurstDecoder
    from ofdm_message_link.link import build_burst_config, select_frame_decoder

    folder, side, step, added, shift = job
    name = step["heard"][0]
    mcs = int(name[3:])
    if mcs not in _STATE:
        _STATE[mcs] = common.resolve([], mcs)[0]
    cfg = _STATE[mcs]
    x = common.load_int16_iq(folder / side / step["file"])
    if added is not None:
        level, snr = 10 ** (step["avg_dbfs"] / 10), 10 ** (step["snr_est_db"] / 10)
        here = level / (1 + snr)
        extra = max((level - here) / 10 ** (added[0] / 10) - here, 0.0)
        rng = np.random.default_rng([2026, SIDES.index(side), mcs, int(round(added[0] * 100)) + 10_000, added[1]])
        x = x + math.sqrt(extra / 2) * (rng.standard_normal(2 * x.size, np.float32).view(np.complex64))
    chosen = select_frame_decoder(cfg)
    decoder = StreamingBurstDecoder(build_burst_config(cfg), frame_decoder=chosen.frame_decoder, symbol_demapper=chosen.symbol_demapper)
    got = []
    for i in range(0, x.size, 8192):
        for burst in decoder.feed(x[i:i + 8192]):
            got.append((burst, decoder.snr_at(burst.burst_start)))
    sent = json.loads((folder / side / "tx_bursts.json").read_text())[name]
    period = json.loads((folder / side / "tx_sizes.json").read_text())[name]
    if shift is None:
        # where the train starts in the recording: every header that decoded votes through its scrambler seed
        votes = [(b.burst_start - one["offset"]) % period for b, _ in got for one in sent if one["seed"] == b.scrambler_seed]
        shift = max(votes, key=lambda v: sum(abs(v - w) < 40 for w in votes)) if votes else None
    expected = _expected(x.size, shift or 0, sent, period, step["hit_segments"])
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
    return {"side": side, "tx": sender(step), "mcs": mcs, "file": step["file"], "label": step["label"], "tx_gain": step["tx_gain"],
            "added": added, "shift": shift, "n": len(expected), "out": "".join("o" if v else "x" for v in ok),
            "snr_pre": float(np.median(pre)) if pre else None, "snr_eff": float(np.median(eff)) if eff else None, "snr_n": len(pre)}


def threshold_steps(folder: Path) -> tuple[list, list[str]]:
    """(side, step) of every usable threshold recording, and what was left out and why."""

    found, skipped = [], []
    every = {side: steps(folder, side) for side in SIDES}
    for side in SIDES:
        for step in every[side]:
            if step["kind"] != "thr":
                continue
            # an interrupted train: only the sending host knows (the bursts after the gap are not where they should be)
            twin = next((s for s in every[sender(step)] if s["label"] == step["label"]), {"tx_broken": 0})
            if not step["usable"] or twin["tx_broken"]:
                why = f"發射端中斷 {twin['tx_broken']} 次" if twin["tx_broken"] else f"截波 {step['clip_fraction']:.1e}、{step['problem']}"
                skipped.append(f"{WHO[side]} 收 {step['label']}：{why}")
            else:
                found.append((side, step))
    return found, skipped


def decode(folder: Path, label: str, procs: int, reps: int) -> None:
    import ofdm_link
    from two_host_iq import OLD_10

    print("receiver:", ofdm_link.__file__, flush=True)
    os.chdir(Path(ofdm_link.__file__).parents[2])           # its own configs/default.yaml
    found, skipped = threshold_steps(folder)
    import common

    common.resolve([], 8)               # a bad configuration ends here, not in the pool (it would wait for ever)
    with mp.get_context("fork").Pool(procs) as pool:
        rows = pool.map(_decode, [(folder, side, step, None, None) for side, step in found], chunksize=1)
        jobs = []
        for (side, step), row in zip(found, rows):
            if "_top" in step["label"] and row["shift"] is not None:
                for offset in ADDED:
                    snr = OLD_10[row["mcs"]] + offset
                    if snr < step["snr_est_db"] - 1.0:
                        jobs += [(folder, side, step, (snr, rep), row["shift"]) for rep in range(reps)]
        rows += pool.map(_decode, jobs, chunksize=1)
    out = folder / "analysis"
    out.mkdir(exist_ok=True)
    (out / f"thr_{label}.json").write_text(json.dumps({"receiver": ofdm_link.__file__, "skipped": skipped, "rows": rows}, indent=1))
    for r in rows:
        if r["added"] is None:
            print(f"{r['side']:5} MCS {r['mcs']:2} TX {r['tx_gain']:5.2f}: loss {r['out'].count('x') / max(r['n'], 1):.3f} of {r['n']}, "
                  f"preamble {r['snr_pre']}, effective {r['snr_eff']}")
    print(f"{len(jobs)} more with noise added; left out: {len(skipped)} {skipped}")


def dips(folder: Path, label: str) -> None:
    """Bursts of the highest-gain recordings during which the receiver's gain fell (a strong signal outside the 10 MHz):
    amplitude against the known samples, through the burst's own 12-tap channel, in 30 us windows.  No receiver is involved but for where the train starts."""

    import common
    import ofdm_link
    from iq_host import trains

    os.chdir(Path(ofdm_link.__file__).parents[2])
    sent = trains()
    found = {}
    for r in json.loads((folder / "analysis" / f"thr_{label}.json").read_text())["rows"]:
        if r["added"] is not None or "_top" not in r["label"] or r["shift"] is None:
            continue
        step = next(s for s in steps(folder, r["side"]) if s["file"] == r["file"])
        train, bursts = sent[step["heard"][0]]
        x = common.load_int16_iq(folder / r["side"] / r["file"])
        flags, depth = [], []
        for at, one in _expected(x.size, r["shift"], bursts, train.size, step["hit_segments"]):
            size = one["length"] // 50 * 50
            known = np.pad(train[one["offset"]:one["offset"] + size], 8)
            head = known[8:1508].conj()             # the two sample clocks drift apart: some 10 samples a second
            at += max(range(-40, 41), key=lambda d: abs(np.sum(x[at + d:at + d + 1500] * head)))
            y = x[at:at + size]
            part = np.sum((y * known[8:-8].conj()).reshape(-1, 50), 1)
            turn = np.polyfit(np.arange(part.size), np.unwrap(np.angle(part)), 1, w=np.abs(part))[0]        # the clock difference
            y = y * np.exp(-1j * turn / 50 * np.arange(size))
            paths = np.stack([known[8 - d:8 - d + size] for d in range(-4, 8)], 1)
            heard = paths @ np.linalg.lstsq(paths, y, rcond=None)[0]
            ones = np.ones(6)
            gain = np.abs(np.convolve(np.sum((y * heard.conj()).reshape(-1, 50), 1), ones, "valid"))
            gain /= np.convolve(np.sum(np.abs(heard.reshape(-1, 50)) ** 2, 1), ones, "valid")
            depth.append(float(gain.min() / np.median(gain)))
            flags.append(depth[-1] < DIP)
        found[f"{r['side']}/{r['file']}"] = flags
        print(f"{r['side']:5} {r['label']:14} dipped {sum(flags)} of {len(flags)}; lost at the highest gain: "
              f"{sum(o == 'x' and f for o, f in zip(r['out'], flags))} dipped, "
              f"{sum(o == 'x' and not f for o, f in zip(r['out'], flags))} others; lowest / median gain, percentiles 1 10 50 90: "
              + " ".join(f"{v:.2f}" for v in np.percentile(depth, (1, 10, 50, 90))))
    (folder / "analysis" / "dips.json").write_text(json.dumps(found))


def curve(rows: list, ref_rows: list, keep) -> list:
    """Points of one receiver, up the SNR: (preamble SNR as the reference receiver read it, effective SNR, errors as
    bursts x repetitions)."""

    points: dict = {}
    for r, q in zip(rows, ref_rows):
        x = q["snr_pre"] if q["snr_pre"] is not None else r["snr_pre"]
        if x is None or not r["n"]:
            continue
        n = min(r["n"], q["n"])
        err = np.frombuffer(r["out"][:n].encode(), np.uint8) == ord("x")
        mask = keep(r, n)
        key = (r["file"], None if r["added"] is None else r["added"][0])
        points.setdefault(key, []).append((x, r["snr_eff"], err[mask]))
    return sorted(((float(np.mean([p[0] for p in v])), float(np.mean([p[1] for p in v if p[1] is not None] or [math.nan])),
                    np.stack([p[2] for p in v], 1)) for v in points.values()), key=lambda p: p[0])


def cross(points: list, target: float, picks=None, scale: int = 0):
    from analyze import crossing

    use = [(p[scale], (p[2] if picks is None else p[2][k]).mean()) for p, k in zip(points, picks or points) if math.isfinite(p[scale])]
    return crossing([u[0] for u in use], [u[1] for u in use], target, points[0][2].size) if len(use) > 1 else None


def shown(v) -> str:
    return "<" if v is None else ">" if math.isinf(v) else f"{v:.1f}"


def thresholds(folder: Path, labels: list[str]) -> None:
    rng = np.random.default_rng(7)
    read = {lab: json.loads((folder / "analysis" / f"thr_{lab}.json").read_text()) for lab in labels}
    ref, new = labels
    path = folder / "analysis" / "dips.json"
    dipped = json.loads(path.read_text()) if path.exists() else {}

    def whole(r, n):
        return np.ones(n, bool)

    def steady(r, n):
        flags = dipped.get(f"{r['side']}/{r['file']}")
        return whole(r, n) if flags is None else ~np.array(flags[:n])

    tables = {"lowered": ("真的降 TX gain（每個 burst 都算）", False, whole, (0.1,)),
              "added": ("最高 gain 的錄音加已知白雜訊（不算增益掉過的 burst）", True, steady, (0.1, 0.01)),
              "added_all": ("同上，每個 burst 都算", True, whole, (0.1, 0.01))}
    text = [f"900 B 單筆一個 burst，兩個接收端解同一批錄音；SNR 單位 dB，前導是 {ref} 讀到的。`<`／`>`：在量到的範圍之外。",
            f"跳過的錄音：{len(read[ref]['skipped'])} 段。" + "；".join(read[ref]["skipped"])]
    result = []
    for key, (title, added, keep, targets) in tables.items():
        text += ["", f"**{title}**", "", "| 方向 | MCS | 錯誤率 | " + " | ".join(f"{lab} 前導／有效" for lab in labels)
                 + f" | {new} 少需要（90% 區間） | 每點 burst×次 |", "|---|---:|---:|---|---|---|---:|"]
        for side in SIDES:
            for mcs in sorted({r["mcs"] for r in read[ref]["rows"]}):
                pick = {lab: [r for r in read[lab]["rows"] if r["side"] == side and r["mcs"] == mcs and (r["added"] is not None) == added]
                        for lab in labels}
                points = {lab: curve(pick[lab], pick[ref], keep) for lab in labels}
                if any(len(p) < 2 for p in points.values()):
                    continue
                sizes = sorted({p[2].shape for p in points[ref]})
                draws = [[rng.integers(0, p[2].shape[0], p[2].shape[0]) for p in points[ref]] for _ in range(BOOT)]
                for target in targets:
                    at = {lab: [cross(points[lab], target, scale=k) for k in (0, 1)] for lab in labels}
                    gain = "—"
                    sure: list = []
                    if all(at[lab][0] is not None and math.isfinite(at[lab][0]) for lab in labels):
                        if len(points[ref]) == len(points[new]):
                            for draw in draws:
                                a, b = (cross(points[lab], target, draw) for lab in labels)
                                if a is not None and b is not None and math.isfinite(a) and math.isfinite(b):
                                    sure.append(a - b)
                        gain = f"{at[ref][0] - at[new][0]:+.1f}"
                        if len(sure) > BOOT // 2:
                            gain += f"（{np.percentile(sure, 5):+.1f} 到 {np.percentile(sure, 95):+.1f}）"
                    text.append(f"| {'下行' if side == 'gb10' else '上行'} | {mcs} | {target:.0%} | "
                                + " | ".join("／".join(map(shown, at[lab])) for lab in labels)
                                + f" | {gain} | {'、'.join(f'{a}×{b}' for a, b in sizes)} |")
                    result.append({"table": key, "rx": side, "mcs": mcs, "target": target, "at": at, "gain": gain,
                                   "curves": {lab: [(p[0], p[1], float(p[2].mean())) for p in points[lab]] for lab in labels}})
    text.append("")
    for side in SIDES:
        gaps = []
        for r in (r for r in result if r["table"] == "lowered" and r["rx"] == side):
            twin = next((q for q in result if (q["table"], q["rx"], q["mcs"], q["target"]) == ("added_all", side, r["mcs"], 0.1)), None)
            gaps += [twin["at"][lab][0] - r["at"][lab][0] for lab in labels if twin and all(
                v is not None and math.isfinite(v) for v in (twin["at"][lab][0], r["at"][lab][0]))]
        if gaps:
            text.append(f"{WHO[side]} 收：10% 點（前導，每個 burst 都算）加噪減去真的降 gain，中位 {np.median(gaps):+.2f}、"
                        f"範圍 {min(gaps):+.2f} 到 {max(gaps):+.2f} dB，{len(gaps)} 條。")
    (folder / "analysis" / "thresholds.json").write_text(json.dumps(result, indent=1))
    (folder / "analysis" / "thresholds.md").write_text("\n".join(text) + "\n")
    print("\n".join(text))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("ceiling", "decode", "dips", "thresholds"))
    ap.add_argument("folder", type=Path)
    ap.add_argument("--label", help="decode: the name of the receiver on PYTHONPATH")
    ap.add_argument("--labels", default="v1,v3rx", help="thresholds: the first is the reference")
    ap.add_argument("--procs", type=int, default=4)
    ap.add_argument("--reps", type=int, default=2, help="decode: noise added so many times to every recording at the highest gain")
    a = ap.parse_args()
    folder = a.folder.resolve()
    if a.what == "ceiling":
        ceiling(folder)
    elif a.what == "decode":
        if not a.label:
            ap.error("decode needs --label")
        decode(folder, a.label, a.procs, a.reps)
    elif a.what == "dips":
        dips(folder, a.label)
    else:
        thresholds(folder, a.labels.split(","))
    return 0


if __name__ == "__main__":
    sys.exit(main())
