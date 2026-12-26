"""When control packets change between the normal and the long-range opening (SPEC v6.1 5.2-5.4)."""

from __future__ import annotations

import itertools
import json

import pytest
from la_fakes import report

from ofdm_message_link.la.control_mode import ControlModeSelector, ControlModeSettings

PERIOD = 0.101
# Preamble SNR (dB) from which a control packet gets through; between the openings about 6 dB.
NEEDED = {"normal": 1.5, "long": -6.0}


class Driver:
    """One selector, a report every PERIOD and one burst of ours before each."""

    def __init__(self, **settings) -> None:
        self.selector = ControlModeSelector(ControlModeSettings(**settings))
        self.t = 0.0
        self.seq = 0
        self.data_long = False

    def step(self, snr, *, preambles=None, sent=1, session=1):
        """``snr`` None: the report heard nothing.  Returns (mode, reason) after it."""

        for index in range(sent):
            self.selector.on_sent(self.t + 0.01 + 0.001 * index)
        self.t += PERIOD
        self.seq += 1
        heard = (0 if snr is None else 1) if preambles is None else preambles
        self.selector.on_feedback(self.t, report(
            self.seq, self.t, snr=snr, preambles=heard, window_s=PERIOD, session_id=session))
        return self.now()

    def now(self, later=0.0):
        self.t += later
        decision = self.selector.decide(self.t, data_long=self.data_long)
        return decision.mode, decision.reason

    def settle(self):
        self.now()
        for _ in range(12):
            self.step(15.0)
        assert self.now() == ("normal", "good")
        return self


def test_starts_long_and_leaves_after_a_second_of_good_reports() -> None:
    driver = Driver()
    assert driver.now() == ("long", "start")
    modes = [driver.step(15.0)[0] for _ in range(12)]
    # The first good report starts the second: the 11th comes 1.01 s after it.
    assert modes == ["long"] * 10 + ["normal"] * 2


def test_a_second_with_few_reports_is_not_enough() -> None:
    selector = ControlModeSelector()
    selector.decide(0.0, data_long=False)
    for index in range(1, 6):
        t = 0.4 * index
        selector.on_feedback(t, report(index, t, snr=15.0, window_s=0.4, session_id=1))
        assert selector.decide(t, data_long=False).mode == ("normal" if index == 5 else "long")


def test_silence_enters_and_restarts_the_second() -> None:
    driver = Driver().settle()
    assert driver.now(0.49) == ("normal", "good")
    assert driver.now(0.02) == ("long", "silent")
    assert [driver.step(15.0)[0] for _ in range(11)] == ["long"] * 10 + ["normal"]


def test_a_silence_nobody_asked_about_still_restarts_the_second() -> None:
    driver = Driver()
    driver.now()
    for _ in range(8):
        driver.step(15.0)
    driver.t += 0.6
    assert [driver.step(15.0)[0] for _ in range(11)] == ["long"] * 10 + ["normal"]


def test_other_control_packets_count_as_hearing_the_peer() -> None:
    driver = Driver().settle()
    for _ in range(10):
        driver.t += 0.2
        driver.selector.on_heard(driver.t)
        assert driver.now() == ("normal", "good")


def test_two_weak_reports_enter() -> None:
    driver = Driver().settle()
    assert driver.step(2.9) == ("normal", "good")
    assert driver.step(3.0) == ("normal", "good")
    assert driver.step(2.0) == ("normal", "good")
    assert driver.step(None, sent=0) == ("normal", "good")  # says nothing about the SNR
    assert driver.step(2.0) == ("long", "weak")


@pytest.mark.parametrize("period", [0.005, 0.02, 0.05, 0.101])
def test_the_outcome_does_not_depend_on_how_often_the_peer_reports(period) -> None:
    """The same preambles, 200 a second, in reports of any length."""

    selector, t = ControlModeSelector(), 0.0
    count = round(period * 200)
    readings = itertools.cycle((-1.6, 1.4, 0.8, -0.6))  # dB around the mean

    def run(mean, seconds, until=None):
        nonlocal t
        begin = t
        while t < begin + seconds:
            for index in range(count):
                selector.on_sent(t + index * period / count)
            t += period
            heard = [] if mean is None else [mean + next(readings) for _ in range(count)]
            snr = sum(heard) / len(heard) if heard else None
            selector.on_feedback(t, report(0, t, snr=snr, preambles=len(heard),
                                           window_s=period, session_id=1))
            decision = selector.decide(t, data_long=False)
            if decision.mode == until:
                return t - begin, decision.reason
        return None

    assert run(5.0, 5.0, until="normal") is None
    after, reason = run(7.0, 5.0, until="normal")  # single readings go below 6 dB
    assert reason == "good" and 1.0 <= after <= 1.3
    assert run(4.0, 5.0, until="long") is None  # and below 3 dB
    after, reason = run(2.0, 5.0, until="long")
    assert reason == "weak" and 0.15 <= after <= 0.35
    run(9.0, 2.0)
    after, reason = run(None, 5.0, until="long")
    assert reason == "unheard" and 0.15 <= after <= 0.35


def test_the_mean_decides_and_the_last_reading_does_not() -> None:
    selector, t = ControlModeSelector(), 0.0
    for _ in range(12):
        t += PERIOD
        selector.on_feedback(t, report(0, t, snr=8.0, snr_last_db=-5.0, window_s=PERIOD,
                                       session_id=1))
        mode = selector.decide(t, data_long=False).mode
    assert mode == "normal" and selector.snapshot()["peer_hears_us_snr_db"] == 8.0
    for _ in range(3):
        t += PERIOD
        selector.on_feedback(t, report(0, t, snr=1.0, snr_last_db=20.0, window_s=PERIOD,
                                       session_id=1))
    assert selector.decide(t, data_long=False).reason == "weak"


def test_unheard_bursts_enter_and_an_idle_node_does_not() -> None:
    driver = Driver().settle()
    for _ in range(6):
        assert driver.step(None, sent=0) == ("normal", "good")
    driver.step(15.0)
    assert driver.step(None, sent=2) == ("normal", "good")
    assert driver.step(None, sent=1) == ("long", "unheard")

    driver = Driver().settle()  # one burst per report, as with control packets alone
    assert [driver.step(None)[1] for _ in range(3)] == ["good", "good", "unheard"]


def test_unheard_bursts_restart_the_second_and_a_single_empty_report_does_not() -> None:
    driver = Driver()
    driver.now()
    good = [driver.step(15.0)[0] for _ in range(5)]
    assert driver.step(None)[0] == "long"  # one burst lost: the second goes on
    good += [driver.step(15.0)[0] for _ in range(5)]
    assert good == ["long"] * 9 + ["normal"]

    driver = Driver()
    driver.now()
    for snr in (15.0,) * 6 + (None,) * 6:
        assert driver.step(snr)[0] == "long"
    assert [driver.step(15.0)[0] for _ in range(11)] == ["long"] * 10 + ["normal"]


def test_preambles_without_an_snr_are_neither_weak_nor_unheard() -> None:
    driver = Driver().settle()
    for _ in range(4):
        assert driver.step(None, preambles=3, sent=3) == ("normal", "good")


def test_long_range_data_takes_the_control_packets_along() -> None:
    driver = Driver().settle()
    driver.data_long = True
    assert driver.now() == ("long", "data")
    for _ in range(12):
        assert driver.step(15.0) == ("long", "data")
    driver.data_long = False
    modes = [driver.step(15.0)[0] for _ in range(11)]
    assert modes == ["long"] * 10 + ["normal"]


def test_no_flapping_between_the_two_thresholds() -> None:
    normal, long = Driver().settle(), Driver()
    long.now()
    for index in range(100):
        snr = 3.2 + 2.6 * (index % 2)
        assert normal.step(snr)[0] == "normal"
        assert long.step(snr)[0] == "long"
    for _ in range(20):  # one report below the exit threshold restarts the second
        assert [long.step(snr)[0] for snr in (8.0,) * 8 + (5.9,)] == ["long"] * 9


def test_a_restarted_peer_is_judged_afresh() -> None:
    driver = Driver().settle()
    driver.step(2.0)
    assert driver.step(2.0, session=2) == ("normal", "good")  # one weak report of the new one
    assert driver.step(2.0, session=2) == ("long", "weak")

    driver = Driver()
    driver.now()
    for _ in range(8):
        driver.step(15.0)
    assert [driver.step(15.0, session=2)[0] for _ in range(11)] == ["long"] * 10 + ["normal"]


def test_the_settings_are_used_and_a_pinned_mode_never_moves() -> None:
    driver = Driver(enter_snr_db=10.0, exit_snr_db=14.0, silent_s=0.2, exit_hold_s=0.45)
    driver.now()
    assert [driver.step(14.0)[0] for _ in range(6)] == ["long"] * 5 + ["normal"]
    assert [driver.step(9.0)[0] for _ in range(2)] == ["normal", "long"]
    for mode in ("normal", "long"):
        driver = Driver(mode=mode)
        for snr in (None, -5.0, 20.0, 20.0):
            assert driver.step(snr, sent=5) == (mode, "fixed")
        assert driver.now(5.0) == (mode, "fixed")
    with pytest.raises(ValueError, match="la.control.mode"):
        ControlModeSettings(mode="far")


def test_the_snapshot_is_json() -> None:
    driver = Driver().settle()
    state = json.loads(json.dumps(driver.selector.snapshot()))
    assert state["mode"] == "normal" and state["reason"] == "good"
    assert state["peer_hears_us_snr_db"] == 15.0


# -- two nodes ------------------------------------------------------------------------------


class Node:
    def __init__(self, session: int) -> None:
        self.selector = ControlModeSelector()
        self.session = session
        self.heard: list[float] = []
        self.last_report = None
        self.mode = "long"


class Pair:
    """A node each at two ends, sending a report every PERIOD, half a period apart."""

    def __init__(self) -> None:
        self.nodes = {"car": Node(1), "rsu": Node(2)}
        self.snr = {"car": 15.0, "rsu": 15.0}  # of what that node sends, at the other one
        self.t = 0.0
        self.log: list[tuple[float, str, str, str]] = []

    def run(self, seconds: float) -> list[tuple[float, str, str, str]]:
        """Changes of mode in that time: (seconds from its start, node, mode, reason)."""

        begin, first = self.t, len(self.log)
        while self.t < begin + seconds:
            for name, other in (("car", "rsu"), ("rsu", "car")):
                self._send(name, other)
                self.t += PERIOD / 2
        return [(round(t - begin, 3), *rest) for t, *rest in self.log[first:]]

    def _send(self, name: str, other: str) -> None:
        node, peer = self.nodes[name], self.nodes[other]
        decision = node.selector.decide(self.t, data_long=False)
        if decision.mode != node.mode:
            self.log.append((self.t, name, decision.mode, decision.reason))
            node.mode = decision.mode
        node.selector.on_sent(self.t)
        said, node.heard = node.heard, []
        window = 0.0 if node.last_report is None else self.t - node.last_report
        node.last_report = self.t
        if self.snr[name] < NEEDED[decision.mode]:
            return
        peer.heard.append(self.snr[name])
        peer.selector.on_feedback(self.t, report(
            0, self.t, snr=sum(said) / len(said) if said else None, preambles=len(said),
            window_s=window, session_id=node.session))

    def restart(self, name: str) -> None:
        self.nodes[name] = Node(self.nodes[name].session + 10)

    @property
    def modes(self) -> tuple[str, str]:
        return self.nodes["car"].mode, self.nodes["rsu"].mode


@pytest.fixture
def pair() -> Pair:
    pair = Pair()
    changes = pair.run(3.0)
    assert [change[2] for change in changes] == ["normal", "normal"]
    assert all(1.0 <= change[0] <= 1.5 for change in changes)
    return pair


def test_weak_uplink_and_good_downlink(pair) -> None:
    """SPEC v6.1 5.4: the car drives away from the RSU and comes back."""

    pair.snr = {"car": 2.0, "rsu": 12.0}
    ((after, *change),) = pair.run(3.0)
    assert change == ["car", "long", "weak"] and after <= 0.5
    pair.snr["car"] = -20.0  # the RSU hears nothing at all; the car still hears the RSU
    ((after, *change),) = pair.run(3.0)
    assert change == ["rsu", "long", "silent"] and after <= 0.7
    assert pair.modes == ("long", "long")
    pair.snr = {"car": 15.0, "rsu": 15.0}
    changes = pair.run(3.0)
    assert sorted(change[1:] for change in changes) == [
        ("car", "normal", "good"), ("rsu", "normal", "good")]
    assert all(1.0 <= change[0] <= 1.5 for change in changes)


def test_one_direction_cut_at_once(pair) -> None:
    pair.snr["car"] = -20.0
    changes = pair.run(3.0)
    assert sorted(change[1:] for change in changes) == [
        ("car", "long", "unheard"), ("rsu", "long", "silent")]
    assert all(change[0] <= 1.0 for change in changes)


def test_both_directions_cut_and_back(pair) -> None:
    pair.snr = {"car": -20.0, "rsu": -20.0}
    changes = pair.run(3.0)
    assert sorted(change[1:] for change in changes) == [
        ("car", "long", "silent"), ("rsu", "long", "silent")]
    assert all(change[0] <= 0.7 for change in changes)
    pair.snr = {"car": 4.0, "rsu": 4.0}
    assert pair.run(3.0) == []  # heard again, not well enough to leave
    pair.snr = {"car": 9.0, "rsu": 9.0}
    changes = pair.run(3.0)
    assert [change[2] for change in changes] == ["normal", "normal"]
    assert all(1.0 <= change[0] <= 1.5 for change in changes)


def test_growing_weaker_slowly_changes_each_node_once(pair) -> None:
    changes = []
    for tenth in range(150, -51, -1):  # 15 dB to -5 dB in 20 s
        pair.snr = {"car": tenth / 10, "rsu": tenth / 10}
        changes += pair.run(PERIOD)
    assert sorted(change[1:] for change in changes) == [
        ("car", "long", "weak"), ("rsu", "long", "weak")]


def test_a_node_restarts(pair) -> None:
    pair.restart("car")
    changes = pair.run(3.0)
    # Too short a break for the RSU to notice; the car starts long and joins again.
    assert [change[1:] for change in changes] == [("car", "normal", "good")]
    assert 1.0 <= changes[0][0] <= 1.5

    rsu = pair.nodes["rsu"]  # and now the car is off for two seconds
    for _ in range(20):
        rsu.mode = rsu.selector.decide(pair.t, data_long=False).mode
        rsu.selector.on_sent(pair.t)
        pair.t += PERIOD
    assert pair.modes[1] == "long"
    pair.restart("car")
    changes = pair.run(3.0)
    assert sorted(change[1] for change in changes) == ["car", "rsu"]
    assert all(1.0 <= change[0] <= 1.5 for change in changes)
