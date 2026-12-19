"""The analysis on made-up IQ: each state it must tell apart, and the cases it must refuse to judge.

    cd <repo>; PYTHONPATH=src python -m pytest -q experiments/keyed_probe/test_probe.py
"""

from __future__ import annotations

import fcntl
import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "src")]

import analysis  # noqa: E402
import probe  # noqa: E402
import radio  # noqa: E402
import schedule as s  # noqa: E402

FIRST = 12_345_678_901


@pytest.fixture(scope="module", autouse=True)
def short_sessions_count():
    """A made-up session has 50 chained bursts; the real numbers are in their own test."""

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(analysis, "MIN_UNDISTURBED", {"a": 20, "c": 1})
        yield


def session(repeats=3, stuck_on=False, drop=None, faults=None, weak=None, others=None, **render):
    """A bench session through the model of the radio.

    ``drop``: pieces that arrive too late; ``weak``: (run, burst) before which the amplifier goes off and
    on again; ``others``: blocks -> somebody else's signals.
    """

    pieces, blocks = s.bench_schedule(FIRST, repeats)
    sends = [(p.at + (30 * s.MS if drop and drop(p) else 0), p) for p in pieces]
    air = radio.fpga(sends, stuck_on)
    if weak:
        at = blocks[weak[0]].bursts[weak[1]]
        air["on"] = [part for a, b in air["on"] for part in ([(a, at - 50), (at, b)] if a < at < b else [(a, b)])]
    render["others"] = others(blocks) if others else ()
    counted = {k: air[k] for k in ("tx_underflow", "tx_time_error")} | (faults or {})
    return analysis.bench(lambda at, n: radio.render(air, at, n, **render), blocks,
                          (FIRST - s.FS // 5, FIRST - s.FS // 10), counted)


@pytest.fixture(scope="module")
def good():
    return session(repeats=6)


def test_a_chained_burst_is_at_full_power_and_a_cold_one_is_not(good):
    assert good["a"]["holds"] is True
    assert abs(good["a_numbers"]["chained_first_10us_db"]["median"]) < 0.3
    assert good["a_numbers"]["cold_first_10us_db"]["median"] < -3


def test_without_a_dip_in_the_control_nothing_is_said_about_a():
    assert session(dip_db=0.2)["a"]["holds"] is None


def test_the_lo_leakage_tells_on_from_off(good):
    assert good["b_closed"]["holds"] is good["b_starved"]["holds"] is True
    assert good["lo_references_db"]["separation"] > 20


def test_an_amplifier_left_on_by_a_starved_run_is_seen():
    found = session(stuck_on=True)
    assert found["b_starved"]["holds"] is False


@pytest.mark.parametrize("leak_db", [-91.0, -95.0, -101.0, -150.0])  # the noise floor is -101 dB
def test_an_amplifier_that_is_off_near_the_noise_is_off(leak_db):
    found = session(repeats=6, lo_off_db=leak_db)
    assert found["lo_references_db"]["separation"] > 35
    assert found["b_closed"]["holds"] is found["b_starved"]["holds"] is True


@pytest.mark.parametrize("leak_db", [-95.0, -150.0])
def test_one_left_on_is_seen_when_off_is_near_the_noise(leak_db):
    found = session(stuck_on=True, lo_off_db=leak_db)
    assert found["b_starved"]["holds"] is False


def test_whole_sessions_of_single_readings_are_judged_right():
    """402 readings of carrier plus noise, all must be off: for any leak above or below the noise."""

    rng = np.random.default_rng(0)
    for leak_db in (-40, 0, 3, 6, 10, 14, 20):
        shape, wrong = (300, 402 + 250), 0
        noise = (rng.normal(size=shape) + 1j * rng.normal(size=shape)) / 2**0.5
        levels = 20 * np.log10(np.abs(10 ** (leak_db / 20) + noise))
        for row in levels:
            off = float(np.median(row[:250]))
            assert analysis.amplifier(leak_db + 45.0, leak_db + 45.0, off, 0.0) in ("on", "unclear")
            wrong += row[250:].max() > analysis.off_ceiling(off, 0.0)
        assert wrong <= 12, (leak_db, wrong)


def test_half_way_is_not_off():
    assert analysis.amplifier(-70.0, -55.0, -101.0, -101.0) == "between"
    assert analysis.amplifier(-100.0, -90.0, -101.0, -101.0) == "unclear"  # off reaches up to on


def test_the_coupling_inside_the_chip_is_taken_away():
    """As measured on 2026-12-19: idle reads -59 dB whatever the amplifier does; and 0.2 Hz off."""

    chip = {"lo_on_db": -52.0, "lo_off_db": -90.0, "coupling_db": -59.0, "lo_hz": s.LO_RX_HZ + 0.2}
    found = session(repeats=6, **chip)
    assert found["lo_references_db"]["separation"] < 10 < found["lo_without_coupling_db"]["separation"]
    assert found["b_closed"]["holds"] is found["b_starved"]["holds"] is True
    assert session(stuck_on=True, **chip)["b_starved"]["holds"] is False


def test_a_chained_burst_that_is_really_low_fails_a():
    found = session(repeats=6, weak=(4, 1))
    assert found["a"]["holds"] is False
    assert [(o["run"], o["burst"], o["disturbed"]) for o in found["a_outliers"]] == [(4, 2, False)]


def heads(found):
    return [(o["run"], o["burst"], o["disturbed"]) for o in found["a_outliers"]]


def test_somebody_elses_signal_is_set_aside():
    def in_a_head_and_in_a_steady_part(blocks):
        return [(blocks[3].bursts[1] - 100, 500, -12.0), (blocks[7].bursts[2] + 12_000, 9_000, -14.0)]

    found = session(repeats=6, others=in_a_head_and_in_a_steady_part)
    assert heads(found) == [(3, 2, True), (7, 3, True)]
    assert found["a"]["holds"] is True


def test_what_is_set_aside_is_not_chosen_by_the_first_10_us():
    """A signal in those 10 us only: the burst stays in, and fails (a)."""

    found = session(repeats=6, others=lambda blocks: [(blocks[3].bursts[1] + 96 + 20, 70, -13.0)])
    assert heads(found) == [(3, 2, False)]
    assert found["a"]["holds"] is False


def test_a_cold_start_is_not_taken_for_somebody_elses_signal(good):
    cold = good["a_undisturbed"]["cold"]
    assert cold["bursts"] == good["a_numbers"]["cold_first_10us_db"]["n"] > 0 and cold["first_10us_db"]["max"] < -3


def test_heads_that_are_off_more_often_than_middles_fail_a_whatever_was_set_aside():
    found = session(repeats=6, others=lambda blocks: [(b.bursts[1] - 100, 500, -13.0) for b in blocks])
    assert found["a_undisturbed"]["chained"]["off_by_1db"] == 0
    assert found["a_first_against_middle"]["chained"]["p"] < 0.05 and found["a"]["holds"] is False


def test_fisher():
    assert analysis.fisher(3, 4, 1, 4) == pytest.approx(17 / 70)  # the lady tasting tea
    assert analysis.fisher(0, 5, 0, 5) == 1


def test_too_few_undisturbed_bursts_decide_nothing(monkeypatch):
    monkeypatch.setattr(analysis, "MIN_UNDISTURBED", {"a": 200, "c": 15})
    found = session()
    assert found["a"]["holds"] is found["c"]["holds"] is None


def test_references_too_close_together_are_unclear():
    found = session(lo_on_db=-93.0, lo_off_db=-150.0, coupling_db=-59.0)
    assert found["b_closed"]["holds"] is found["b_starved"]["holds"] is None
    assert "分不出來" in found["b_starved"]["why"]


def test_a_starved_run_that_uhd_did_not_report_is_not_counted_as_starved():
    assert session(faults={"tx_underflow": 0})["b_starved"]["holds"] is None


def test_after_a_starved_run_the_next_one_loses_one_packet_unless_closed_first(good):
    table = good["c_numbers"]
    assert table["starve/no_guard"]["late_samples"]["median"] == pytest.approx(s.SPP - s.HEAD_ZEROS, abs=8)
    assert table["starve/guard"]["full_power"] == 0  # 250 us of zeros less one packet: still cold
    assert table["starve_eob/guard"]["on_time"] == table["starve_eob/guard"]["runs"] > 0
    assert good["c"]["holds"] is True and "先補收尾" in good["c"]["why"]


def test_a_late_run_is_seen():
    opened = []

    def drop(piece):
        opened.append(piece) if piece.timed else None
        return piece.timed and len(opened) == 6

    found = session(drop=drop)
    assert found["c"]["holds"] is False and found["faults"]["tx_time_error"] >= 1


def test_a_shifted_start_is_measured():
    x = radio.render({"spans": [(1000, s.burst())], "on": [(0, 10**6)]}, 0, 6000)
    steady = float(np.mean(np.abs(x[4000:]) ** 2))
    assert analysis.onset(x, steady) == pytest.approx(1000 + s.HEAD_ZEROS + 96, abs=3)
    assert analysis.onset(x[:900], steady) is None


def test_clipping_spoils_the_whole_session():
    assert session(repeats=1, noise_db=0.0)["a"]["holds"] is None


def test_soak_without_a_believable_count_is_not_judged():
    assert chain(tx_burst_ack=0)["d"]["holds"] is None
    assert chain(unknown=2)["d"]["holds"] is None


def chain(drop_one=False, **counts):
    pieces, block = s.chain_schedule(FIRST, 0.1)
    sends = [(p.at + (40 * s.MS if drop_one and i == 20 else 0), p) for i, p in enumerate(pieces)]
    air = radio.fpga(sorted(sends, key=lambda q: q[0]) if not drop_one else sends)
    return analysis.soak(lambda at, n: radio.render(air, at, n), block, (FIRST - s.FS // 10, FIRST),
                         {k: air[k] for k in ("tx_underflow", "tx_time_error")} | {"tx_burst_ack": 1, "unknown": 0} | counts, {})


def test_soak():
    assert chain()["d"]["holds"] is True
    assert chain(drop_one=True)["d"]["holds"] is False


def kill_rows(after="off", leak=1e-3, confirm=True, off=1 / 30):
    """Rows of the other radio, 14 kHz off: idle, zeros, signal, SIGKILL at 3 s, off step at 5 s."""

    rng, k = np.random.default_rng(1), np.arange(s.MS)
    times, rows = np.arange(0, 7, 0.004), []
    for t in times:
        on = 1 <= t < 3 or (t >= 3 and after == "on" and (t < 5 or not confirm))
        x = (leak if on else leak * off) * np.exp(2j * np.pi * (s.LO_RX_HZ + 14e3) / s.FS * k)
        if 2 <= t < 3:
            x = x + 0.03 * np.exp(2j * np.pi * (s.TONE_RX_HZ + 14e3) / s.FS * k)
        rows.append(analysis.spectrum_row(x + rng.normal(0, 1e-4, (2, s.MS)).T @ (1, 1j)))
    events = {"idle": 0.0, "zeros": 1.0, "signal": 2.0, "killed": 3.02, "off_start": 5.0, "off_done": 5.2}
    return np.repeat(times, 4) + np.tile(np.arange(4) / 1000, len(times)), np.repeat(rows, 4, axis=0), events


def test_kill():
    off = analysis.kill_trial(*kill_rows())
    assert off["state"] == "off" and off["off_step_confirmed"] and off["lo_offset_khz"] == 14
    on = analysis.kill_trial(*kill_rows(after="on", confirm=False))
    assert on["state"] == "on" and not on["off_step_confirmed"]
    assert analysis.kill_trial(*kill_rows(leak=1e-6))["state"] == "unclear"
    assert analysis.kill_verdict([off] * 5)["holds"] is True
    assert analysis.kill_verdict([off, on])["holds"] is False
    assert analysis.kill_verdict([])["holds"] is None


def test_kill_with_off_below_the_noise():
    for off in (0.0, 1 / 150, 1 / 400):  # nothing; about 10 dB above and 2 dB below the noise of a bin
        found = analysis.kill_trial(*kill_rows(off=off))
        assert found["state"] == "off" and found["off_step_confirmed"] and found["separation_db"] > 30, found
    assert analysis.kill_trial(*kill_rows(after="on", off=0.0))["state"] == "on"


def dwell_rows(left_on=(), leak=1e-3, chip=0.0, missing=False, after="off"):
    """Rows of a whole dwell session: 2.5 s before it, the runs 14.3 kHz off, 2.5 s after it."""

    rng, k = np.random.default_rng(2), np.arange(s.MS)

    def some(lo, tone):
        x = lo * np.exp(2j * np.pi * (s.LO_RX_HZ + 14e3) / s.FS * k) + tone * np.exp(2j * np.pi * (s.TONE_RX_HZ + 14e3) / s.FS * k)
        return np.array([analysis.spectrum_row(x + rng.normal(0, 1e-4, (2, s.MS)).T @ (1, 1j)) for _ in range(60)])

    closed, idle, zeros, signal = some(0, 0), some(chip, 0), some(leak + chip, 0), some(leak + chip, 0.03)
    blocks = s.dwell_schedule(0)[1]
    which = np.zeros(2500 + 3000 + 21_500 + 2500, int)
    which[2500 + 2000 :] = 1
    for n, b in enumerate(blocks):
        at = 5500 + b.start // s.MS
        which[at : at + 200] = 2
        which[at + 200 : at + 300] = 1 if missing and n == 3 else 3
        if n in left_on:
            which[at + 300 : at + 1050] = 2
    if after == "on":
        which[-2600:] = 3
    which[-2500:] = which[-2500:] if after == "on" else 0
    turn = np.exp(2j * np.pi * 0.3 * np.arange(len(which)))[:, None, None]  # 300 Hz beside the bin
    rows = np.empty((len(which), *closed.shape[1:]), np.complex64)
    for i, part in enumerate((closed, idle, zeros, signal)):
        at = np.flatnonzero(which == i)
        rows[at] = part[at % 60]
    return rows * turn, 2500, len(which) - 2500


CLOSERS = s.CLOSERS * s.DWELL_REPEATS
STARVED = {"tx_underflow": 15}


def test_dwell_seen_by_the_other_radio():
    rows, began, ended = dwell_rows(chip=2e-5)
    found = analysis.dwell(rows, began, CLOSERS, STARVED, 0)
    assert found["b_closed"]["holds"] is found["b_starved"]["holds"] is True
    assert found["lo_db"]["separation"] > 25 and len(found["trials"]) == 20
    assert found["lo_db"]["device_open_idle"] > found["lo_db"]["device_closed"] + 3  # the open chip leaks: seen
    assert analysis.silent_again(rows, began, ended)["ok"] is True
    assert analysis.dwell(rows, began, CLOSERS, {"tx_underflow": 9}, 0)["b_starved"]["holds"] is None
    assert analysis.dwell(rows, began, CLOSERS, STARVED, 1)["b_closed"]["holds"] is None  # samples lost


def test_dwell_sees_an_amplifier_left_on():
    rows, began, _ = dwell_rows(left_on=(5,))  # the second run of "starve"
    found = analysis.dwell(rows, began, CLOSERS, STARVED, 0)
    assert found["b_closed"]["holds"] is True and found["b_starved"]["holds"] is False
    assert [n for n, t in enumerate(found["trials"]) if t["states"] != ["off", "off"]] == [5]


def test_dwell_that_cannot_be_judged():
    for rows, began, _ in (dwell_rows(leak=1e-6), dwell_rows(missing=True)):
        found = analysis.dwell(rows, began, CLOSERS, STARVED, 0)
        assert found["b_closed"]["holds"] is found["b_starved"]["holds"] is None


def test_a_carrier_that_stays_is_not_silence():
    rows, began, ended = dwell_rows(after="on")
    assert analysis.silent_again(rows, began, ended)["ok"] is False
    assert analysis.silent_again(np.tile(rows[:100], (80, 1, 1)), 2500, 5000)["ok"] is None  # nothing was ever heard


def test_two_views_that_disagree_decide_nothing():
    yes, no, unknown = (analysis.verdict(v, "x") for v in (True, False, None))
    for other, own, holds in ((yes, yes, True), (yes, unknown, True), (yes, None, True), (no, no, False), (no, unknown, False),
                              (yes, no, None), (no, yes, None), (unknown, yes, None)):
        assert analysis.both_views(other, own)["holds"] is holds
    assert analysis.both_views(None, yes) is None  # the other radio has not looked


def soak_process(folder, **streams):
    """``soak --simulate`` with a lock of its own, as a process; returned once its child has begun."""

    code = (f"import sys; sys.path.insert(0, {str(HERE)!r}); import probe; probe.HW_LOCK = {str(folder / 'hw')!r}; "
            f"sys.argv = ['probe.py', 'soak', '--simulate', '--soak-s', '15', '--out', {str(folder)!r}]; sys.exit(probe.main())")
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, **streams)
    assert json.loads(process.stdout.readline())["event"] == "opening"
    time.sleep(3)
    return process


def test_a_stop_works_when_stderr_cannot_be_written(tmp_path):
    with open("/dev/full", "w") as full:
        process = soak_process(tmp_path, stderr=full)
    began = time.monotonic()
    process.send_signal(signal.SIGTERM)
    out, _ = process.communicate(timeout=60)
    assert time.monotonic() - began < 8  # the run itself had 13 s to go
    assert '"stopped"' in out and '"off_done"' in out


def test_a_second_stop_does_not_cut_the_off_step_short(tmp_path):
    process = soak_process(tmp_path, stderr=subprocess.DEVNULL)
    process.send_signal(signal.SIGINT)
    events = []
    for line in process.stdout:
        events.append(json.loads(line))
        if events[-1]["event"] == "opening":
            process.send_signal(signal.SIGINT)
    process.wait(30)
    assert [e["event"] for e in events][-2:] == ["off-level", "off_done"]
    assert events[-1]["ok"] is True


def test_the_off_step_without_a_reference_does_not_cry_wolf(tmp_path, monkeypatch, capsys):
    args = type("Args", (), {})()
    for code, ok, words in ((0, True, ""), (probe.NO_REFERENCE, None, "缺參考值，無法確認"), (4, False, "USB")):
        monkeypatch.setattr(probe, "supervise", lambda *_, code=code: code)
        assert probe.switch_off(args, None) is (code == 0)
        seen = capsys.readouterr()
        assert json.loads(seen.out.splitlines()[-1])["ok"] is ok and words in seen.err
        assert ("USB" in seen.err) == (ok is False)


def test_the_radio_must_be_set_as_asked():
    good = {"tx_gain_db": 70.0, "rx_gain_db": 55.0, "tx_antenna": "TX/RX", "rx_antenna": "TX/RX", "tx_lo_offset_hz": 8e6}
    assert radio.readback_problems(good, 70.0, 55.0) == []
    for key, value in (("tx_gain_db", 89.75), ("rx_gain_db", 30.0), ("tx_antenna", "RX2"), ("rx_antenna", "RX2"),
                       ("tx_lo_offset_hz", 0.0), ("tx_gain_db", float("nan"))):
        assert len(radio.readback_problems(good | {key: value}, 70.0, 55.0)) == 1


def test_the_pcs_turn_is_given_back_on_every_way_out(tmp_path):
    wanted, lock = tmp_path / "lotus_rf_wanted", tmp_path / "lotus_rf.lock"

    def free() -> bool:
        with open(lock, "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    with pytest.raises(RuntimeError), probe.rf_turn(threading.Event(), tmp_path):
        assert wanted.exists() and not free()
        raise RuntimeError
    assert not wanted.exists() and free()
    with open(lock, "a") as other:  # a test is running: no turn
        fcntl.flock(other, fcntl.LOCK_SH)
        with pytest.raises(SystemExit), probe.rf_turn(threading.Event(), tmp_path, wait_s=0.1):
            pass
        assert not wanted.exists()
    code = (f"import sys, threading, time; from pathlib import Path; sys.path.insert(0, {str(HERE)!r}); import probe\n"
            f"with probe.rf_turn(threading.Event(), Path({str(tmp_path)!r})): print('in', flush=True); time.sleep(60)")
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == "in\n" and wanted.exists()
    process.kill()
    process.wait()
    until = time.monotonic() + 5
    while wanted.exists() and time.monotonic() < until:
        time.sleep(0.05)
    assert not wanted.exists() and free()


def test_the_decision():
    yes, no, unknown = (analysis.verdict(v, "") for v in (True, False, None))
    names = ("a", "b_closed", "b_starved", "b_killed", "c", "d")
    assert analysis.conclusion(dict.fromkeys(names, yes))[0]["decision"] == "B"
    assert analysis.conclusion(dict.fromkeys(names, yes) | {"c": no})[0]["decision"] == "A"
    assert analysis.conclusion(dict.fromkeys(names, yes) | {"d": unknown})[0]["decision"] is None
    assert analysis.conclusion({})[0]["decision"] is None


def test_everything_transmitted_is_inside_the_band():
    lo, image = s.TX_HZ + s.LO_OFFSET_HZ, s.TX_HZ + 2 * s.LO_OFFSET_HZ
    edges = [s.TX_HZ - s.FS / 2, image + s.FS / 2, lo - s.TX_BANDWIDTH_HZ / 2, lo + s.TX_BANDWIDTH_HZ / 2]
    assert 5_725e6 <= min(edges) and max(edges) <= 5_850e6
    assert s.TX_GAIN_DB <= 70 and max(s.DWELL_TX_GAINS_DB) <= 80 and s.RX_GAIN_DB <= 76


def test_no_send_of_a_starved_run_can_be_held_back_by_usb():
    for pieces, _ in (s.bench_schedule(0, 1), s.dwell_schedule(0, 1)):
        check_tails(pieces)


def check_tails(pieces):
    for i, piece in enumerate(pieces):
        if piece.play is not None and (i + 1 == len(pieces) or pieces[i + 1].sob or pieces[i + 1].eob):
            total = 0
            for p in reversed(pieces[: i + 1]):
                total += len(p.samples)
                assert not s._held_by_usb(total)
                if p.timed or total > s.AHEAD + s.BURST:
                    break
