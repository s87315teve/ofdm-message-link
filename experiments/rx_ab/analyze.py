"""Curves, threshold SNRs and paired dB gains from sim_ab.py / rec_ab.py results.

    python analyze.py --ref v3 --labels base,P,S,W,T,PS,PSW,PSWT [--plots]

For each curve and label: the SNR where the error rate crosses 10 % and 1 %
(log-interpolated between grid points; error floor 0.5/n), and the gain over
``--ref`` on the same trials with a paired bootstrap 90 % interval (trials
resampled once per draw, the same indices for both labels).  ">" / "<" mark a
crossing outside the grid.  Writes RESULTS/analysis/gains.json, gains.md and,
with --plots, one PNG per scenario.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np

from ab_common import RESULTS

BOOT = 300


def load(label: str, curve: str):
    p = RESULTS / "raw" / label / f"{curve}.jsonl"
    if not p.exists():
        return None
    rows = {}
    for line in p.open():
        r = json.loads(line)
        rows.setdefault(r["snr"], r)  # two runs writing the same point: keep the first
    rows = sorted(rows.values(), key=lambda r: r["snr"])
    return [r["snr"] for r in rows], [np.frombuffer(r["out"].encode(), np.uint8) != ord("o")
                                      for r in rows]


def crossing(snrs, loss, target, n):
    floor = 0.5 / n
    ls = [math.log10(max(v, floor)) for v in loss]
    t = math.log10(target)
    for i, v in enumerate(ls):
        if v <= t:
            if i == 0:
                return None  # below the grid
            a, b = ls[i - 1], v
            return snrs[i - 1] + (snrs[i] - snrs[i - 1]) * (a - t) / (a - b)
    return math.inf


def curve_names():
    names = set()
    for d in (RESULTS / "raw").iterdir():
        names |= {p.stem for p in d.glob("*.jsonl")}
    return sorted(names)


def analyse(ref: str, labels: list[str], plots: bool):
    rng = np.random.default_rng(7)
    out = {}
    for curve in curve_names():
        r = load(ref, curve)
        if r is None:
            continue
        snrs, ref_err = r
        n = len(ref_err[0])
        entry = {"n_per_point": n, "snrs": snrs,
                 "loss": {ref: [float(e.mean()) for e in ref_err]}}
        draws = [rng.integers(0, n, n) for _ in range(BOOT)]
        for target in (0.1, 0.01):
            entry[f"snr_{target}"] = {ref: crossing(snrs, [e.mean() for e in ref_err], target, n)}
        for lab in labels:
            got = load(lab, curve)
            if got is None or got[0] != snrs:
                continue
            err = got[1]
            entry["loss"][lab] = [float(e.mean()) for e in err]
            for target in (0.1, 0.01):
                key = f"snr_{target}"
                entry[key][lab] = crossing(snrs, [e.mean() for e in err], target, n)
                deltas = []
                for idx in draws:
                    a = crossing(snrs, [e[idx].mean() for e in ref_err], target, n)
                    b = crossing(snrs, [e[idx].mean() for e in err], target, n)
                    if a is not None and b is not None and math.isfinite(a) and math.isfinite(b):
                        deltas.append(a - b)
                entry.setdefault(f"gain_{target}", {})[lab] = {
                    "db": (entry[key][ref] - entry[key][lab])
                    if entry[key][ref] is not None and entry[key][lab] is not None
                    and math.isfinite(entry[key][ref]) and math.isfinite(entry[key][lab]) else None,
                    "ci90": [float(np.percentile(deltas, 5)), float(np.percentile(deltas, 95))]
                    if len(deltas) > BOOT // 2 else None,
                }
        out[curve] = entry
    dest = RESULTS / "analysis"
    dest.mkdir(exist_ok=True)
    (dest / f"gains_vs_{ref}.json").write_text(json.dumps(out, indent=1))
    (dest / f"gains_vs_{ref}.md").write_text(table(out, ref, labels))
    if plots:
        plot(out, ref, labels, dest)
    print(table(out, ref, labels))


def fmt_snr(v):
    if v is None:
        return "<grid"
    if not math.isfinite(v):
        return ">grid"
    return f"{v:.2f}"


def fmt_gain(g):
    if g is None or g["db"] is None:
        return "n/a"
    ci = g["ci90"]
    return f"{g['db']:+.2f}" + (f" [{ci[0]:+.2f}, {ci[1]:+.2f}]" if ci else "")


def table(out, ref, labels):
    lines = []
    for target in (0.1, 0.01):
        lines.append(f"\n### SNR (dB) at {target:.0%} error, and gain over {ref} (dB, paired 90% CI)\n")
        head = ["curve", "n/pt", ref] + [f"{lab}" for lab in labels]
        lines.append("| " + " | ".join(head) + " |")
        lines.append("|" + "---|" * len(head))
        for curve, e in out.items():
            row = [curve, str(e["n_per_point"]), fmt_snr(e[f"snr_{target}"][ref])]
            for lab in labels:
                if lab in e[f"snr_{target}"]:
                    row.append(fmt_snr(e[f"snr_{target}"][lab]) + " / "
                               + fmt_gain(e[f"gain_{target}"][lab]))
                else:
                    row.append("-")
            lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def plot(out, ref, labels, dest):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    groups = {}
    for curve in out:
        groups.setdefault(curve.split("_m")[0], []).append(curve)
    for group, curves in groups.items():
        cols = 4
        rows = math.ceil(len(curves) / cols)
        fig, axes = plt.subplots(rows, cols, figsize=(4 * cols, 3.2 * rows), squeeze=False)
        for ax, curve in zip(axes.flat, curves):
            e = out[curve]
            floor = 0.5 / e["n_per_point"]
            for lab in [ref] + labels:
                if lab in e["loss"]:
                    ax.semilogy(e["snrs"], np.maximum(e["loss"][lab], floor), marker=".",
                                label=lab, lw=2 if lab in (ref, labels[-1]) else 1)
            ax.axhline(0.1, color="0.7", lw=0.5)
            ax.axhline(0.01, color="0.7", lw=0.5)
            ax.set_title(f"{curve} (n={e['n_per_point']}/pt)", fontsize=9)
            ax.set_ylim(floor * 0.8, 1.05)
            ax.set_xlabel("SNR (dB)")
            ax.grid(alpha=0.3)
        axes.flat[0].set_ylabel("burst error rate")
        axes.flat[0].legend(fontsize=7)
        for ax in list(axes.flat)[len(curves):]:
            ax.axis("off")
        fig.tight_layout()
        fig.savefig(dest / f"curves_{group}.png", dpi=110)
        plt.close(fig)


def load_chars(label: str, curve: str):
    p = RESULTS / "raw" / label / f"{curve}.jsonl"
    if not p.exists():
        return None
    rows = {}
    for line in p.open():
        r = json.loads(line)
        rows.setdefault(r["snr"], r["out"])
    return rows


def worst(ref: str, labels: list[str]):
    """Where does a variant lose bursts its reference decodes?  Per label: the point with
    the largest net loss (paired: lost only by the variant minus lost only by the
    reference), and whether acquisition/SIG outcomes ever differ (they should not:
    no variant touches them)."""

    lines = [f"| variant | worst curve @ SNR | lost only by variant | lost only by {ref} | "
             f"{ref} loss there | acq/SIG outcome changes (all points) |", "|---|---|---:|---:|---:|---:|"]
    for lab in labels:
        best = None
        front = 0
        front_total = 0
        for curve in curve_names():
            a, b = load_chars(ref, curve), load_chars(lab, curve)
            if a is None or b is None:
                continue
            for snr in sorted(set(a) & set(b)):
                x, y = a[snr], b[snr]
                only_var = sum(1 for p, q in zip(x, y) if p == "o" and q != "o")
                only_ref = sum(1 for p, q in zip(x, y) if p != "o" and q == "o")
                front += sum(1 for p, q in zip(x, y) if (p in "ah" or q in "ah") and p != q)
                front_total += len(x)
                key = (only_var - only_ref, only_var)
                if best is None or key > best[0]:
                    best = (key, curve, snr, only_var, only_ref, 1 - x.count("o") / len(x), len(x))
        if best:
            _, curve, snr, ov, orf, loss, n = best
            lines.append(f"| {lab} | {curve} @ {snr} dB (n={n}) | {ov} | {orf} | {loss:.1%} | "
                         f"{front} of {front_total} |")
    text = "\n".join(lines) + "\n"
    print(text)
    (RESULTS / "analysis").mkdir(exist_ok=True)
    (RESULTS / "analysis" / f"worst_vs_{ref}.md").write_text(text)


def mcnemar_p(a: int, b: int) -> float:
    """Exact two-sided McNemar p value of ``a`` against ``b`` discordant trials."""

    n = a + b
    tail = sum(math.comb(n, i) for i in range(min(a, b) + 1))
    return min(1.0, 2 * tail / 2**n)  # integers: exact, and no overflow


def paired(ref: str, labels: list[str], top: int):
    """Lost only by the variant / only by the reference, per curve, its ``top`` highest SNR points
    and their sum, with the McNemar p value."""

    lines = ["| curve | SNR (dB) | n | " + f"{ref} loss | " + " | ".join(
        f"{lab}: loss, only {lab} / only {ref}, p" for lab in labels) + " |",
        "|" + "---|" * (4 + len(labels))]
    for curve in curve_names():
        a = load_chars(ref, curve)
        others = {lab: load_chars(lab, curve) for lab in labels}
        if a is None or any(o is None for o in others.values()):
            continue
        points = sorted(set(a).intersection(*others.values()))[-top:]
        for name, snrs in [(f"{s}", [s]) for s in points] + [("sum", points)]:
            n = sum(len(a[s]) for s in snrs)
            row = [curve, name, str(n), f"{sum(c != 'o' for s in snrs for c in a[s]) / n:.4f}"]
            for lab in labels:
                pairs = [(x == "o", y == "o") for s in snrs for x, y in zip(a[s], others[lab][s])]
                worse, better = pairs.count((True, False)), pairs.count((False, True))
                loss = sum(not y for _, y in pairs) / n
                row.append(f"{loss:.4f}, {worse}/{better}, {mcnemar_p(worse, better):.2g}")
            lines.append("| " + " | ".join(row) + " |")
    text = "\n".join(lines) + "\n"
    print(text)
    (RESULTS / "analysis").mkdir(exist_ok=True)
    (RESULTS / "analysis" / f"paired_vs_{ref}.md").write_text(text)


def identical(a: str, b: str):
    """Trials whose outcome differs between two labels, per curve (receiver switches check)."""

    lines = []
    for curve in curve_names():
        x, y = load(a, curve), load(b, curve)
        if x is None or y is None:
            continue
        pa = {s: o for s, o in zip(*x)}
        pb = {s: o for s, o in zip(*y)}
        common = sorted(set(pa) & set(pb))
        diff = sum(int(np.sum(pa[s] != pb[s])) for s in common)
        total = sum(pa[s].size for s in common)
        lines.append(f"{curve}: {diff} of {total} trials differ")
    print("\n".join(lines))
    (RESULTS / "analysis").mkdir(exist_ok=True)
    (RESULTS / "analysis" / f"identical_{a}_{b}.txt").write_text("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worst", action="store_true")
    ap.add_argument("--paired", type=int, metavar="K",
                    help="McNemar comparison with --ref at each curve's K highest SNR points")
    ap.add_argument("--identical", help="a,b: compare two labels trial by trial and stop")
    ap.add_argument("--ref", default="v3")
    ap.add_argument("--labels", default="")
    ap.add_argument("--plots", action="store_true")
    a = ap.parse_args()
    if a.identical:
        identical(*a.identical.split(","))
        return
    if a.paired:
        paired(a.ref, [x for x in a.labels.split(",") if x], a.paired)
        return
    if a.worst:
        worst(a.ref, [x for x in a.labels.split(",") if x])
        return
    analyse(a.ref, [x for x in a.labels.split(",") if x], a.plots)


if __name__ == "__main__":
    main()
