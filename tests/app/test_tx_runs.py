"""Keyed runs (--tx-keyed-runs): bursts appended to a run, and the run's end.

``Host`` is a computer on a virtual clock: the real :class:`HandoffQueue` and
:class:`TxTiming`, whose waits only move the clock, so a stall can be put at any
point exactly.  ``radio`` is what a B210 makes of the pieces handed over: the rules
of gr-uhd's usrp_sink without a length tag, UHD's packets, and the FPGA's transmit
control (``new_tx_control.v``; measured by ``experiments/keyed_probe``).
"""

from __future__ import annotations

import heapq
import threading
import time
from dataclasses import dataclass
from itertools import count

import numpy as np
import pytest
import tx_stand_in

from ofdm_message_link import transport
from ofdm_message_link.transport import UhdSinkLimits, usb_tail_pad
from ofdm_message_link.tx_timing import AutoLead, ClockRead, HandoffQueue, TxTiming

RATE = 10_000_000
LEAD = 0.005
AHEAD = 0.010  # MAX_AHEAD_S
GUARD = 2500  # 250 us
GAP = 200  # 20 us
SPP = 2040
MS = RATE // 1000
CALL = 50e-6  # what one work() call takes


@dataclass
class Piece:
    at: int  # device sample at which it reached the radio
    samples: np.ndarray
    start: float | None
    sob: bool
    eob: bool
    late: bool = False  # a closing sample after the run's end


class _Ready:
    """The queue's Condition on the virtual clock: a wait runs what happens meanwhile."""

    def __init__(self, host):
        self.host = host

    def wait(self, seconds):
        self.host.queue._lock.release()
        try:
            self.host.pass_time(max(seconds, 1e-9), wake=True)  # time always goes on
        finally:
            self.host.queue._lock.acquire()

    def notify(self):
        pass

    notify_all = notify


class _Output(np.ndarray):
    """GNU Radio's output buffer; the first write of a copy can take long."""

    host = None

    def __setitem__(self, key, value):
        if isinstance(key, slice) and self.host is not None and self.host.copy_stall_s:
            stall, self.host.copy_stall_s = self.host.copy_stall_s, 0.0
            self.host.pass_time(stall)
        super().__setitem__(key, value)


class Host:
    def __init__(self, *, keyed=True, lead=LEAD, guard=GUARD):
        self.now = 0.0
        self.events = []
        self._order = count()
        self.timing = TxTiming(RATE, AutoLead(lead), gap_s=GAP / RATE, keyed_runs=keyed)
        self.timing.observe_read(ClockRead(0.0, 0.0, 0.0))
        self.queue = HandoffQueue(64, self.timing, clock=lambda: self.now, guard=guard,
                                  tail_pad=lambda n: usb_tail_pad(n, SPP), first_samples=SPP + 1)
        self.queue._ready = _Ready(self)
        self.stalled = 0.0  # no work() call before this time
        self.copy_stall_s = 0.0
        self.usb_blocked_until = 0.0  # what is handed over reaches the radio only then
        self.pieces: list[Piece] = []
        self.handed_at: list[float] = []
        self.sizes: dict[int, int] = {}

    def pass_time(self, seconds, wake=False):
        until = self.now + seconds
        while self.events and self.events[0][0] <= until:
            at, _, action = heapq.heappop(self.events)
            self.now = max(self.now, at)
            action()
            if wake:
                return
        self.now = until

    def at(self, seconds, action):
        heapq.heappush(self.events, (seconds, next(self._order), action))

    def burst(self, seconds, samples):
        """A burst sent at this time; its samples all carry its number, 1, 2, ..."""

        ticket = len(self.sizes) + 1
        self.sizes[ticket] = samples
        data = np.full(samples, ticket, dtype=np.complex64)
        self.at(seconds, lambda: self.queue.enqueue(data, ticket))

    def stall(self, seconds, duration):
        """The GNU Radio thread does not run for a while from here on (sends go on)."""

        self.at(seconds, lambda: setattr(self, "stalled", (seconds + duration)))

    def run(self, until):
        output = np.zeros(1 << 17, dtype=np.complex64).view(_Output)
        output.host = self
        self.at(until, lambda: setattr(self, "done", True))
        self.done = False
        while not self.done and not self.queue.stopping:
            if self.stalled > self.now:
                self.pass_time(self.stalled - self.now)
            # An idle fill() never returns; end it when the test is over.
            self.at(until, self.queue.shutdown)
            cut = self.timing.runs_cut
            n, start, sob, eob = self.queue.fill(output)
            if n:
                self.handed_at.append(self.now)
                arrival = round(max(self.now, self.usb_blocked_until) * RATE)
                self.pieces.append(Piece(arrival, np.array(output[:n]), start, sob, eob,
                                         self.timing.runs_cut > cut))
            self.pass_time(CALL)
        return self

    def on_air(self):
        return {ticket: at for ticket, at, *_ in self.queue.take_stamped()}


class Air:
    """A B210's transmitter: what it makes of the pieces, and what UHD reports."""

    def __init__(self, length=RATE):
        self.samples = np.zeros(length, dtype=np.complex64)
        self.keyed: list[tuple[int, int]] = []
        self.underflows: list[float] = []
        self.late = self.acks = self._sends = 0
        self._state, self._cursor, self._opened, self._clock = "idle", 0, 0, None

    def feed(self, piece, untimed=False):
        if piece.sob or untimed:
            self._clock = None
        if piece.start is not None:
            self._clock = round(piece.start * RATE)
        n = len(piece.samples)
        # UHD applies the empty start of burst cached at start() to the first send;
        # a send of one packet loses its EOB to it.
        ends = piece.eob and not (self._sends == 0 and n <= SPP)
        self._sends += 1
        for i in range(0, n, SPP):
            packet = piece.samples[i : i + SPP]
            when = self._clock
            self._clock = None if when is None else when + len(packet)
            if self._state == "run" and piece.at > self._cursor:
                self.run_dry()
                self._state = "error"
            if self._state == "error":  # policy next_packet: this one is thrown away
                self._state = "idle"
                continue
            if self._state == "idle":
                if when is not None and piece.at > when:
                    self.late += 1
                    continue
                start = max(piece.at, self._cursor) if when is None else when
                self._cursor = self._opened = start
                self._state = "run"
            self.samples[self._cursor : self._cursor + len(packet)] = packet
            self._cursor += len(packet)
            if ends and i + SPP >= n:
                self.keyed.append((self._opened, self._cursor))
                self.acks += 1
                self._state = "idle"

    def run_dry(self):
        """Out of samples, if in a run: an underflow, and the transmitter is off."""

        if self._state == "run":
            self.underflows.append((self._cursor + 2.5) / RATE)
            self.keyed.append((self._opened, self._cursor))
            self._state = "error"

    def reports(self, before):
        """The times of the underflows UHD knows of at this device time."""

        now = (self._cursor + 2.5) / RATE
        ahead = [now] if self._state == "run" else []
        return [at for at in self.underflows + ahead if at <= before]


def radio(pieces, *, stop_at=None):
    """All the pieces, then nothing.  ``stop_at``: gr-uhd's stop() sends one zero
    with an EOB and no time there."""

    air = Air()
    for piece in pieces:
        air.feed(piece)
    if stop_at is not None:
        air.feed(Piece(stop_at, np.zeros(1), None, False, True), untimed=True)
    air.run_dry()
    return air


def broken(host, air, on_air):
    """The bursts not whole on the air at exactly the time reported for them."""

    bad = []
    for ticket, at in on_air.items():
        k = round(at * RATE)
        assert at * RATE == pytest.approx(k, abs=0.51)
        if not np.all(air.samples[k : k + host.sizes[ticket]] == ticket):
            bad.append(ticket)
    return bad


def shape(host):
    """The pieces as letters: O opens a run, A is appended, c closes, C closes late."""

    return "".join("O" if p.start is not None else "A" if not p.eob else
                   "C" if p.late else "c" for p in host.pieces)


# -- open, append, close ---------------------------------------------------------------


def test_a_burst_is_appended_while_it_can_follow_directly_and_else_opens_a_run():
    host = Host()
    host.burst(0.001, 4 * MS)
    host.burst(0.002, 2 * MS)  # the run lasts to about 12 ms: appended
    host.burst(0.030, 2 * MS)  # long after its end
    host.run(0.1)
    on_air, air = host.on_air(), radio(host.pieces)
    assert shape(host) == "OAcOc"
    assert broken(host, air, on_air) == []
    assert (air.underflows, air.late, air.acks) == ([], 0, 2)
    # The first run: its time is the lead from the hand-over, its guard once.
    start = round(host.pieces[0].start * RATE)
    assert start == pytest.approx((0.001 + LEAD) * RATE, abs=2)
    assert [round(on_air[k] * RATE) - start for k in (1, 2)] == [GUARD, GUARD + 4 * MS]
    # Keyed from the first zero to the closing sample, off in between.
    assert air.keyed[0] == (start, start + GUARD + 6 * MS + 1)
    assert air.keyed[1][0] > air.keyed[0][1] + GAP
    assert host.timing.runs_snapshot() == {"keyed_runs": True, "runs": 2, "bursts_appended": 1,
                                           "runs_cut": 0, "runs_broken": 0,
                                           "underflows_at_run_end": 0}


def test_a_run_is_closed_exactly_when_nothing_can_be_appended_any_more():
    """One burst just before that moment is appended, one just after it is not."""

    def close_time():
        host = Host()
        host.burst(0.001, 4 * MS)
        host.run(0.05)
        assert shape(host) == "Oc"
        end = host.pieces[0].start + (GUARD + 4 * MS) / RATE
        assert host.handed_at[1] == pytest.approx(end - LEAD, abs=2e-6)
        return host.handed_at[1]

    closed = close_time()
    for offset, expected in ((-20e-6, "OAc"), (20e-6, "OcOc")):
        host = Host()
        host.burst(0.001, 4 * MS)
        host.burst(closed + offset, MS)
        host.run(0.05)
        air = radio(host.pieces)
        assert shape(host) == expected
        assert broken(host, air, host.on_air()) == [] and not air.underflows and not air.late


def test_a_backlog_is_one_run_exact_to_the_sample_and_never_handed_over_too_early():
    host = Host()
    rng = np.random.default_rng(1)
    sizes = [int(n) for n in rng.integers(3000, 25_000, 60)]
    sizes[7] = 2040 + 1020  # alone it would end on a USB packet boundary
    for size in sizes:
        host.burst(0.001, size)
    host.run(0.2)
    on_air, air = host.on_air(), radio(host.pieces)
    assert shape(host) == "O" + "A" * 59 + "c"
    assert broken(host, air, on_air) == []
    assert (air.underflows, air.late, len(air.keyed)) == ([], 0, 1)
    pads = host.queue.bursts_tail_padded
    assert pads >= 1 and air.keyed[0][1] - air.keyed[0][0] == GUARD + sum(sizes) + pads + 1
    for ticket, handed in enumerate(host.handed_at[:-1], start=1):
        assert LEAD - CALL <= on_air[ticket] - handed <= LEAD + AHEAD + 260e-6  # the guard, once


def test_without_keyed_runs_every_burst_is_a_run_with_its_own_end():
    host = Host(keyed=False)
    for size in (4 * MS, 2 * MS, 2 * MS):
        host.burst(0.001, size)
    host.run(0.05)
    on_air, air = host.on_air(), radio(host.pieces)
    assert shape(host) == "OOO" and all(p.eob for p in host.pieces)
    assert broken(host, air, on_air) == [] and air.acks == 3
    assert [b[0] - a[1] for a, b in zip(air.keyed, air.keyed[1:], strict=False)] == [GAP, GAP]


@pytest.mark.parametrize("keyed", [False, True])
def test_the_first_burst_after_the_start_is_never_one_packet(keyed):
    """UHD would lose its EOB and leave the transmitter on until it runs dry."""

    host = Host(keyed=keyed, guard=0)
    host.burst(0.001, 500)
    host.burst(0.020, 500)
    host.run(0.05)
    air = radio(host.pieces)
    assert [len(p.samples) for p in host.pieces if p.start is not None] == [SPP + 1, 500]
    assert (air.acks, air.underflows) == (2, [])


# -- the host held up ------------------------------------------------------------------


def _steady(host, until, every=0.002, size=2 * MS):
    """Saturated: a 2 ms burst every 2 ms, five at the start."""

    for _ in range(5):
        host.burst(0.001, size)
    at = 0.001 + every
    while at < until:
        host.burst(at, size)
        at += every


@pytest.mark.parametrize("stall_ms", [4, 20, 45])
def test_a_stall_before_the_hand_over_delays_bursts_and_loses_none(stall_ms):
    host = Host()
    _steady(host, 0.15)
    host.stall(0.050, stall_ms / 1e3)
    host.run(0.3)
    on_air, air = host.on_air(), radio(host.pieces)
    assert len(on_air) == len(host.sizes) and broken(host, air, on_air) == []
    assert air.late == 0
    if stall_ms < 10:  # the air handed over ahead covers it
        assert shape(host).startswith("OAAAA") and shape(host).count("O") == 1
        assert air.underflows == []
        return
    # The run ran dry once, after its last sample; the late closing sample is what
    # the radio throws away, and the next run goes on at once and stays up.
    assert "ACOA" in shape(host) and shape(host).count("O") == 2
    assert len(air.underflows) == 1 and air.underflows[0] < 0.050 + stall_ms / 1e3
    assert host.timing.runs_cut == 1
    assert host.queue.underflow(air.underflows[0])


@pytest.mark.parametrize("stall_at", np.arange(-1.0, 8.0, 0.5))
def test_a_stall_around_the_close_never_spoils_a_burst(stall_at):
    """The run would be closed at about 5.3 ms and ends at 10.3 ms."""

    host = Host()
    host.burst(0.001, 4 * MS)
    host.stall(0.005 + stall_at / 1e3, 0.045)
    host.burst(0.030, 2 * MS)  # waits for the stall's end
    host.burst(0.080, 2 * MS)
    host.run(0.15)
    on_air, air = host.on_air(), radio(host.pieces)
    assert len(on_air) == 3 and broken(host, air, on_air) == [] and air.late == 0
    assert all(host.queue.underflow(t) for t in air.underflows)
    assert len(air.underflows) == host.timing.runs_cut == shape(host).count("C") <= 1


def test_a_stall_in_the_copy_of_an_appended_burst_opens_a_new_run_instead():
    host = Host()
    host.burst(0.001, 4 * MS)
    host.at(0.0029, lambda: setattr(host, "copy_stall_s", 0.030))
    host.burst(0.003, 2 * MS)
    host.run(0.1)
    on_air, air = host.on_air(), radio(host.pieces)
    assert shape(host) == "OCOc"
    assert broken(host, air, on_air) == [] and air.late == 0
    assert round(on_air[2] * RATE) == round(host.pieces[2].start * RATE) + GUARD


def _blocked(block_ms, *, size, begins=0.0500, report_s=0.2, keyed=True):
    """Saturated, and nothing gets from GNU Radio to the radio for a while; UHD's
    reports come ``report_s`` after the event (gr-uhd takes them at most 0.2 s late)."""

    host = Host(keyed=keyed)
    _steady(host, 0.35, every=size / RATE, size=size)
    host.at(begins, lambda: setattr(host, "usb_blocked_until", begins + block_ms / 1e3))
    air, fed, reported = Air(), 0, set()

    def report():
        nonlocal fed
        for piece in host.pieces[fed:]:
            air.feed(piece)
        fed = len(host.pieces)
        for at in air.reports(host.now - report_s):
            if at not in reported:
                reported.add(at)
                host.queue.underflow(at)
        host.at(host.now + 0.001, report)

    host.at(0.0005, report)
    return host.run(0.45)


def _harm(host):
    """(bursts with samples missing, whole ones that began at a switch-on without
    the guard, so at less than full power)"""

    on_air, air = host.on_air(), radio(host.pieces)
    assert len(on_air) == len(host.sizes)  # nothing is stuck
    bad = broken(host, air, on_air)
    weak = [t for t, at in on_air.items() if t not in bad
            and any(0 <= round(at * RATE) - on < GUARD for on, _ in air.keyed)]
    return air, on_air, bad, weak


@pytest.mark.parametrize("report_s", [0.001, 0.2])
@pytest.mark.parametrize("block_ms", [8, 20, 45])
def test_a_run_that_ran_dry_inside_is_closed_when_uhd_says_so(block_ms, report_s):
    host = _blocked(block_ms, size=2 * MS, report_s=report_s)
    air, on_air, bad, weak = _harm(host)
    runs = host.timing.runs_snapshot()
    if block_ms == 8:  # within the 10 ms handed over ahead
        assert (bad, weak, air.underflows, runs["runs"]) == ([], [], [], 1)
        return
    # One underflow, where the radio ran dry; it counts as one and ends the run.
    assert len(air.underflows) == 1 and runs["underflows_at_run_end"] == 0
    assert (runs["runs_broken"], runs["runs"]) == (1, 2)
    k = [p.start is not None for p in host.pieces].index(True, 1)  # the new run
    closing, opening = host.pieces[k - 1], host.pieces[k]
    assert closing.eob and len(closing.samples) == 1
    told = air.underflows[0] + report_s
    assert host.handed_at[k] == pytest.approx(told, abs=0.0025)
    assert not opening.samples[:GUARD].any() and opening.samples[GUARD] != 0
    # Lost: what was due while nothing came, and the burst the radio comes back in.
    dry, back = air.underflows[0], 0.050 + block_ms / 1e3
    assert all(dry - 0.0021 <= on_air[t] <= back + (SPP + GUARD) / RATE for t in bad + weak)
    assert len(bad) + len(weak) <= (back - dry) / 0.002 + 2


@pytest.mark.parametrize("size", [MS // 2, 2 * MS, 8 * MS])
def test_a_break_in_a_run_costs_at_most_two_bursts_more_than_fell_due_in_it(size):
    """Whatever the block's length and phase, and with UHD's report at its latest."""

    worst = 0
    for block_ms in (16, 18.3, 20, 25, 33.7, 45):
        for phase in np.linspace(0.0, size / RATE, 5, endpoint=False):
            host = _blocked(block_ms, size=size, begins=0.050 + phase)
            air, on_air, bad, weak = _harm(host)
            if not air.underflows:
                assert not bad and not weak
                continue
            dry, back = air.underflows[0], 0.050 + phase + block_ms / 1e3
            worst = max(worst, len(bad) + len(weak) - int((back - dry) * RATE / size))
            assert max(on_air[t] for t in bad + weak) <= back + size / RATE
    assert 1 <= worst <= 2


# -- a hold, a new lead, a new clock ----------------------------------------------------


def test_a_receiver_starting_closes_the_open_run_and_the_next_burst_opens_one():
    host = Host()
    host.burst(0.001, 10 * MS)
    host.at(0.0020, host.timing.hold)
    host.burst(0.0025, 2 * MS)
    host.at(0.030, lambda: (host.timing.release_after(host.now),
                            host.timing.observe_read(ClockRead(host.now, host.now, host.now))))
    host.run(0.1)
    on_air, air = host.on_air(), radio(host.pieces)
    assert shape(host) == "OcOc"
    assert host.handed_at[1] == pytest.approx(0.002, abs=1e-4)  # at once, not at the end - lead
    assert host.handed_at[2] >= 0.030
    assert broken(host, air, on_air) == [] and not air.underflows and not air.late


@pytest.mark.parametrize(("lead", "expected"), [(0.020, "OAcOAc"), (0.002, "OAAAc")])
def test_a_lead_changed_in_a_run_decides_what_is_handed_over_next(lead, expected):
    host = Host()
    for at in (0.001, 0.002, 0.004, 0.0045):
        host.burst(at, 3 * MS)
    host.at(0.003, lambda: host.timing.auto.set_setting(lead))
    host.run(0.1)
    on_air, air = host.on_air(), radio(host.pieces)
    assert shape(host) == expected
    assert broken(host, air, on_air) == [] and not air.underflows and not air.late
    assert host.handed_at[-1] == pytest.approx(host.timing.run_end - lead, abs=1e-5)
    if lead > LEAD:  # the new run has the new lead in full
        opened = expected.rindex("O")
        assert host.pieces[opened].start >= 0.004 + lead


@pytest.mark.parametrize("new", [700.0, -0.5])
def test_a_device_time_set_again_ends_the_run_and_starts_over_on_the_new_clock(new):
    host = Host()
    host.burst(0.001, 10 * MS)
    host.at(0.002, lambda: host.timing.observe_read(ClockRead(host.now, new, host.now)))
    host.burst(0.003, 2 * MS)
    host.run(0.05)
    assert shape(host) == "OCOc"  # closed without a time: the old one means nothing now
    assert host.pieces[2].start == pytest.approx(new + (0.003 - 0.002) + LEAD, abs=1e-3)


# -- stop: how long the transmitter can stay on ------------------------------------------


@pytest.mark.parametrize("stopped", [True, False])
@pytest.mark.parametrize("at_ms", np.arange(20.0, 30.0, 1.3))
def test_after_a_stop_or_a_kill_the_air_ends_within_the_lead_10_ms_and_one_burst(stopped, at_ms):
    """``stopped``: gr-uhd's stop() sends an EOB behind what UHD took.  Else SIGKILL:
    nothing more comes and the run ends by running dry."""

    size = 8 * MS  # the longest burst in use
    host = Host()
    for _ in range(40):
        host.burst(0.001, size)
    host.run(at_ms / 1e3)  # ends with queue.shutdown()
    assert host.timing.run_open
    air = radio(host.pieces, stop_at=round(host.now * RATE) if stopped else None)
    after = air.keyed[-1][1] / RATE - at_ms / 1e3
    assert len(air.keyed) == 1 and 0.0 < after <= LEAD + AHEAD + size / RATE + 1e-6
    assert (air.acks, len(air.underflows)) == ((1, 0) if stopped else (0, 1))
    # The same load without keyed runs: not one microsecond less.
    off = Host(keyed=False)
    for _ in range(40):
        off.burst(0.001, size)
    off.run(at_ms / 1e3)
    bound = radio(off.pieces).keyed[-1][1] / RATE - at_ms / 1e3
    assert bound <= LEAD + AHEAD + (size + GUARD) / RATE + 1e-6


def test_a_stop_wakes_a_work_waiting_to_close_and_hands_nothing_more():
    timing = TxTiming(RATE, AutoLead(LEAD), gap_s=GAP / RATE, keyed_runs=True)
    now = time.monotonic()
    timing.observe_read(ClockRead(now, 10.0, now))
    queue = HandoffQueue(16, timing)
    output = np.zeros(1 << 20, dtype=np.complex64)
    assert queue.enqueue(np.ones(500_000, dtype=np.complex64))  # 50 ms
    assert queue.fill(output)[2:] == (True, False) and timing.run_open
    results = []
    worker = threading.Thread(target=lambda: results.append(queue.fill(output)))
    worker.start()
    time.sleep(0.01)
    assert not results  # it would close the run in 40 ms
    started = time.monotonic()
    queue.shutdown()
    worker.join(1.0)
    assert results == [(0, None, False, False)] and time.monotonic() - started < 0.02


@pytest.mark.parametrize("why", ["hold", "underflow"])
def test_an_open_run_is_closed_at_once_when_it_may_not_go_on(why):
    """A work() waiting to close in 40 ms wakes: a receiver starts, or UHD says it broke."""

    sink = tx_stand_in.sink(RATE, tx_lead_seconds=LEAD, keyed_runs=True)
    device = tx_stand_in.start(sink)
    thread = tx_stand_in.Radio(sink._queue, device, space=1 << 20)
    thread.start()
    try:
        assert sink.send(np.ones(50 * MS, dtype=np.complex64))
        assert tx_stand_in.wait_for(lambda: thread.handed)
        start = thread.handed[0].start
        time.sleep(0.005)
        assert len(thread.handed) == 1
        if why == "hold":
            sink._clock_hold()
        else:
            assert sink._queue.underflow(start + 0.001) is False
        assert tx_stand_in.wait_for(lambda: len(thread.handed) == 2)
        closing = thread.handed[1]
        assert (closing.count, closing.sob, closing.eob) == (1, True, True)
        assert closing.device_at < start + 0.025  # else at start + 45 ms
    finally:
        sink.stop()
        thread.stop()


# -- the sink: what the counters say -----------------------------------------------------


def test_only_an_underflow_inside_a_run_counts_as_one():
    sink = tx_stand_in.sink(RATE, tx_lead_seconds=LEAD, keyed_runs=True, tx_auto_lead=True)
    device = tx_stand_in.start(sink)
    thread = tx_stand_in.Radio(sink._queue, device)
    thread.start()
    faults = transport._TxFaults(sink._fault_collector, sink._queue)

    def underflow(at):
        faults.record("underflow", channel=0, time_spec=(int(at // 1), at % 1))
        sink._faults_checked_at = -1.0
        sink.take_on_air()
        snapshot = sink.snapshot()
        return (snapshot["tx_runs"]["underflows_at_run_end"],
                snapshot["uhd_faults"]["tx_underflow"], snapshot["tx_auto_lead"]["raises"])

    try:
        sink.take_on_air()  # the auto lead's first look
        for _ in range(3):
            assert sink.send(np.ones(4 * MS, dtype=np.complex64))
        assert tx_stand_in.wait_for(lambda: thread.handed and thread.handed[-1].eob)
        assert [h.start is not None for h in thread.handed] == [True, False, False, False]
        start = thread.handed[0].start
        end = start + sum(h.count for h in thread.handed[:-1]) / RATE
        assert underflow(end + 0.25e-6) == (1, 0, 0)
        assert underflow(end - 2 * MS / RATE) == (1, 1, 1)
        assert underflow(start - 1.0) == (1, 2, 2)  # no run it belongs to
        faults.record("time_error", channel=0, time_spec=(0, end))
        assert sink.snapshot()["uhd_faults"]["tx_time_error"] == 1
        runs = sink.snapshot()["tx_runs"]
        assert (runs["runs"], runs["bursts_appended"]) == (1, 2)
    finally:
        sink.stop()
        thread.stop()


@pytest.mark.gnuradio
def test_a_closing_sample_is_tagged_as_a_start_without_a_time_and_an_end():
    """The start makes gr-uhd send it by itself, and without the run's time."""

    gr = pytest.importorskip("gnuradio.gr")
    blocks = pytest.importorskip("gnuradio.blocks")
    pmt = pytest.importorskip("pmt")

    class Queue:
        steps = [(5, 1.25, True, False), (7, None, False, False), (1, None, True, True)]

        def fill(self, output):
            if not self.steps:
                return 0, None, False, False
            step, self.steps = self.steps[0], self.steps[1:]
            output[: step[0]] = 0
            return step

    source, collected = transport._build_tx_source_block(Queue())(), blocks.vector_sink_c()
    top = gr.top_block("close_test")
    top.connect(source, collected)
    top.start()
    tx_stand_in.wait_for(lambda: len(collected.data()) == 13)
    top.stop()
    top.wait()
    assert sorted((int(tag.offset), pmt.symbol_to_string(tag.key)) for tag in collected.tags()) == [
        (0, "tx_sob"), (0, "tx_time"), (12, "tx_eob"), (12, "tx_sob")]


@pytest.mark.gnuradio
def test_the_started_sink_stops_at_once_in_an_open_run_and_sorts_uhds_reports(monkeypatch):
    """``start()`` and ``stop()`` as they are, in GNU Radio, on a block in usrp_sink's place."""

    gr = pytest.importorskip("gnuradio.gr")
    pmt = pytest.importorskip("pmt")
    import ofdm_link.radio.uhd as uhd

    class Usrp(gr.sync_block):
        def __init__(self):
            super().__init__(name="usrp", in_sig=[np.complex64], out_sig=None)
            self.message_port_register_out(pmt.intern("async_msgs"))
            self.taken, self.tags, self.stopped = 0, [], 0

        def get_time_now(self):
            return time.monotonic()

        def get_center_freq(self, chan=0):
            return 2.42e9

        def work(self, inputs, _outputs):
            self.tags += [(tag.offset, pmt.symbol_to_string(tag.key), tag.value)
                          for tag in self.get_tags_in_window(0, 0, len(inputs[0]))]
            self.taken += len(inputs[0])
            return len(inputs[0])

        def stop(self):  # gr-uhd's sends the EOB here
            self.stopped += 1
            return True

        def report(self, code, at):
            fields = pmt.dict_add(pmt.make_dict(), pmt.intern("event_code"),
                                  pmt.list1(pmt.intern(code)))
            fields = pmt.dict_add(fields, pmt.intern("time_spec"), pmt.cons(
                pmt.from_long(int(at // 1)), pmt.from_double(at % 1)))
            self.message_port_pub(pmt.intern("async_msgs"),
                                  pmt.cons(pmt.intern("uhd_async_msg"), fields))

    usrp = Usrp()
    monkeypatch.setattr(uhd, "create_b210_sink", lambda settings, token: usrp)
    sink = tx_stand_in.sink(RATE, tx_lead_seconds=LEAD, keyed_runs=True,
                            tx_settle_guard_seconds=0.0)
    sink.start()
    try:
        # Shorter than a packet: padded past one, or UHD would lose the first EOB.
        assert sink.send(np.ones(100, dtype=np.complex64))
        assert tx_stand_in.wait_for(lambda: len(usrp.tags) == 4)
        assert [(int(at), key) for at, key, _ in usrp.tags] == [
            (0, "tx_sob"), (0, "tx_time"), (SPP + 1, "tx_sob"), (SPP + 1, "tx_eob")]
        start = pmt.to_python(usrp.tags[1][2])
        usrp.report("underflow", sum(start) + (SPP + 1 + 2.5) / RATE)
        usrp.report("underflow", sum(start) + 100 / RATE)

        def counted():
            snapshot = sink.snapshot()
            return (snapshot["tx_runs"]["underflows_at_run_end"],
                    snapshot["uhd_faults"]["tx_underflow"])

        assert tx_stand_in.wait_for(lambda: counted() == (1, 1))
        assert sink.wait_until_drained(1.0)
        # The run closes itself, with one sample more, just before its air ends: long enough
        # that a slow look at the counter still finds it open.
        assert sink.send(np.ones(500 * MS, dtype=np.complex64))
        assert tx_stand_in.wait_for(lambda: usrp.taken >= SPP + 2 + 500 * MS)
    finally:
        started = time.monotonic()
        sink.stop()
    # The run had 500 ms to go; nothing more came and the block was stopped at once.
    assert time.monotonic() - started < 0.2 and usrp.stopped == 1
    assert usrp.taken == SPP + 2 + 500 * MS


@pytest.mark.gnuradio
def test_a_saturated_run_stays_open_at_a_lead_of_20_ms(monkeypatch):
    """usrp_sink frees its input only when UHD has taken all of a call: taking the whole
    buffer in one, it left the source no room until it was too late to append."""

    gr = pytest.importorskip("gnuradio.gr")
    pmt = pytest.importorskip("pmt")
    import ofdm_link.radio.uhd as uhd

    held = 18 * SPP  # what the USB frames and the FPGA take ahead of the air

    class Usrp(gr.sync_block):
        def __init__(self):
            super().__init__(name="usrp", in_sig=[np.complex64], out_sig=None)
            self.message_port_register_out(pmt.intern("async_msgs"))
            self.end, self.most = 0.0, 0

        def get_time_now(self):
            return time.monotonic()

        def get_center_freq(self, chan=0):
            return 2.42e9

        def work(self, inputs, _outputs):
            count, at = len(inputs[0]), self.nitems_read(0)
            for tag in self.get_tags_in_window(0, 0, count):  # a call ends with a run
                key = pmt.symbol_to_string(tag.key)
                if key == "tx_eob":
                    count = min(count, tag.offset - at + 1)
                elif key == "tx_time" and tag.offset == at:
                    self.end = sum(pmt.to_python(tag.value))
                elif tag.offset > at:
                    count = min(count, tag.offset - at)
            self.end += count / RATE
            self.most = max(self.most, count)
            time.sleep(max(0.0, self.end - held / RATE - time.monotonic()))
            return count

    def saturated():
        usrp = Usrp()
        monkeypatch.setattr(uhd, "create_b210_sink", lambda settings, token: usrp)
        sink = tx_stand_in.sink(RATE, tx_lead_seconds=0.02, keyed_runs=True)
        sink.start()
        burst, until = np.ones(2 * MS, dtype=np.complex64), time.monotonic() + 0.6
        try:
            while time.monotonic() < until:
                if not sink.send(burst):
                    time.sleep(0.0005)
            return sink.snapshot()["tx_runs"], usrp.most
        finally:
            sink.stop()

    for _ in range(3):  # a busy host may cut a run by itself
        runs, most = saturated()
        assert most <= 8 * SPP
        if runs["runs"] <= 2:
            break
    assert runs["runs"] <= 2 and runs["bursts_appended"] > 250  # 0.6 s are 300 bursts


def test_keyed_runs_are_on_unless_switched_off():
    assert UhdSinkLimits().keyed_runs is True
    assert tx_stand_in.sink(RATE).snapshot()["tx_runs"]["keyed_runs"] is True
    off = tx_stand_in.sink(RATE, keyed_runs=False)
    assert off.snapshot()["tx_runs"]["keyed_runs"] is False
