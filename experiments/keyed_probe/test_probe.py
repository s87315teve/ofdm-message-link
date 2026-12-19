"""The analysis on made-up IQ: each state it must tell apart, and the cases it must refuse to judge.

    cd <repo>; PYTHONPATH=src python -m pytest -q experiments/keyed_probe/test_probe.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "src")]

import analysis  # noqa: E402
import radio  # noqa: E402
import schedule as s  # noqa: E402

FIRST = 12_345_678_901


def session(repeats=3, stuck_on=False, drop=None, faults=None, **render):
    """A bench session through the model of the radio; ``drop``: pieces that arrive too late."""

    pieces, blocks = s.bench_schedule(FIRST, repeats)
    sends = [(p.at + (30 * s.MS if drop and drop(p) else 0), p) for p in pieces]
    air = radio.fpga(sends, stuck_on)
    counted = {k: air[k] for k in ("tx_underflow", "tx_time_error")} | (faults or {})
    return analysis.bench(lambda at, n: radio.render(air, at, n, **render), blocks,
                          (FIRST - s.FS // 5, FIRST - s.FS // 10), counted)


@pytest.fixture(scope="module")
def good():
    return session()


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


def test_references_too_close_together_are_unclear():
    found = session(lo_off_db=-60.0)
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


def chain(drop_one=False):
    pieces, block = s.chain_schedule(FIRST, 0.1)
    sends = [(p.at + (40 * s.MS if drop_one and i == 20 else 0), p) for i, p in enumerate(pieces)]
    air = radio.fpga(sorted(sends, key=lambda q: q[0]) if not drop_one else sends)
    return analysis.soak(lambda at, n: radio.render(air, at, n), block, (FIRST - s.FS // 10, FIRST),
                         {k: air[k] for k in ("tx_underflow", "tx_time_error")}, {})


def test_soak():
    assert chain()["d"]["holds"] is True
    assert chain(drop_one=True)["d"]["holds"] is False


def kill_rows(after="off", leak=1e-3, confirm=True):
    """Rows of the other radio, 14 kHz off: idle, zeros, signal, SIGKILL at 3 s, off step at 5 s."""

    rng, k = np.random.default_rng(1), np.arange(s.MS)
    times, rows = np.arange(0, 7, 0.004), []
    for t in times:
        on = 1 <= t < 3 or (t >= 3 and after == "on" and (t < 5 or not confirm))
        x = (leak if on else leak / 30) * np.exp(2j * np.pi * (s.LO_RX_HZ + 14e3) / s.FS * k)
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
    assert analysis.kill_trial(*kill_rows(leak=5e-6))["state"] == "unclear"
    assert analysis.kill_verdict([off] * 5)["holds"] is True
    assert analysis.kill_verdict([off, on])["holds"] is False
    assert analysis.kill_verdict([])["holds"] is None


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
    assert s.TX_GAIN_DB <= 70 and s.RX_GAIN_DB <= 76


def test_no_send_of_a_starved_run_can_be_held_back_by_usb():
    pieces, _ = s.bench_schedule(0, 1)
    for i, piece in enumerate(pieces):
        if piece.play is not None and (i + 1 == len(pieces) or pieces[i + 1].sob or pieces[i + 1].eob):
            total = 0
            for p in reversed(pieces[: i + 1]):
                total += len(p.samples)
                assert not s._held_by_usb(total)
                if p.timed:
                    break
