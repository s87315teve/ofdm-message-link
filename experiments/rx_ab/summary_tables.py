"""Condense analysis/gains_vs_<ref>.json into the tables of offline_ab/summary.md.

    python summary_tables.py --ref base

Per item (alone and cumulative) and per source (simulated scenario, 11-11
recording, GB10 recording): the median, minimum and maximum of the paired
10 % and 1 % gain over the curves of that source, how many curves, and the trials
per SNR point; then one row per curve with its gain and bootstrap 90 %
interval at 10 % and at 1 %.
"""

from __future__ import annotations

import argparse
import json
import math

import numpy as np

from ab_common import RESULTS

ITEMS = [("P", "1 pilot tracking"), ("S", "2a SIG as training"), ("W", "2b delay window"),
         ("T", "3 Turbo x0.75 (C++)"), ("PS", "1+2a"), ("PSW", "1+2a+2b"), ("PSWT", "all")]


def source(curve: str) -> str:
    if curve.startswith("rec_"):
        return "rec 11-11 (+noise)"
    if curve.startswith("gb10"):
        return "GB10 12-18 (+noise)"
    return curve.split("_m")[0] + (" long" if curve.endswith("long") else " short")


def fmt(g):
    if g is None or g.get("db") is None:
        return "n/a"
    ci = g.get("ci90")
    return f"{g['db']:+.2f}" + (f" [{ci[0]:+.2f},{ci[1]:+.2f}]" if ci else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", default="base")
    a = ap.parse_args()
    data = json.loads((RESULTS / "analysis" / f"gains_vs_{a.ref}.json").read_text())
    sources = []
    for c in data:
        s = source(c)
        if s not in sources:
            sources.append(s)
    out = []
    for target in ("0.1", "0.01"):
        out.append(f"### {float(target):.0%} error: paired gain over {a.ref} (dB), median [min, max] over curves (curves)\n")
        out.append("| item | " + " | ".join(sources) + " |")
        out.append("|---|" + "---|" * len(sources))
        for lab, name in ITEMS:
            row = [f"{name} ({lab})"]
            for s in sources:
                gains = [data[c][f"gain_{target}"][lab]["db"] for c in data
                         if source(c) == s and lab in data[c].get(f"gain_{target}", {})
                         and data[c][f"gain_{target}"][lab]["db"] is not None]
                row.append(f"{np.median(gains):+.2f} [{min(gains):+.2f}, {max(gains):+.2f}] ({len(gains)})"
                           if gains else "-")
            out.append("| " + " | ".join(row) + " |")
        out.append("")
    trials = {s: sorted({data[c]["n_per_point"] for c in data if source(c) == s}) for s in sources}
    out.append("\nTrials per SNR point: " + "; ".join(f"{s} {v}" for s, v in trials.items()) + ".\n")
    for target in ("0.1", "0.01"):
        out.append(f"\n### Per curve, {float(target):.0%} error: SNR of {a.ref}, gain of each item "
                   "(dB, paired bootstrap 90 % interval)\n")
        out.append(f"| curve | n/pt | {a.ref} SNR | " + " | ".join(l for l, _ in ITEMS) + " |")
        out.append("|---|---|---|" + "---|" * len(ITEMS))
        for c, e in data.items():
            ref_snr = e[f"snr_{target}"][a.ref]
            ref_txt = ("<grid" if ref_snr is None else ">grid" if not math.isfinite(ref_snr)
                       else f"{ref_snr:.2f}")
            out.append(f"| {c} | {e['n_per_point']} | {ref_txt} | "
                       + " | ".join(fmt(e.get(f"gain_{target}", {}).get(l)) for l, _ in ITEMS) + " |")
    text = "\n".join(out) + "\n"
    (RESULTS / "analysis" / f"summary_tables_{a.ref}.md").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
