import io
import itertools
import json
import threading
import time
from dataclasses import dataclass, replace

import numpy as np
import pytest
from la_fakes import LADDER, context, report

from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_message_link.la.api import BurstReport, Decision, ReporterContext, RxHealth
from ofdm_message_link.la.control_mode import ControlModeSelector, ControlModeSettings
from ofdm_message_link.la.controller import (
    FLAG_CONTROL_ONLY,
    FLAG_TX_QUEUE_NONEMPTY,
    ControlContext,
    ControlVerdict,
    DecodedControl,
    LinkController,
)
from ofdm_message_link.la.olla import OllaLinkAdaptation
from ofdm_message_link.la.reporter import DefaultReporter

HEALTH = RxHealth(0, 0, 0, clipping_seen=False, decode_backlog=False)
CONTEXT = ControlContext(t_s=0.0, mcs_index=8, link_snr_db=15.0, control_sequence=0)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeLa:
    def __init__(self):
        self.mcs = 12
        self.reason = "init"
        self.feedback = []
        self.sent = []

    def on_sent(self, burst):
        self.sent.append(burst)

    def on_feedback(self, report):
        self.feedback.append(report)

    def decide(self, now_s):
        return Decision(self.mcs, self.reason, snr_eff_db=15.0, offset_db=0.5)

    def snapshot(self):
        return {"snr_f_db": 14.5, "offset_db": 0.5}


class FakeReporter:
    reporter_id = 7

    def __init__(self):
        self.is_due = False
        self.due_at = None
        self.calls = []
        self.built = 0

    def on_preambles(self, now_s, snr_db, *, control_only):
        self.calls.append(("preambles", now_s, tuple(snr_db), control_only))

    def on_burst(self, report):
        self.calls.append(("burst", report))

    def on_rx_health(self, now_s, health):
        self.calls.append(("health", now_s, health))

    def due(self, now_s):
        return self.is_due

    def next_due_s(self, now_s):
        return self.due_at

    def build(self, now_s):
        self.built += 1
        return report(self.built, None, ok=10 * self.built)


class FakeCodec:
    """Encodes to Python reprs so tests can read what was sent."""

    def __init__(self):
        self.inbox = {}

    def encode_link_header(self, *, src_node, dst_node, flags):
        return json.dumps(["H", src_node, dst_node, flags]).encode()

    def encode_feedback(self, report, *, src_node, dst_node, flags):
        key = len(self.inbox)
        self.inbox[key] = report
        return json.dumps(["F", src_node, dst_node, flags, key]).encode()

    def decode(self, payload):
        try:
            item = json.loads(payload)
        except ValueError:
            return None
        feedback = self.inbox[item[4]] if item[0] == "F" else None
        return DecodedControl(item[1], item[2], item[3], feedback)


def _controller(**kw):
    clock = Clock()
    la = FakeLa()
    reporter = FakeReporter()
    codec = FakeCodec()
    log = io.StringIO()
    events = []
    values = dict(
        node_id=1, peer_id=2, la=la, reporter=reporter, ladder=LADDER,
        control_entry=mcs_entry(8), clock=clock, la_log=log, sample_rate=5e6,
        codec=codec, on_event=lambda kind, record: events.append((kind, record)),
    )
    values.update(kw)
    return LinkController(**values), clock, la, reporter, codec, log, events


def _log_lines(log):
    return [json.loads(line) for line in log.getvalue().splitlines()]


def _peer_feedback(codec, seq, **kw):
    return codec.encode_feedback(report(seq, None, **kw), src_node=2, dst_node=1, flags=0)


# -- ControlHandler ---------------------------------------------------------


def test_own_burst_is_dropped_and_counted():
    ctl, _, la, _, codec, _, _ = _controller()
    own = codec.encode_link_header(src_node=1, dst_node=2, flags=0)
    assert ctl.on_control(own, CONTEXT) is ControlVerdict.DROP_BURST
    own_feedback = codec.encode_feedback(report(1, None), src_node=1, dst_node=2, flags=0)
    assert ctl.on_control(own_feedback, CONTEXT) is ControlVerdict.DROP_BURST
    assert ctl.snapshot()["own_bursts_heard"] == 2 and la.feedback == []


def test_peer_feedback_reaches_the_la_with_the_receive_time():
    ctl, clock, la, _, codec, _, _ = _controller()
    clock.t = 12.5
    assert ctl.on_control(_peer_feedback(codec, 3), CONTEXT) is ControlVerdict.ACCEPT
    assert [r.report_seq for r in la.feedback] == [3]
    assert la.feedback[0].received_t_s == 12.5
    assert ctl.snapshot()["feedback_received"] == 1


def test_link_header_other_destination_and_garbage_are_accepted():
    ctl, _, la, _, codec, _, _ = _controller()
    header = codec.encode_link_header(src_node=2, dst_node=1, flags=0)
    assert ctl.on_control(header, CONTEXT) is ControlVerdict.ACCEPT
    other = codec.encode_feedback(report(1, None), src_node=2, dst_node=9, flags=0)
    assert ctl.on_control(other, CONTEXT) is ControlVerdict.ACCEPT
    assert ctl.on_control(b"\xff\x00garbage", CONTEXT) is ControlVerdict.ACCEPT
    snap = ctl.snapshot()
    assert (snap["control_other_dst"], snap["control_undecodable"]) == (1, 1)
    assert la.feedback == []


def test_feedback_events_are_rate_limited_but_all_logged():
    ctl, clock, _, _, codec, log, events = _controller()
    for seq in range(1, 51):  # 1 s at 50 reports/s
        clock.t = seq * 0.02
        ctl.on_control(_peer_feedback(codec, seq), CONTEXT)
    feedback_events = [e for e in events if e[0] == "feedback"]
    assert 9 <= len(feedback_events) <= 11
    assert len([e for e in _log_lines(log) if e["event"] == "feedback"]) == 50
    assert feedback_events[0][1]["offset_db"] == 0.5


def test_peer_loss_and_feedback_age_in_the_snapshot():
    ctl, clock, _, _, codec, _, _ = _controller()
    clock.t = 1.0
    ctl.on_control(_peer_feedback(codec, 1, ok=100, lost=0), CONTEXT)
    clock.t = 1.02
    ctl.on_control(_peer_feedback(codec, 2, ok=190, lost=10), CONTEXT)
    clock.t = 1.1
    snap = ctl.snapshot()
    assert snap["peer_loss_10s"] == pytest.approx(0.1)
    assert snap["feedback_age_s"] == pytest.approx(0.08)
    assert snap["stale"] is False and snap["feedback_stale"] == 0
    clock.t = 1.7
    snap = ctl.snapshot()
    assert snap["stale"] is True and snap["feedback_stale"] == 1
    clock.t = 12.0
    assert ctl.snapshot()["peer_loss_10s"] is None


# -- BurstPolicy --------------------------------------------------------------


def test_decisions_pick_the_entry_and_changes_are_logged_once():
    ctl, clock, la, _, _, log, events = _controller()
    assert ctl.entry_for_next_burst(0.0) == mcs_entry(12)
    assert ctl.entry_for_next_burst(0.01) == mcs_entry(12)
    la.mcs, la.reason = 15, "up"
    assert ctl.entry_for_next_burst(0.02) == mcs_entry(15)
    changes = [e for e in _log_lines(log) if e["event"] == "la"]
    assert [(c["mcs_index"], c["previous"], c["reason"]) for c in changes] == [
        (12, None, "init"), (15, 12, "up")]
    assert [e[1]["mcs_index"] for e in events if e[0] == "la"] == [12, 15]
    assert ctl.snapshot()["decisions"] == 2


def test_invalid_decision_falls_back_to_a_slower_rung():
    ctl, _, la, _, _, log, _ = _controller()
    la.mcs = 11  # hidden entry
    assert ctl.entry_for_next_burst(0.0) == mcs_entry(10)
    la.mcs = 99
    assert ctl.entry_for_next_burst(0.1) == mcs_entry(8)
    la.mcs = 14  # transmit-visible, off the ladder: allowed
    assert ctl.entry_for_next_burst(0.2) == mcs_entry(14)
    assert ctl.snapshot()["invalid_decisions"] == 2
    assert [e["used"] for e in _log_lines(log) if e["event"] == "invalid"] == [10, 8]


def test_data_burst_carries_a_link_header_when_no_report_is_due():
    ctl, _, _, reporter, codec, _, _ = _controller()
    plan = ctl.control_plan(0.0, idle=False)
    assert len(plan.payloads) == 1 and not plan.standalone
    decoded = codec.decode(plan.payloads[0])
    assert (decoded.src_node, decoded.dst_node, decoded.feedback) == (1, 2, None)
    assert decoded.flags == FLAG_TX_QUEUE_NONEMPTY
    assert ctl.control_plan(0.0, idle=True).payloads == ()
    assert reporter.built == 0


def test_idle_report_goes_in_a_control_only_burst():
    ctl, _, _, reporter, codec, _, _ = _controller()
    reporter.is_due = True
    plan = ctl.control_plan(0.0, idle=True)
    decoded = codec.decode(plan.payloads[0])
    assert decoded.flags == FLAG_CONTROL_ONLY and decoded.feedback.report_seq == 1
    assert not plan.standalone
    assert ctl.control_entry() == mcs_entry(8)
    assert ctl.snapshot()["feedback_sent"] == 1


def test_robust_copy_at_the_control_mcs_every_100_ms_while_data_uses_a_high_mcs():
    ctl, _, la, reporter, codec, _, _ = _controller()
    la.mcs = 15
    reporter.is_due = True
    ctl.entry_for_next_burst(0.0)
    first = ctl.control_plan(0.0, idle=False)
    assert first.standalone
    assert codec.decode(first.payloads[0]).flags == FLAG_CONTROL_ONLY
    piggy = ctl.control_plan(0.02, idle=False)
    assert not piggy.standalone
    assert codec.decode(piggy.payloads[0]).flags == FLAG_TX_QUEUE_NONEMPTY
    assert ctl.control_plan(0.1, idle=False).standalone


def test_no_robust_copy_needed_when_data_goes_at_a_low_mcs():
    ctl, _, la, reporter, _, _, _ = _controller()
    la.mcs = 9
    reporter.is_due = True
    ctl.entry_for_next_burst(0.0)
    assert not any(ctl.control_plan(0.05 * i, idle=False).standalone for i in range(10))


def _long_range(**settings):
    """A controller of the new format; (step, controller, ...): one report each way, 0.101 s."""

    ctl, clock, la, reporter, codec, log, events = _controller(
        control_entry=mcs_entry(24), long_control_entry=mcs_entry(20), v6_tx=True,
        robust_mcs=24, control_mode=ControlModeSelector(ControlModeSettings(**settings)),
    )
    la.mcs = 33
    reporter.is_due = True
    seq = itertools.count(1)

    def step(snr, number=None):
        ctl.entry_for_next_burst(clock.t)
        plan = ctl.control_plan(clock.t, idle=False)
        assert plan.standalone  # whatever the data rate, and every time
        ctl.on_sent(_Burst((0,), ("d",), 33, 1000), clock.t)
        clock.t += 0.101
        if snr is not None:
            number = next(seq) if number is None else number
            ctl.on_control(_peer_feedback(codec, number, snr=snr, window_s=0.1), CONTEXT)
        return ctl.control_entry().index

    return step, ctl, la, log


def test_the_control_rate_follows_how_the_peer_hears_us():
    step, ctl, la, log = _long_range()
    assert [step(15.0) for _ in range(12)] == [20] * 11 + [24]
    assert ctl.snapshot()["control_mode"] == {
        "setting": "auto", "mode": "normal", "reason": "good", "peer_hears_us_snr_db": 15.0,
        "good_reports": 12, "mcs_index": 24,
    }
    assert [step(2.0) for _ in range(3)] == [24, 24, 20]  # two weak reports
    assert ctl.snapshot()["control_mode"]["reason"] == "weak"
    assert [step(15.0) for _ in range(13)][-1] == 24
    assert [step(None) for _ in range(7)][-3:] == [24, 20, 20]  # 0.5 s of silence
    changes = [(r["mode"], r["reason"], r["mcs_index"]) for r in _log_lines(log)
               if r["event"] == "control_mode"]
    assert changes == [("long", "start", 20), ("normal", "good", 24), ("long", "weak", 20),
                       ("normal", "good", 24), ("long", "silent", 20)]


def test_an_old_copy_of_a_report_does_not_count_as_another():
    step, ctl, *_ = _long_range()
    for _ in range(12):
        step(15.0)
    step(2.0, number=100)
    step(2.0, number=100)
    assert step(15.0, number=101) == 24
    step(2.0, number=102)
    step(2.0, number=103)
    assert step(15.0, number=104) == 20


def test_long_range_data_keep_the_control_bursts_long():
    step, ctl, la, _ = _long_range()
    for _ in range(12):
        step(15.0)
    la.mcs = 21
    assert step(15.0) == 20
    assert ctl.snapshot()["control_mode"]["reason"] == "data"


def test_a_pinned_control_mode_stays():
    for mode, index in (("normal", 24), ("long", 20)):
        step, ctl, *_ = _long_range(mode=mode)
        assert {step(snr) for snr in (15.0, None, -3.0, -3.0, 20.0)} == {index}
        assert ctl.snapshot()["control_mode"]["reason"] == "fixed"


class _Extras(DefaultReporter):
    """PRISM's TlvReporter in short: what waits in ``queue`` makes a report due at once."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.queue = []

    def next_due_s(self, now_s):
        due = super().next_due_s(now_s)
        if self.queue and self._last_report_t is not None:
            return min(due, self._last_report_t + self.period_s)
        return due

    def build(self, now_s):
        extras, self.queue = tuple(self.queue), []
        return replace(super().build(now_s), extras=extras)


def _reports_of(ctl, clock, codec, reporter, *, seconds, extras=(), failures=(), data_ms=10**6,
                sending=True):
    """Data heard every 5 ms up to ``data_ms``, 1 ms steps; (time in ms, report) of what is sent."""

    out, fails = [], 0
    for ms in range(int(seconds * 1000)):
        clock.t = 1.0 + ms / 1000
        if ms in extras:
            reporter.queue.append((0x80, bytes(20)))
        heard = ms < data_ms and ms % 5 == 2
        fails += ms in failures
        burst = BurstReport(clock.t, ms, 33, 15.0, 1, int(ms % 50 == 2), True)
        if heard or ms == 0 or ms in failures:
            ctl.on_receive(clock.t, snrs=(15.0,) if heard else (),
                           bursts=(burst,) if heard else (),
                           health=replace(HEALTH, fcs_fail_total=fails))
        if sending and ms % 5 == 0:
            ctl.entry_for_next_burst(clock.t)
            plan = ctl.control_plan(clock.t, idle=False)
        elif ctl.idle_wait_s(clock.t) == 0.0:
            plan = ctl.control_plan(clock.t, idle=True)
        else:
            continue
        kind, *_, key = json.loads(plan.payloads[0]) if plan.payloads else ("", 0)
        if kind == "F":
            assert plan.standalone or not sending or ms % 5
            out.append((ms, codec.inbox[key]))
    return out


def _with_statistics(period_ms=5.0):
    reporter = _Extras(ReporterContext(1, 2), period_ms=period_ms, session_id=1)
    ctl, clock, la, _, codec, *_ = _controller(
        control_entry=mcs_entry(24), long_control_entry=mcs_entry(20), v6_tx=True,
        robust_mcs=24, control_mode=ControlModeSelector(), reporter=reporter,
    )
    la.mcs = 33
    return ctl, clock, codec, reporter


@pytest.mark.parametrize("period_ms", [5.0, 20.0, 101.0])
def test_statistics_alone_go_every_tenth_of_a_second_and_none_is_left_out(period_ms):
    ctl, clock, codec, reporter = _with_statistics(period_ms)
    sent = _reports_of(ctl, clock, codec, reporter, seconds=2.0)
    gaps = [b - a for (a, _), (b, _) in itertools.pairwise(sent)]
    assert all(100 <= gap <= 110 for gap in gaps) and len(sent) >= 18
    last_ms, last = sent[-1]
    assert last.data_ok_total == len(range(2, last_ms + 1, 5))
    assert last.data_lost_total == len(range(2, last_ms + 1, 50))
    assert sum(report.preambles for _, report in sent) == last.data_ok_total
    assert min(report.preambles for _, report in sent[1:]) >= 20


def test_a_node_with_nothing_to_send_reports_as_often():
    ctl, clock, codec, reporter = _with_statistics()
    sent = _reports_of(ctl, clock, codec, reporter, seconds=1.3, data_ms=1050, sending=False)
    heard = len(range(2, 1050, 5))
    complete = [ms for ms, report in sent if report.data_ok_total == heard]
    # The last data came within a tenth of a second; its end does not wait for the keepalive.
    before = max(ms for ms, _ in sent if ms < complete[0])
    assert before < 1047 and complete[0] - before == 100


def test_a_report_with_extras_goes_at_once_and_takes_the_statistics_along():
    ctl, clock, codec, reporter = _with_statistics()
    extras = (333, 341, 777, 1504)
    sent = _reports_of(ctl, clock, codec, reporter, seconds=2.0, extras=extras)
    with_extras = [(ms, report) for ms, report in sent if report.extras]
    assert [ms - want for (ms, _), want in zip(with_extras, extras, strict=True)] == [0] * 4
    for ms, sent_report in with_extras:
        assert sent_report.data_ok_total == len(range(2, ms + 1, 5))
    # The tenth of a second starts again with them.
    others = [ms for ms, report in sent if not report.extras]
    assert all(ms - before >= 100 for ms in others for before, _ in sent if before < ms)
    assert max(b - a for (a, _), (b, _) in itertools.pairwise(sent)) <= 110


def test_failed_bursts_are_statistics_too():
    ctl, clock, codec, reporter = _with_statistics()
    sent = _reports_of(ctl, clock, codec, reporter, seconds=1.0, data_ms=0,
                       failures=range(300, 700, 5))
    assert [ms for ms, _ in sent if ms < 300] == [200]
    during = [ms for ms, _ in sent if 300 <= ms < 710]
    assert during[0] == 300 and all(b - a == 100 for a, b in itertools.pairwise(during))
    assert sent[-1][1].psdu_fcs_fail_total == 80


def test_without_a_control_mode_the_reporter_hears_everything_at_once():
    ctl, _, _, reporter, *_ = _controller()
    burst = BurstReport(0.0, 5, 12, 15.0, 1, 0, True)
    for t in (0.0, 0.001):
        ctl.control_plan(t, idle=False)
        ctl.on_receive(t, snrs=(), bursts=(burst,), health=HEALTH)
    assert [call[0] for call in reporter.calls] == ["burst", "health"] * 2


def test_without_the_new_format_there_is_no_control_mode():
    ctl, *_ = _controller()
    assert ctl.snapshot()["control_mode"] is None
    with pytest.raises(ValueError, match="go together"):
        _controller(long_control_entry=mcs_entry(20))


def test_idle_wait_follows_the_reporter():
    ctl, _, _, reporter, _, _, _ = _controller()
    assert ctl.idle_wait_s(1.0) is None
    reporter.due_at = 1.01
    assert ctl.idle_wait_s(1.0) == pytest.approx(0.01)
    assert ctl.idle_wait_s(2.0) == 0.0


@dataclass
class _Burst:
    sequences: tuple
    datagrams: tuple
    mcs_index: int
    sample_count: int


def test_sent_bursts_reach_the_la():
    ctl, _, la, _, _, _, _ = _controller()
    ctl.set_tx_gain(-5.0)
    ctl.on_sent(_Burst((100, 101, 102), ("a", "b", "c"), 12, 50_000), 3.0)
    ctl.on_sent(_Burst((), (), 8, 2_400), 3.1)
    data, control = la.sent
    assert (data.first_sequence, data.subframes, data.mcs_index) == (100, 3, 12)
    assert data.airtime_s == pytest.approx(0.01) and data.tx_gain_db == -5.0
    assert not data.control_only
    assert control.control_only and control.first_sequence is None
    assert ctl.snapshot()["control_bursts"] == 1


# -- fixed mode ------------------------------------------------------------------


def test_fixed_mode_and_freezing():
    ctl, _, la, _, _, log, _ = _controller()
    ctl.entry_for_next_burst(0.0)
    ctl.set_fixed(mcs_entry(14))
    assert ctl.mode == "fixed"
    assert ctl.entry_for_next_burst(0.1) == mcs_entry(14)
    la.mcs = 16
    assert ctl.entry_for_next_burst(0.2) == mcs_entry(14)
    ctl.set_la_mode("auto")
    assert ctl.entry_for_next_burst(0.3) == mcs_entry(16)
    ctl.set_la_mode("fixed")
    la.mcs = 8
    assert ctl.entry_for_next_burst(0.4) == mcs_entry(16)
    assert ctl.snapshot()["reason"] == "fixed"
    with pytest.raises(ValueError):
        ctl.set_fixed(mcs_entry(4))
    with pytest.raises(ValueError):
        ctl.set_la_mode("manual")
    assert [e["mode"] for e in _log_lines(log) if e["event"] == "mode"] == [
        "fixed", "auto", "fixed"]


def test_mark_goes_to_the_log():
    ctl, clock, *_, log, _ = _controller()
    clock.t = 4.0
    ctl.mark("gain step")
    assert _log_lines(log)[-1] == {"event": "mark", "t": 4.0, "text": "gain step"}


# -- ReceiveObserver ----------------------------------------------------------------


def test_receive_observations_reach_the_reporter():
    ctl, _, _, reporter, _, _, _ = _controller()
    data = BurstReport(1.0, 5, 12, 15.0, 10, 0)
    ctl.on_receive(1.0, snrs=(15.0, 14.0), bursts=(data,), health=HEALTH)
    ctl.on_receive(1.1, snrs=(13.0,), bursts=(), health=HEALTH)
    ctl.on_receive(1.2, snrs=(), bursts=(), health=HEALTH)
    assert reporter.calls == [
        ("preambles", 1.0, (15.0, 14.0), False), ("burst", data), ("health", 1.0, HEALTH),
        ("preambles", 1.1, (13.0,), True), ("health", 1.1, HEALTH),
        ("health", 1.2, HEALTH),
    ]


def test_two_controllers_exchange_feedback_through_the_real_reporter():
    codec = FakeCodec()
    clock = Clock()
    ctl_a, _, la_a, *_ = _controller(codec=codec, clock=clock)
    rep_b = DefaultReporter(ReporterContext(node_id=2, peer_node_id=1))
    ctl_b, _, la_b, *_ = _controller(node_id=2, peer_id=1, reporter=rep_b, codec=codec,
                                      clock=clock)
    ctl_b.on_receive(0.0, snrs=(16.0,), bursts=(BurstReport(0.0, 0, 12, 16.0, 40, 0),),
                     health=HEALTH)
    plan = ctl_b.control_plan(0.001, idle=True)
    assert ctl_a.on_control(plan.payloads[0], CONTEXT) is ControlVerdict.ACCEPT
    assert la_a.feedback[0].data_ok_total == 40
    assert la_a.feedback[0].snr_mean_db == 16.0
    assert ctl_b.on_control(plan.payloads[0], CONTEXT) is ControlVerdict.DROP_BURST
    assert la_b.feedback == []


def test_default_codec_round_trip_when_the_link_layer_is_present():
    pytest.importorskip("ofdm_message_link.control")
    clock = Clock()
    ctl_a, _, la_a, *_ = _controller(codec=None, clock=clock)
    rep_b = DefaultReporter(ReporterContext(node_id=2, peer_node_id=1))
    ctl_b, *_ = _controller(node_id=2, peer_id=1, reporter=rep_b, codec=None, clock=clock)
    header = ctl_a.control_plan(0.0, idle=False).payloads[0]
    assert ctl_a.on_control(header, CONTEXT) is ControlVerdict.DROP_BURST
    assert ctl_b.on_control(header, CONTEXT) is ControlVerdict.ACCEPT
    ctl_b.on_receive(0.0, snrs=(16.0,), bursts=(BurstReport(0.0, 0, 12, 16.0, 40, 1),),
                     health=HEALTH)
    feedback = ctl_b.control_plan(0.001, idle=True).payloads[0]
    assert ctl_a.on_control(feedback, CONTEXT) is ControlVerdict.ACCEPT
    received = la_a.feedback[0]
    assert (received.data_ok_total, received.data_lost_total) == (40, 1)
    assert received.snr_mean_db == pytest.approx(16.0, abs=0.01)
    assert np.isclose(received.received_t_s, 0.0)


# -- peer restart and stale agreement (review finding 1) ------------------------


def test_an_ignored_report_does_not_refresh_the_feedback_age():
    ctl, clock, _, _, codec, _, _ = _controller()
    clock.t = 1.0
    ctl.on_control(_peer_feedback(codec, 10, ok=400), CONTEXT)
    clock.t = 1.4
    ctl.on_control(_peer_feedback(codec, 9, ok=360), CONTEXT)  # a late copy
    clock.t = 1.6
    snap = ctl.snapshot()
    assert snap["feedback_ignored"] == 1
    assert snap["feedback_age_s"] == pytest.approx(0.6) and snap["stale"] is True


def test_controller_uses_the_algorithms_stale_after():
    la = OllaLinkAdaptation(context(), stale_after_s=2.0)
    ctl, clock, _, _, codec, _, _ = _controller(la=la)
    clock.t = 1.0
    ctl.on_control(_peer_feedback(codec, 1), CONTEXT)
    clock.t = 2.5
    assert ctl.snapshot()["stale"] is False
    clock.t = 3.1
    assert ctl.snapshot()["stale"] is True


def test_peer_loss_follows_a_restarted_peer():
    ctl, clock, _, _, codec, _, _ = _controller()
    clock.t = 1.0
    ctl.on_control(_peer_feedback(codec, 5000, ok=200_000, session_id=1), CONTEXT)
    for seq in range(0, 5):
        clock.t += 0.02
        ctl.on_control(
            _peer_feedback(codec, seq, ok=30 * seq, lost=10 * seq, session_id=2), CONTEXT
        )
    snap = ctl.snapshot()
    assert snap["peer_rebaselines"] == 1 and snap["feedback_ignored"] == 0
    assert snap["peer_loss_10s"] == pytest.approx(0.25)


# -- plug-in failures stay inside the controller (review finding 4) -------------


class _BrokenLa(FakeLa):
    def on_feedback(self, report):
        raise ZeroDivisionError("on_feedback bug")

    def decide(self, now_s):
        raise RuntimeError("decide bug")

    def on_sent(self, burst):
        raise RuntimeError("on_sent bug")

    def snapshot(self):
        raise RuntimeError("snapshot bug")


class _BrokenReporter(FakeReporter):
    def on_preambles(self, now_s, snr_db, *, control_only):
        raise RuntimeError("reporter bug")

    def build(self, now_s):
        raise RuntimeError("build bug")


class _BrokenLog:
    def write(self, line):
        raise OSError("disk full")

    def flush(self):
        pass


def test_algorithm_reporter_log_and_event_failures_never_escape():
    def bad_event(kind, record):
        raise RuntimeError("gui gone")

    reporter = _BrokenReporter()
    ctl, clock, _, _, codec, _, _ = _controller(
        la=_BrokenLa(), reporter=reporter, la_log=_BrokenLog(), on_event=bad_event
    )
    clock.t = 1.0
    assert ctl.on_control(_peer_feedback(codec, 1), CONTEXT) is ControlVerdict.ACCEPT
    assert ctl.entry_for_next_burst(1.0) == mcs_entry(8)  # no MCS yet: the control entry
    ctl.on_sent(_Burst(sequences=(0,), datagrams=(b"x",), sample_count=100, mcs_index=8), 1.0)
    reporter.is_due = True
    plan = ctl.control_plan(1.0, idle=False)
    assert len(plan.payloads) == 1 and not plan.standalone  # a LINK_HEADER instead
    assert ctl.control_plan(1.0, idle=True).payloads == ()
    ctl.on_receive(1.0, snrs=(15.0,), bursts=(), health=HEALTH)
    snap = ctl.snapshot()
    assert snap["la_errors"] >= 4 and snap["reporter_errors"] == 3
    assert snap["log_errors"] >= 1 and snap["event_errors"] >= 1
    assert snap["last_error"]
    assert snap["algorithm"] == {}


def test_the_controller_is_stale_when_the_algorithm_finds_the_link_dead():
    from ofdm_message_link.la.api import SentBurst

    la = OllaLinkAdaptation(context(initial=13))
    ctl, clock, _, _, codec, _, _ = _controller(la=la)
    for step in range(0, 40):
        clock.t = step * 0.02
        la.on_sent(SentBurst(clock.t, None, 8, 13, 0.002, False, None))
        ctl.on_control(_peer_feedback(codec, step + 1, preambles=0, snr=None), CONTEXT)
        ctl.entry_for_next_burst(clock.t)
    snap = ctl.snapshot()
    assert snap["feedback_age_s"] < 0.05 and snap["reason"] == "stale"
    assert snap["stale"] is True


def test_fixed_mode_freezes_the_outer_loop():
    la = OllaLinkAdaptation(context(initial=13))
    ctl, clock, _, _, codec, _, _ = _controller(la=la)
    ok = lost = 0
    for seq in range(1, 30):  # auto, 18 dB, no loss
        clock.t += 0.02
        ok += 40
        ctl.on_control(_peer_feedback(codec, seq, snr=18.0, ok=ok, lost=lost), CONTEXT)
        ctl.entry_for_next_burst(clock.t)
    settled_mcs, settled_offset = ctl.snapshot()["mcs_index"], la.offset_db
    ctl.set_fixed(mcs_entry(17))  # the operator tries MCS 17: half the subframes lost
    for seq in range(30, 130):
        clock.t += 0.02
        ok += 20
        lost += 20
        ctl.on_control(_peer_feedback(codec, seq, snr=18.0, ok=ok, lost=lost), CONTEXT)
        assert ctl.entry_for_next_burst(clock.t) == mcs_entry(17)
    assert la.offset_db == settled_offset and la.snapshot()["frozen"] is True
    ctl.set_la_mode("auto")
    clock.t += 0.02
    ok += 40
    ctl.on_control(_peer_feedback(codec, 130, snr=18.0, ok=ok, lost=lost), CONTEXT)
    assert ctl.entry_for_next_burst(clock.t).index == settled_mcs
    assert la.offset_db >= settled_offset and la.snapshot()["frozen"] is False


def test_arf_ignores_reports_in_fixed_mode():
    from ofdm_message_link.la.examples import ArfLinkAdaptation

    la = ArfLinkAdaptation(context(initial=12), down_after=2)
    ctl, clock, _, _, codec, _, _ = _controller(la=la, mode="fixed")
    for seq in range(1, 10):
        clock.t += 0.02
        ctl.on_control(_peer_feedback(codec, seq, ok=20 * seq, lost=20 * seq), CONTEXT)
    assert la.decide(clock.t).mcs_index == 12


def test_idle_wait_is_capped_at_the_reporter_period():
    # Idle, the default reporter's next report is a keepalive 200 ms away;
    # a DATA burst arriving meanwhile makes one due 20 ms after the last.
    reporter = DefaultReporter(ReporterContext(1, 2))
    ctl, clock, _, _, _, _, _ = _controller(reporter=reporter)
    reporter.build(1.0)
    assert reporter.next_due_s(1.0) == pytest.approx(1.2)
    assert ctl.idle_wait_s(1.0) == pytest.approx(reporter.period_s)
    fake = FakeReporter()
    fake.due_at = 5.0
    ctl, *_ = _controller(reporter=fake)
    assert ctl.idle_wait_s(1.0) == pytest.approx(0.02)  # IDLE_POLL_S without period_s


def test_an_lcp_of_another_version_counts_as_unsupported():
    from ofdm_message_link.control import LcpHeader, encode_lcp, link_header

    ctl, *_ = _controller(codec=None)
    future = encode_lcp(LcpHeader(pdu_type=1, src_node=2, dst_node=1, version=2))
    assert ctl.on_control(future, CONTEXT) is ControlVerdict.ACCEPT
    assert ctl.on_control(b"not an lcp at all", CONTEXT) is ControlVerdict.ACCEPT
    assert ctl.on_control(link_header(2, 1), CONTEXT) is ControlVerdict.ACCEPT
    snap = ctl.snapshot()
    assert (snap["control_unsupported"], snap["control_undecodable"]) == (1, 1)


# -- the LA log on a writer thread (la_log_background) ---------------------------------


class _SlowLog:
    """A text file whose every write takes ``delay_s`` (an SD card's journal stall)."""

    def __init__(self, delay_s):
        self.delay_s = delay_s
        self.lines = []
        self.ops = []
        self.in_write = threading.Event()

    def write(self, text):
        self.in_write.set()
        time.sleep(self.delay_s)
        self.lines.append(text)
        self.ops.append("write")

    def flush(self):
        self.ops.append("flush")

    def getvalue(self):
        return "".join(self.lines)


def _every_kind_of_line(ctl, clock, la, reporter, codec):
    """Each path that logs: RX feedback, TX la/invalid/report, operator mode/mark."""

    out = []
    clock.t = 0.5
    out.append(ctl.on_control(_peer_feedback(codec, 1, ok=10), CONTEXT))
    out.append(ctl.entry_for_next_burst(0.5))
    la.mcs = 11  # hidden entry: an "invalid" line, then the "la" line
    out.append(ctl.entry_for_next_burst(0.6))
    la.mcs, la.reason = 15, "up"
    out.append(ctl.entry_for_next_burst(0.7))
    reporter.is_due = True
    out.append(ctl.control_plan(0.7, idle=False))
    out.append(ctl.control_plan(0.75, idle=True))
    clock.t = 0.8
    ctl.set_fixed(mcs_entry(14))
    out.append(ctl.entry_for_next_burst(0.8))
    ctl.set_la_mode("auto")
    ctl.mark("gain step")
    for seq in range(2, 8):
        clock.t += 0.02
        out.append(ctl.on_control(_peer_feedback(codec, seq, ok=10 * seq, lost=seq), CONTEXT))
        out.append(ctl.entry_for_next_burst(clock.t))
    return out, ctl.snapshot()


def test_la_log_on_the_writer_thread_is_the_inline_log_and_decisions_do_not_change():
    inline = _controller()
    background = _controller(la_log_background=True)
    results = []
    for ctl, clock, la, reporter, codec, _log, _events in (inline, background):
        results.append(_every_kind_of_line(ctl, clock, la, reporter, codec))
    assert background[0].close()
    assert results[0] == results[1]  # same entries, plans, verdicts and snapshot
    assert inline[6] == background[6]  # same on_event calls
    assert background[5].getvalue() == inline[5].getvalue()  # byte for byte
    kinds = [row["event"] for row in _log_lines(background[5])]
    assert {"feedback", "la", "invalid", "report", "mode", "mark"} <= set(kinds)


def test_a_blocked_la_log_write_does_not_block_the_tx_or_rx_thread():
    log = _SlowLog(0.2)
    ctl, clock, la, reporter, codec, _, _ = _controller(la_log=log, la_log_background=True)
    clock.t = 1.0
    ctl.mark("first")  # the writer thread takes it and blocks for 200 ms
    assert log.in_write.wait(1.0)
    durations = []

    def timed(call, *args, **kwargs):
        start = time.perf_counter()
        result = call(*args, **kwargs)
        durations.append(time.perf_counter() - start)
        return result

    timed(ctl.on_control, _peer_feedback(codec, 1), CONTEXT)  # RX thread: "feedback"
    la.mcs = 15
    assert timed(ctl.entry_for_next_burst, 1.0) == mcs_entry(15)  # TX worker: "la"
    reporter.is_due = True
    timed(ctl.control_plan, 1.0, idle=False)  # TX worker: "report"
    timed(ctl.mark, "second")
    # Microseconds in fact; 50 ms still tells them from the 200 ms write (loaded Jetson).
    assert max(durations) < 0.05, durations
    assert ctl.close(5.0)
    assert [json.loads(line)["event"] for line in log.lines] == [
        "mark", "feedback", "la", "report", "mark"]


def test_la_log_lines_keep_the_global_order_of_the_emit_calls_across_threads():
    log = _SlowLog(0.0002)  # slower than the callers: the queue backs up
    ticks = itertools.count()
    ctl, *_ = _controller(la_log=log, la_log_background=True, clock=lambda: next(ticks))
    order = threading.Lock()  # fixes the order of the calls; "t" numbers them

    def run(name):
        for number in range(150):
            with order:
                ctl.mark(f"{name}:{number}")

    threads = [threading.Thread(target=run, args=(f"thread{k}",)) for k in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert ctl.close(10.0)
    assert [row["t"] for row in _log_lines(log)] == list(range(600))
    assert ctl.snapshot()["log_errors"] == 0


def test_concurrent_la_log_lines_stay_whole_and_in_each_threads_order():
    log = io.StringIO()
    ctl, *_ = _controller(la_log=log, la_log_background=True)

    def run(name):
        for number in range(300):
            ctl.mark(f"{name}:{number}")

    threads = [threading.Thread(target=run, args=(f"thread{k}",)) for k in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert ctl.close(10.0)
    rows = _log_lines(log)  # every line parses
    assert len(rows) == 1200
    for k in range(4):
        mine = [row["text"] for row in rows if row["text"].startswith(f"thread{k}:")]
        assert mine == [f"thread{k}:{number}" for number in range(300)]


def test_close_writes_every_queued_la_log_line_and_later_lines_inline():
    log = _SlowLog(0.002)
    ctl, clock, *_ = _controller(la_log=log, la_log_background=True)
    for number in range(50):
        clock.t = float(number)
        ctl.mark(str(number))
    assert ctl.close(5.0)
    assert [json.loads(line)["text"] for line in log.lines] == [str(n) for n in range(50)]
    assert log.ops[-1] == "flush" and log.ops.count("flush") < 50
    assert ctl.drain_log()
    ctl.mark("late")  # after close: written on the caller's thread
    assert json.loads(log.lines[-1])["text"] == "late" and log.ops[-1] == "flush"
    assert ctl.close()  # idempotent


def test_la_log_write_errors_on_the_writer_thread_never_reach_the_callers(capsys):
    ctl, clock, _, reporter, codec, _, _ = _controller(
        la_log=_BrokenLog(), la_log_background=True)
    clock.t = 1.0
    assert ctl.on_control(_peer_feedback(codec, 1), CONTEXT) is ControlVerdict.ACCEPT
    assert ctl.entry_for_next_burst(1.0) == mcs_entry(12)
    reporter.is_due = True
    assert len(ctl.control_plan(1.0, idle=False).payloads) == 1
    ctl.mark("x")
    assert ctl.drain_log()
    snap = ctl.snapshot()
    assert snap["log_errors"] == 4 and "disk full" in snap["last_error"]
    err = capsys.readouterr().err
    assert err.count("la-log-writer: write failed") == 1 and "disk full" in err
    assert ctl.close()


def test_a_record_changed_after_emit_does_not_change_its_la_log_line():
    def meddle(kind, record):
        record["mcs_index"] = 99  # an on_event consumer that mutates what it gets

    for background in (False, True):
        log = _SlowLog(0.05)
        ctl, *_ = _controller(la_log=log, la_log_background=background, on_event=meddle)
        assert ctl.entry_for_next_burst(0.0) == mcs_entry(12)
        assert ctl.close(5.0)
        assert [json.loads(line)["mcs_index"] for line in log.lines] == [12]


def test_an_la_log_record_that_cannot_be_formatted_is_counted_at_once():
    class Unprintable:
        def __str__(self):
            raise ValueError("no text")

    log = io.StringIO()
    ctl, *_ = _controller(la_log=log, la_log_background=True)
    ctl._emit([("mark", {"t": 1.0, "text": Unprintable()})])
    assert ctl.snapshot()["log_errors"] == 1  # counted on the caller's thread, no drain
    ctl.mark("fine")
    assert ctl.close()
    assert [row["text"] for row in _log_lines(log)] == ["fine"]


def test_without_an_la_log_there_is_no_writer_thread():
    ctl, _, _, _, _, _, events = _controller(la_log=None, la_log_background=True)
    assert ctl._log_writer is None
    assert ctl.entry_for_next_burst(0.0) == mcs_entry(12)
    assert [kind for kind, _ in events] == ["la"]
    assert ctl.drain_log() and ctl.close()
