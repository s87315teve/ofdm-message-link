#!/usr/bin/env python3
"""Figures and pooled numbers from capture_analysis.py / log_analysis.py outputs.

usage: python report.py --captures DIR [--captures DIR ...] --logs log_floor.json --out FIGDIR
Writes FIGDIR/numbers.json and the PNG figures; prints the tables summary.md quotes.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

import numpy as np

TERMS = ("tx_image", "rx_image", "iq_image", "tx_nonlinear", "rx_dc")


def db(v):
    return float(10 * np.log10(max(float(v), 1e-30)))


def load_captures(dirs):
    rows = []
    for d in dirs:
        for f in sorted(Path(d).glob("*.json")):
            r = json.loads(f.read_text())
            if not r.get("sums"):
                continue
            r["name"] = f.stem
            rows.append(r)
    return rows


def pooled(r):
    s = {k: np.asarray(v, float) for k, v in r["sums"].items()}
    sig = s["signal"].sum()
    out = {k: float(v.sum() / sig) for k, v in s.items() if k != "signal"}
    if r.get("noise") is not None:
        # additive noise of the TX-off recording against the mean per-burst signal
        out["noise"] = float(np.sum(np.asarray(r["noise"])) / np.sum(s["signal"] / r["analysed"]))
    ev = r["rx_evm"]
    out["rx_payload"] = float(np.sum(ev["err"]) / max(np.sum(ev["sig"]), 1e-30))
    b = r["bursts"]
    out["sig_snr_db_median"] = float(np.median([x["sig_snr_db"] for x in b if x["sig_snr_db"] is not None]))
    out["ltf_snr_db_median"] = float(np.median([x["ltf_snr_db"] for x in b if x["ltf_snr_db"] is not None]))
    for st in ("ltf_channel", "ltf_channel_smoothed", "smoothed_plus_pilot_cpe"):
        out[f"stage_{st}_db"] = float(np.median([x["rx_stages_db"][st] for x in b]))
    out["fcs_ok_fraction"] = r["decoded_fcs_ok"] / max(r["decoded_total"], 1) if "decoded_total" in r else None
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--captures", action="append", default=[])
    ap.add_argument("--logs", default=None)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = load_captures(a.captures)
    numbers = {}
    groups = defaultdict(list)
    for r in rows:
        tag = r["name"].split("_s")[0]
        start = r["name"].rsplit("_", 1)[-1].split(".")[0] if "_s" in r["name"] else r["name"]
        p = pooled(r)
        p["start"] = r["name"].split("_")[-1].split(".")[0]
        p["n_bursts"] = r["analysed"]
        groups[tag].append(p)
    for tag, ps in groups.items():
        key = lambda k: [p[k] for p in ps if k in p]  # noqa: E731
        hw_wo_tx = [p["left"] + sum(p.get(t, 0) for t in ("rx_image", "tx_nonlinear", "rx_dc")) for p in ps]
        numbers[tag] = {
            "captures": len(ps), "bursts": int(sum(p["n_bursts"] for p in ps)),
            "genie_sinr_db": [round(-db(v), 1) for v in np.percentile(key("total"), [0, 50, 100])],
            "tx_image_db_min_med_max": [round(db(v), 1) for v in np.percentile(key("tx_image"), [0, 50, 100])] if key("tx_image") else None,
            "rx_image_db_med": round(db(np.median(key("rx_image"))), 1) if key("rx_image") else None,
            "nonlinear_db_med": round(db(np.median(key("tx_nonlinear"))), 1),
            "dc_db_med": round(db(np.median(key("rx_dc"))), 1),
            "left_db_med": round(db(np.median(key("left"))), 1),
            "pn_ici_db_med": round(db(np.median(key("pn_ici"))), 1),
            "cpe_db_med": round(db(np.median(key("cpe"))), 1),
            "noise_db_med": round(db(np.median(key("noise"))), 1) if key("noise") else None,
            "left_minus_pn_minus_noise_db": round(db(max(np.median(key("left")) - np.median(key("pn_ici")) - (np.median(key("noise")) if key("noise") else 0), 1e-12)), 1),
            "hw_floor_without_tx_image_sinr_db_med": round(-db(np.median(hw_wo_tx)), 1),
            "rx_payload_sinr_db": [round(-db(v), 1) for v in np.percentile(key("rx_payload"), [0, 50, 100])],
            "sig_snr_db_med": round(float(np.median(key("sig_snr_db_median"))), 1),
            "ltf_snr_db_med": round(float(np.median(key("ltf_snr_db_median"))), 1),
            "stages_sinr_db_med": {st: round(-float(np.median(key(f"stage_{st}_db"))), 1) for st in ("ltf_channel", "ltf_channel_smoothed", "smoothed_plus_pilot_cpe")},
            "per_start": sorted(({"start": p["start"], "tx_image_db": round(db(p.get("tx_image", 0)), 1), "genie_sinr_db": round(-db(p["total"]), 1),
                                  "rx_payload_sinr_db": round(-db(p["rx_payload"]), 1), "fcs_ok_fraction": p["fcs_ok_fraction"]} for p in ps),
                                key=lambda z: z["start"]),
        }

    # figure 1: per start, sorted by TX image
    fig, axes = plt.subplots(1, len(groups), figsize=(5.2 * len(groups), 4.2), squeeze=False)
    for ax, (tag, ps) in zip(axes[0], sorted(groups.items())):
        ps = sorted(ps, key=lambda p: p.get("tx_image", 0))
        x = np.arange(len(ps))
        for k, lab, c, m in (("total", "total (genie)", "k", "o"), ("tx_image", "TX image", "C3", "s"), ("left", "left (PN+noise+?)", "C0", "^"),
                             ("pn_ici", "phase-noise ICI", "C2", "v"), ("tx_nonlinear", "TX nonlinear", "C1", "d"), ("rx_image", "RX image", "C4", "x"),
                             ("rx_payload", "receiver's own payload", "C7", "*")):
            ax.plot(x, [-db(p.get(k, 1e-12)) for p in ps], marker=m, ls="-" if k in ("total", "rx_payload") else "", color=c, label=lab)
        ax.set_xticks(x)
        ax.set_xticklabels([p["start"] for p in ps], rotation=90, fontsize=6)
        ax.set_ylim(15, 60)
        ax.set_ylabel("signal / error (dB)  (higher = cleaner)")
        ax.set_title(f"{tag}: each capture, sorted by TX image")
        ax.grid(alpha=0.3)
    axes[0][0].legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(out / "fig1_budget_per_capture.png", dpi=130)
    plt.close(fig)

    # figure 2: per carrier, pooled over the captures of the first group
    for tag in sorted(groups):
        rs = [r for r in rows if r["name"].startswith(tag + "_s")]
        if not rs:
            continue
        car = np.asarray(rs[0]["carriers"])
        acc = defaultdict(lambda: np.zeros(car.size))
        for r in rs:
            for k, v in r["sums"].items():
                if len(v) == car.size:
                    acc[k] += np.asarray(v)
        sig = acc["signal"]
        fig, ax = plt.subplots(figsize=(9, 4))
        for k, c in (("total", "k"), ("tx_image", "C3"), ("left", "C0"), ("tx_nonlinear", "C1"), ("rx_image", "C4")):
            if k in acc:
                vals = np.array([db(v) for v in acc[k] / sig])
                if k.endswith("image"):
                    # on the pilots X[-k] is tied to X[k]: the image there is absorbed into H, not counted
                    vals[np.isin(car, (-21, -7, 7, 21))] = np.nan
                ax.plot(car, vals, ".-", color=c, label=k)
        nz = [np.asarray(r["noise"]) / (np.asarray(r["sums"]["signal"]) / r["analysed"]) for r in rs if r.get("noise")]
        if nz:
            ax.plot(car, [db(v) for v in np.median(nz, axis=0)], ":", color="C5", label="TX-off noise")
        dc = np.asarray(rs[0]["data_carriers"])
        ev = np.sum([r["rx_evm"]["err"] for r in rs], axis=0) / np.sum([r["rx_evm"]["sig"] for r in rs], axis=0)
        ax.plot(dc, [db(v) for v in ev], "*", color="C7", label="receiver's own payload")
        ax.set_xlabel("carrier k")
        ax.set_ylim(-60, -10)
        ax.set_ylabel("error / signal (dB)")
        ax.set_title(f"{tag}: per carrier, pooled over {len(rs)} captures")
        ax.grid(alpha=0.3)
        ax.legend(fontsize=7, ncol=3)
        fig.tight_layout()
        fig.savefig(out / f"fig2_per_carrier_{tag}.png", dpi=130)
        plt.close(fig)

    # figure 3: receiver stages
    fig, ax = plt.subplots(figsize=(7, 3.6))
    for i, (tag, n) in enumerate(sorted(numbers.items())):
        vals = [n["genie_sinr_db"][1], n["stages_sinr_db_med"]["ltf_channel"], n["stages_sinr_db_med"]["ltf_channel_smoothed"],
                n["stages_sinr_db_med"]["smoothed_plus_pilot_cpe"], n["rx_payload_sinr_db"][1]]
        ax.plot(range(5), vals, "o-", label=tag)
    ax.set_xticks(range(5))
    ax.set_xticklabels(["genie\n(hardware)", "+ LTF-only\nchannel", "+ 20-tap\nsmoothing", "+ 4-pilot\nCPE", "receiver's\nown payload"], fontsize=8)
    ax.set_ylabel("SINR (dB), median of captures")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(out / "fig3_receiver_stages.png", dpi=130)
    plt.close(fig)

    # figure 4: logs
    if a.logs:
        lg = json.loads(Path(a.logs).read_text())
        fig, ax = plt.subplots(figsize=(6.5, 4.5))
        for gname, g in lg.items():
            for who, r in g.items():
                xs, ys = [], []
                for k, v in r["bins_by_ltf_snr"].items():
                    xs.append(v["ltf_snr_p50"])
                    ys.append(v["sig_snr_p10_p50_p90"][1])
                line, = ax.plot(xs, ys, "o", label=f"{gname} {who} (floor {r['floor_sinr_db_per_carrier']:.1f} dB)")
                xx = np.linspace(0, 33, 100)
                ax.plot(xx, [-db(r["alpha"] * 10 ** (-x / 10) + r["beta"]) for x in xx], "-", color=line.get_color(), alpha=0.6)
                numbers.setdefault("logs", {})[f"{gname}/{who}"] = {"bursts": r["bursts"], "alpha": round(r["alpha"], 3),
                                                                    "floor_db": round(r["floor_sinr_db_per_carrier"], 1),
                                                                    "floor_ci90_db": [round(v, 1) for v in r["floor_ci90_db"]]}
        ax.plot([0, 33], [0, 33], "k:", lw=0.8)
        ax.set_xlabel("LTF SNR per carrier (dB)")
        ax.set_ylabel("SIG SINR per carrier (dB), median")
        ax.set_title("logs: nv_sig = alpha nv_ltf + S / floor")
        ax.grid(alpha=0.3)
        ax.legend(fontsize=6)
        fig.tight_layout()
        fig.savefig(out / "fig4_logs_floor.png", dpi=130)
        plt.close(fig)

    (out / "numbers.json").write_text(json.dumps(numbers, indent=1))
    for tag, n in sorted(numbers.items()):
        if tag == "logs":
            for k, v in n.items():
                print(f"logs {k}: {v}")
            continue
        print(f"== {tag}: {n['captures']} captures, {n['bursts']} bursts")
        for k, v in n.items():
            if k not in ("per_start",):
                print(f"   {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
