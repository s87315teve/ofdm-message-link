"""From samples to verdicts.  numpy only.

A capture is ``read(start, n) -> complex64[n] | None`` (None: not recorded, or samples lost).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import numpy as np

import schedule as s

Read = Callable[[int, int], "np.ndarray | None"]

# Surely on and surely off must differ by this much, or the LO leakage cannot tell them apart.
MIN_SEPARATION_DB = 10.0
NEAR_DB = 3.0  # this close to a reference counts as that state; between the two is neither
FULL_DB = 1.0  # a burst's first 10 us this close to its steady power is full power
CONTROL_DIP_DB = 1.5  # a cold start must show at least this dip, or the method sees nothing
ON_TIME = 10  # samples (1 us) from the controls' delay; one lost packet is 2040
CLIP = 0.95

LO_WINDOW = 2 * s.MS
FIRST = slice(5, 105)  # 10 us from the burst's first sample, its filter edge (0.5 us) left out
STEADY = slice(s.MS, s.BURST - 200)


def db(power: float) -> float:
    return float(10 * np.log10(max(float(power), 1e-20)))


def carrier_db(x: np.ndarray, hz: float) -> tuple[float, float]:
    """(level of a carrier at ``hz``, the noise floor beside it), dB of full scale, Hann window."""

    n = len(x)
    window = np.hanning(n)
    k = np.arange(n)
    bins = np.array([0, *range(6, 16), *range(-15, -5)]) * s.FS / n
    weighted = x * window * np.exp(-2j * np.pi * hz / s.FS * k)
    power = np.array([abs(np.sum(weighted * np.exp(-2j * np.pi * b / s.FS * k))) ** 2 for b in bins])
    power /= window.sum() ** 2
    return db(power[0]), db(power[1:].mean())


def off_ceiling(off: float, floor: float) -> float:
    """The highest single reading that still counts as off.

    ``off``: the median reading of a closed amplifier; ``floor``: the mean noise power.  One reading
    near the floor is mostly noise and often 3 dB over its median: alone it passes floor + 10 dB once
    in 20000, and on top of a leak of amplitude A it stays under A + 2.8 noise amplitudes about as often.
    """

    leak_and_noise = 20 * np.log10(10 ** (off / 20) + 2.8 * 10 ** (floor / 20))
    return float(max(off + NEAR_DB, floor + 10.0, leak_and_noise))


def amplifier(level: float, on: float, off: float, floor: float) -> str:
    """``off``, ``on``, ``between``; ``unclear`` when off reaches too near to on."""

    ceiling = off_ceiling(off, floor)
    if on - off < MIN_SEPARATION_DB or ceiling > on - NEAR_DB:
        return "unclear"
    if level <= ceiling:
        return "off"
    return "on" if level >= on - NEAR_DB else "between"


def onset(x: np.ndarray, steady: float) -> int | None:
    """Index of the first sample within 12 dB of the steady power (4-sample mean)."""

    power = np.convolve(np.abs(x) ** 2, np.ones(4) / 4, "valid")
    above = np.flatnonzero(power > steady * 10**-1.2)
    return int(above[0]) + 2 if len(above) else None


def spread(values: Sequence[float]) -> dict[str, float | int]:
    v = np.asarray([x for x in values if x is not None], float)
    if not len(v):
        return {"n": 0}
    return {"n": len(v), "min": round(float(v.min()), 2), "median": round(float(np.median(v)), 2),
            "max": round(float(v.max()), 2)}


def verdict(holds: bool | None, why: str) -> dict[str, object]:
    return {"holds": holds, "why": why}


def _start_error(read: Read, block: s.Block, steady: float) -> int | None:
    """Samples from where the first burst should start to where it does; None: no burst."""

    x = read(block.bursts[0] - 300, s.BURST)
    found = None if x is None else onset(x, steady)
    return None if found is None else found - 300


def bench(read: Read, blocks: list[s.Block], idle: tuple[int, int], faults: dict) -> dict:
    """(a), (b: closed and starved), (c) from one session.  ``idle``: before anything was sent."""

    off_ref = [carrier_db(x, s.LO_RX_HZ) for x in
               (read(at, LO_WINDOW) for at in range(idle[0], idle[1] - LO_WINDOW, LO_WINDOW)) if x is not None]
    rows, lost, peak = [], 0, 0.0
    for before, block in zip([None, *blocks], blocks):
        whole = read(block.start - s.MS, block.end - block.start + 2 * s.MS)
        after = read(block.end + s.MS, LO_WINDOW)
        later = read(block.end + s.LATE_CLOSE + 4 * s.MS, LO_WINDOW)
        if whole is None or after is None or later is None:
            lost += 1
            continue
        peak = max(peak, float(np.abs(whole.real).max()), float(np.abs(whole.imag).max()))
        steady = float(np.mean(np.abs(read(block.bursts[2] + s.MS, s.MS // 2)) ** 2))
        rows.append({
            "guard": block.guard, "closer": block.closer, "after_closer": before.closer if before else None,
            "block": block, "steady": steady, "start_error": _start_error(read, block, steady),
            "lo_on_db": carrier_db(read(block.end - LO_WINDOW - 500, LO_WINDOW), s.LO_RX_HZ)[0],
            "lo_after_db": carrier_db(after, s.LO_RX_HZ)[0],
            "lo_later_db": carrier_db(later, s.LO_RX_HZ)[0]})

    control = [r["start_error"] for r in rows
               if r["guard"] and r["after_closer"] in (None, "eob") and r["start_error"] is not None]
    out: dict = {"blocks": len(blocks), "blocks_without_samples": lost, "peak_iq": round(peak, 3), "faults": faults}
    sound = len(control) >= 3 and off_ref and lost <= len(blocks) // 20 and peak < CLIP
    delay = int(np.median(control)) if control else 0
    out["control_delay_us"] = delay / s.FS * 1e6
    if not sound or abs(delay) > 500:
        why = (f"量測本身有問題：沒錄到 {lost} 段、峰值 {peak:.2f}、對照 burst {len(control)} 個、"
               f"對照延遲 {delay / s.FS * 1e6:.1f} us")
        return {**out, "a": verdict(None, why), "b_closed": verdict(None, why), "b_starved": verdict(None, why),
                "c": verdict(None, why)}

    # power at the start of each burst, against the same run's steady power
    for r in rows:
        r["first_db"], r["first_100us_db"], r["profile"] = [], [], []
        for at in r["block"].bursts:
            p = np.abs(read(at + delay, s.BURST - 200)) ** 2 / r["steady"]
            r["first_db"].append(db(p[FIRST].mean()))
            r["first_100us_db"].append(db(p[5:1005].mean()))
            r["profile"].append(p[:3000].reshape(30, 100).mean(axis=1))
    cold = [r for r in rows if not r["guard"] and r["after_closer"] == "eob"]
    chained = [v for r in rows for v in r["first_db"][1:]]
    cold_first = [r["first_db"][0] for r in cold]
    out["a_numbers"] = {
        "chained_first_10us_db": spread(chained),
        "chained_first_100us_db": spread([v for r in rows for v in r["first_100us_db"][1:]]),
        "cold_first_10us_db": spread(cold_first),
        "cold_first_100us_db": spread([r["first_100us_db"][0] for r in cold]),
        "after_250us_guard_first_10us_db": spread(
            [r["first_db"][0] for r in rows if r["guard"] and r["after_closer"] == "eob"]),
        "profile_10us_bins_db": {
            "cold": [round(db(v), 2) for v in np.mean([r["profile"][0] for r in cold], axis=0)] if cold else [],
            "chained": [round(db(v), 2) for v in np.mean([p for r in rows for p in r["profile"][1:]], axis=0)]}}
    low = sum(abs(v) > FULL_DB for v in chained)
    if not cold or np.median(cold_first) > -CONTROL_DIP_DB:
        out["a"] = verdict(None, "分不出來：關掉再開的對照 burst 沒有量到開頭偏低")
    else:
        out["a"] = verdict(low == 0, f"緊接的 burst {len(chained)} 個，開頭 10 us 和穩定功率差超過 {FULL_DB:g} dB 的 {low} 個"
                                     f"（中位數 {np.median(chained):.2f} dB；關掉再開的對照 {np.median(cold_first):.2f} dB）")

    # amplifier on or off, by the LO leakage
    on = float(np.median([r["lo_on_db"] for r in rows]))
    off = float(np.median([v for v, _ in off_ref]))
    floor = float(np.median([f for _, f in off_ref]))
    out["lo_references_db"] = {
        "on": spread([r["lo_on_db"] for r in rows]), "off": spread([v for v, _ in off_ref]),
        "noise_floor": round(floor, 2), "separation": round(on - off, 2),
        "off_ceiling": round(off_ceiling(off, floor), 2),
        "off_is_noise_floor": off < floor + NEAR_DB}

    def states(closers: tuple[str, ...], key: str) -> list[str]:
        return [amplifier(r[key], on, off, floor) for r in rows if r["closer"] in closers]

    starved = ("starve", "starve_eob", "starve_sobeob")
    out["lo_levels_db"] = {c: {"after_1ms": spread([r["lo_after_db"] for r in rows if r["closer"] == c]),
                               "after_14ms": spread([r["lo_later_db"] for r in rows if r["closer"] == c])}
                           for c in s.CLOSERS}

    def off_verdict(found: list[str], what: str) -> dict:
        if "unclear" in found:
            return verdict(None, f"分不出來：確定開 {on:.1f}、確定關 {off:.1f} dB，關的上限 {off_ceiling(off, floor):.1f} dB，太接近")
        return verdict(all(f == "off" for f in found),
                       f"{what}：關 {found.count('off')}、開 {found.count('on')}、介於中間 {found.count('between')}"
                       f"（確定開與確定關差 {on - off:.1f} dB）")

    out["b_closed"] = off_verdict(states(("eob",), "lo_after_db") + states(("eob",), "lo_later_db"), "正常收尾之後")
    out["b_starved"] = off_verdict(states(starved, "lo_after_db") + states(starved, "lo_later_db"), "沒送 EOB 就斷糧之後")
    n_starved = sum(b.closer in starved for b in blocks)
    if faults.get("tx_underflow") != n_starved:
        out["b_starved"] = verdict(None, f"斷糧 {n_starved} 次，UHD 卻回報 {faults.get('tx_underflow')} 次 underflow："
                                         "不能確定每次都真的斷糧。" + str(out["b_starved"]["why"]))

    # the timed run after each way of ending the one before
    table: dict[str, dict] = {}
    for closer in s.CLOSERS:
        for guard in s.GUARDS:
            chosen = [r for r in rows if r["after_closer"] == closer and r["guard"] == guard]
            base = [r["start_error"] for r in rows if r["after_closer"] == "eob" and r["guard"] == guard
                    and r["start_error"] is not None]
            errors = [None if r["start_error"] is None or not base else r["start_error"] - int(np.median(base))
                      for r in chosen]
            table[f"{closer}/{'guard' if guard else 'no_guard'}"] = {
                "runs": len(chosen), "no_burst": errors.count(None), "late_samples": spread(errors),
                "on_time": sum(e is not None and abs(e) <= ON_TIME for e in errors),
                "full_power": sum(abs(r["first_db"][0]) <= FULL_DB for r in chosen),
                "first_10us_db": spread([r["first_db"][0] for r in chosen])}
    out["c_numbers"] = table

    def good(closer: str) -> bool:
        t = table[f"{closer}/guard"]
        return t["runs"] > 0 and t["on_time"] == t["full_power"] == t["runs"]

    lost_head = table["starve/no_guard"]["late_samples"].get("median")
    note = f"；不先補收尾、也不留空白時，開頭少 {lost_head} 個樣本"
    closing = [c for c in ("starve_eob", "starve_sobeob") if good(c)]
    late = faults.get("tx_time_error", 0)
    if not good("eob"):
        out["c"] = verdict(None, "分不出來：正常收尾之後的對照 run 就不準時或不是滿功率")
    elif late:
        out["c"] = verdict(False, f"有 {late} 次 late")
    elif good("starve"):
        out["c"] = verdict(True, "斷糧後下一個 run 準時、開頭滿功率，不必先補收尾" + note)
    elif closing:
        out["c"] = verdict(True, f"有條件成立：斷糧後要先補收尾小封包（{'、'.join(closing)}），下一個 run 才準時又滿功率" + note)
    else:
        out["c"] = verdict(False, "斷糧後下一個 run 不準時或開頭不是滿功率，補收尾小封包也沒有用" + note)
    return out


def soak(read: Read, block: s.Block, idle: tuple[int, int], faults: dict, margins_ms: dict) -> dict:
    """(d): no U and no L in one long run, and its last burst where the sample count puts it."""

    out: dict = {"seconds": (block.end - block.start) / s.FS, "bursts": len(block.bursts), "faults": faults,
                 "handed_over_before_air_ms": margins_ms}
    bad = {k: faults.get(k, 0) for k in ("tx_underflow", "tx_underflow_in_packet", "tx_time_error",
                                         "tx_sequence_error", "tx_sequence_error_in_burst")}
    n_bad = sum(bad.values())
    tail, x = read(block.bursts[-1] + s.MS, s.MS // 2), read(block.bursts[0] - 300, 2000)
    drift = None
    if tail is not None and x is not None:
        steady = float(np.mean(np.abs(tail) ** 2))
        delay = onset(x, steady)
        # 40 samples of the 80 zeros between two bursts, then the burst
        x = None if delay is None else read(block.bursts[-1] + delay - 300 - 40, 2000)
        last = None if x is None else onset(x, steady)
        drift = None if last is None else last - 40
    out["last_burst_shift_samples"] = drift
    idle_x, after = read(idle[0], LO_WINDOW), read(block.end + s.MS, LO_WINDOW)
    if idle_x is not None and after is not None:
        (idle_db, floor), (after_db, _) = (carrier_db(x, s.LO_RX_HZ) for x in (idle_x, after))
        out["lo_idle_db"], out["lo_after_db"] = round(idle_db, 2), round(after_db, 2)
        out["amplifier_off_after"] = after_db <= off_ceiling(idle_db, floor)
    if n_bad:
        out["d"] = verdict(False, f"{out['seconds']:.0f} s 內有 {bad}")
    elif drift is None:
        out["d"] = verdict(None, "沒有 U 或 L，但最後一個 burst 沒錄到，不能確認它真的送出")
    else:
        out["d"] = verdict(abs(drift) <= ON_TIME, f"{out['seconds']:.0f} s、{len(block.bursts)} 個緊接的 burst："
                                                  f"U 0、L 0，最後一個 burst 的位置差 {drift} 個樣本")
    return out


# ---------------------------------------------------------------- the kill test, seen by the other radio

HALF_BINS = 60  # either side of a carrier, 1 kHz each: the two radios' frequencies differ
ROW_WINDOW = (np.hanning(s.MS) / (s.MS / 2)).astype(np.float32)
ROW_BINS = [np.arange(round(hz / 1000) - HALF_BINS, round(hz / 1000) + HALF_BINS + 1) % s.MS
            for hz in (s.LO_RX_HZ, s.TONE_RX_HZ)]


def spectrum_row(x: np.ndarray) -> np.ndarray:
    """1 ms of samples -> power of the bins around the LO (row 0) and around the tone (row 1)."""

    spectrum = np.fft.fft(x * ROW_WINDOW)
    return np.stack([np.abs(spectrum[bins]) ** 2 for bins in ROW_BINS]).astype(np.float32)


def kill_trial(times: np.ndarray, rows: np.ndarray, events: dict[str, float]) -> dict:
    """One SIGKILL.  ``events``: when the lines idle, zeros, signal, killed, off_start, off_done came in."""

    missing = [e for e in ("idle", "zeros", "signal", "killed", "off_start", "off_done") if e not in events]
    if missing:
        return {"state": "invalid", "why": f"沒有收到 {missing}"}

    def window(a: float, b: float) -> np.ndarray:
        return rows[(times >= a) & (times < b)]

    idle = window(events["idle"] + 0.3, events["zeros"] - 0.1)
    zeros = window(events["zeros"] + 0.2, events["signal"] - 0.1)
    signal = window(events["signal"] + 0.2, events["killed"] - 0.1)
    if min(len(idle), len(zeros), len(signal)) < 100:
        return {"state": "invalid", "why": f"參考段太短：{len(idle)}／{len(zeros)}／{len(signal)} ms"}
    lo = int(np.argmax(zeros[:, 0].mean(axis=0) / idle[:, 0].mean(axis=0)))
    tone = int(np.argmax(signal[:, 1].mean(axis=0)))

    def level(part: np.ndarray, which: int, at: int) -> np.ndarray:
        return 10 * np.log10(part[:, which, max(at - 1, 0) : at + 2].sum(axis=1) + 1e-20)

    on, off = float(np.median(level(zeros, 0, lo))), float(np.median(level(idle, 0, lo)))
    tone_on, tone_off = float(np.median(level(signal, 1, tone))), float(np.median(level(idle, 1, tone)))
    # the mean noise of the same three bins, from the idle rows
    floor = db(3 * np.median(idle[:, 0].mean(axis=0)))
    ceiling = off_ceiling(off, floor)
    out = {"noise_floor_db": round(floor, 2), "off_ceiling_db": round(ceiling, 2), "lo_on_db": round(on, 2), "lo_off_db": round(off, 2), "separation_db": round(on - off, 2),
           "tone_on_db": round(tone_on, 2), "tone_off_db": round(tone_off, 2),
           "lo_offset_khz": lo - HALF_BINS}
    if tone_on - tone_off < MIN_SEPARATION_DB or amplifier(on, on, off, floor) == "unclear":
        return {**out, "state": "unclear", "why": "另一台聽到的高低差太小"}
    part = (times >= events["signal"] + 0.2) & (times < events["off_start"])
    heard = times[part][level(rows[part], 1, tone) > (tone_on + tone_off) / 2]
    gone = float(heard[-1])
    out["signal_gone_after_killed_ms"] = round((gone - events["killed"]) * 1e3, 1)
    if abs(gone - events["killed"]) > 0.5:
        return {**out, "state": "on" if gone > events["killed"] else "invalid", "why": "訊號消失的時刻和 SIGKILL 對不上"}
    after = window(gone + 0.005, events["off_start"] - 0.05)
    confirm = window(events["off_done"] + 0.2, events["off_done"] + 1.0)
    if len(after) < 200 or len(confirm) < 100:
        return {**out, "state": "invalid", "why": "殺掉之後錄到的太短"}
    levels = level(after, 0, lo)
    out["lo_after_kill_db"] = spread(levels.tolist())
    out["share_of_ms_off"] = round(float(np.mean(levels <= ceiling)), 4)
    out["lo_after_off_step_db"] = round(float(np.median(level(confirm, 0, lo))), 2)
    out["off_step_confirmed"] = bool(np.median(level(confirm, 0, lo)) <= off + NEAR_DB
                                     and np.median(level(confirm, 1, tone)) <= tone_off + NEAR_DB)
    state = amplifier(float(np.median(levels)), on, off, floor)
    if state == "off" and out["share_of_ms_off"] < 0.95:
        state = "between"
    return {**out, "state": state}


def kill_verdict(trials: list[dict]) -> dict:
    states = [t["state"] for t in trials]
    count = "、".join(f"{k} {states.count(k)}" for k in sorted(set(states)))
    if "on" in states or "between" in states:
        return verdict(False, f"SIGKILL 之後沒有全部關掉：{count}")
    if not states or set(states) != {"off"}:
        return verdict(None, f"分不出來或沒量成：{count or '沒有資料'}")
    gap = min(t["separation_db"] for t in trials)
    return verdict(True, f"SIGKILL {len(trials)} 次，之後放大器都是關的（確定開與確定關最少差 {gap:.1f} dB）")


def conclusion(found: dict[str, dict | None]) -> tuple[dict, str]:
    """Verdicts of every point -> (the JSON, the text)."""

    names = {"a": "(a) 緊接的 burst 從第一個樣本起滿功率", "b_closed": "(b) 正常收尾後放大器關掉",
             "b_starved": "(b) 沒送 EOB 就斷糧後放大器關掉", "b_killed": "(b) 行程被 SIGKILL 後放大器關掉",
             "c": "(c) 斷糧後下一個帶時間的 burst 準時", "d": "(d) 緊接的 burst 沒有 U、L"}
    points = {k: found.get(k) or verdict(None, "還沒量") for k in names}
    word = {True: "成立", False: "不成立", None: "分不出來／沒量成"}
    lines = [f"{names[k]}：{word[points[k]['holds']]}。{points[k]['why']}。" for k in names]
    holds = [p["holds"] for p in points.values()]
    decision = "A" if False in holds else ("B" if all(holds) else None)
    lines.append({"B": "結論：四點都成立，可以用做法 B。", "A": "結論：有不成立的項目，改用做法 A。",
                  None: "結論：還不能決定，有項目分不出來或沒量成。"}[decision])
    return {"decision": decision, "points": points}, "\n".join(lines)
