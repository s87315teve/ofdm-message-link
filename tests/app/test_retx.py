"""Retransmission of blocks: each end by itself, then both over a lossy link in virtual time.

Nothing here reads a clock or sleeps: time is a number the tests count up.
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass, field

import numpy as np
import pytest

from ofdm_link.phy.header_v6 import BURST_ID_MODULUS
from ofdm_link.phy.mcs_table import mcs_entry, v6_entries
from ofdm_message_link.control import decode_lcp, decode_status_lcp, status_lcp
from ofdm_message_link.retx import (
    AIRTIME_WINDOW_S,
    MAX_BUFFERED_BURSTS,
    MAX_HELD_PACKETS,
    MAX_STATUS_ENTRIES,
    WINDOW_IDS,
    BlockOutcome,
    BurstState,
    FirstTransmission,
    GivenUp,
    Packet,
    ReceivedBurst,
    RetxReceiver,
    RetxSender,
    RetxSettings,
    Status,
    StatusEntry,
    retransmission_entry,
)

SLOW, FAST = mcs_entry(24), mcs_entry(33)
LEAD_S = 0.020
BLOCK_BYTES = 900
LOST = BlockOutcome(decoded=False)
PLAIN = BlockOutcome(decoded=True, packets_ok=True)  # received, nothing reliable in it


def _airtime(entry, block_bytes, count, base_graph=1) -> float:
    # Stand-in for the burst plan: an opening and about 6.67 M data symbols a second.
    return 60e-6 + count * block_bytes * 8 / (entry.spectral_efficiency * 6.67e6)


def _sender(**settings) -> RetxSender:
    return RetxSender(RetxSettings(**settings), _airtime, v6_entries(), tx_lead_s=LEAD_S)


def _first(*numbers, entry=FAST) -> FirstTransmission:
    return FirstTransmission(entry, 1, BLOCK_BYTES, {n: f"block {n}" for n in numbers})


def _missing(burst_id, *received, state=BurstState.BLOCKS_FAILED) -> StatusEntry:
    return StatusEntry(burst_id, state, frozenset(received))


def _good(*sequences) -> BlockOutcome:
    return BlockOutcome(True, True, tuple(Packet(s, s) for s in sequences))


def _take(receiver, now, burst_id, *blocks, **fields) -> tuple[int, ...]:
    """The sequences handed up when this burst arrives."""

    burst = ReceivedBurst(burst_id, tuple(blocks), **fields)
    return tuple(packet.sequence for packet in receiver.on_burst(burst, now))


def _again(receiver, now, burst_id, original, numbers, *blocks) -> tuple[int, ...]:
    return _take(
        receiver, now, burst_id, *blocks, original_burst_id=original, block_numbers=numbers
    )


# -- the transmit side -----------------------------------------------------------


def test_a_reported_block_goes_out_again_unchanged_and_only_max_retx_times() -> None:
    sender = _sender()
    sender.on_sent(5, 0.0, _first(0, 1, 2))
    sender.on_status(Status(5, (_missing(5, 0, 2),)), 0.045)
    again = sender.next_retransmission(0.05, FAST)
    assert (again.original_burst_id, again.attempt, dict(again.blocks)) == (5, 1, {1: "block 1"})
    assert (again.base_graph, again.block_bytes, again.entry) == (1, BLOCK_BYTES, FAST)
    assert sender.next_retransmission(0.05, FAST) == again  # nothing changes until it is sent

    sender.on_sent(6, 0.05, again)
    assert sender.next_retransmission(0.051, FAST) is None
    # The peer had not seen burst 6 yet: this is the old news once more.
    sender.on_status(Status(5, (_missing(5, 0, 2),)), 0.055)
    assert sender.next_retransmission(0.06, FAST) is None
    # Now it has.
    sender.on_status(Status(6, (_missing(5, 0, 2),)), 0.09)
    again = sender.next_retransmission(0.10, FAST)
    assert again.attempt == 2
    sender.on_sent(7, 0.10, again)
    sender.on_status(Status(7, (_missing(5, 0, 2),)), 0.14)
    assert sender.next_retransmission(0.15, FAST) is None
    assert sender.drain_given_up() == (GivenUp(5, (1,), "max_retx"),)
    assert sender.drain_given_up() == ()
    assert sender.snapshot()["buffered_bursts"] == 0


def test_good_news_counts_whatever_was_sent_since() -> None:
    sender = _sender()
    sender.on_sent(5, 0.0, _first(0, 1))
    sender.on_status(Status(5, (_missing(5),)), 0.025)
    again = sender.next_retransmission(0.03, FAST)
    # An older copy did arrive: the queued one is dropped, also between asking and sending.
    sender.on_status(Status(5, ()), 0.03)
    assert sender.next_retransmission(0.03, FAST) is None
    sender.on_sent(6, 0.03, again)
    assert sender.next_retransmission(0.15, FAST) is None
    assert sender.snapshot()["buffered_blocks"] == 0


def test_a_lost_retransmission_is_known_from_the_original_alone() -> None:
    sender = _sender()
    sender.on_sent(5, 0.0, _first(0))
    sender.on_status(Status(5, (_missing(5),)), 0.025)
    sender.on_sent(6, 0.03, sender.next_retransmission(0.03, FAST))
    sender.on_sent(7, 0.04)  # a burst without reliable blocks
    unseen = _missing(6, state=BurstState.NOT_SEEN)
    sender.on_status(Status(7, (_missing(5), unseen)), 0.075)
    assert sender.next_retransmission(0.08, FAST).attempt == 2


@pytest.mark.parametrize("long_range, timeout", [(False, 0.070), (True, 0.110)])
def test_silence_counts_as_a_loss_after_the_timeout(long_range, timeout) -> None:
    sender = _sender()
    sender.long_range = long_range
    sender.on_sent(5, 0.0, _first(0, 1))
    assert sender.next_retransmission(timeout - 0.001, FAST) is None
    assert sender.wake_at(timeout - 0.001, FAST) == pytest.approx(timeout)
    assert tuple(sender.next_retransmission(timeout + 0.001, FAST).blocks) == (0, 1)
    assert sender.wake_at(timeout + 0.001, FAST) == timeout + 0.001


def _answered(sender, first_id: int, begin: float, took: float, count: int = 30) -> float:
    """Bursts without reliable blocks, each confirmed ``took`` later; when the last one was."""

    for step in range(count):
        sender.on_sent(first_id + step, begin + step * took)
        sender.on_status(Status(first_id + step), begin + (step + 1) * took)
    return begin + count * took


def _repeated_at(sender, burst_id: int, now: float) -> list[float]:
    """Milliseconds after its first sending when an unanswered burst goes out again."""

    sender.on_sent(burst_id, now, _first(0))
    times = []
    for ms in range(1, 230):
        again = sender.next_retransmission(now + ms * 1e-3 + 1e-6, FAST)
        if again is not None:
            sender.on_sent(burst_id + 1 + len(times), now + ms * 1e-3, again)
            times.append(ms)
    return times


def test_the_timeout_follows_what_a_status_takes() -> None:
    sender = _sender()
    now = _answered(sender, 0, 0.0, 0.045)
    assert _repeated_at(sender, 100, now) == [70]  # never earlier than the formula says
    now = _answered(sender, 110, now + 1.0, 0.120)
    (once,) = _repeated_at(sender, 200, now)
    assert 120 <= once < 135
    now = _answered(sender, 210, now + 1.0, 0.300)
    assert _repeated_at(sender, 300, now) == []  # too slow to be of use
    now = _answered(sender, 310, now + 1.0, 0.045, count=60)
    assert _repeated_at(sender, 400, now) == [70]


def test_a_busy_peer_is_told_by_status_that_all_come_late() -> None:
    sender = _sender()
    now = _answered(sender, 0, 0.0, 0.120)
    assert sender.peer_busy_until < now  # slow, but in time to send again
    now = _answered(sender, 30, now, 0.250)
    assert sender.peer_busy_until == pytest.approx(now + 1.0)  # and no longer without news
    assert sender.snapshot()["timeout_ms"] == 200.0
    until = sender.peer_busy_until
    _answered(sender, 60, now, 0.045)
    assert sender.peer_busy_until == until  # quick ones do not prolong it


def test_a_busy_peer_need_not_be_too_late_every_time() -> None:
    sender = _sender()
    now = 0.0
    for step in range(60):
        sender.on_sent(step, now)
        now += 0.150 if step % 5 else 0.300
        sender.on_status(Status(step), now)
        assert step < 5 or sender.peer_busy_until > now


@pytest.mark.parametrize("long_range, took, quick", [
    (False, 0.050, True),
    (False, 0.099, True),  # half a lifetime, though the shortest timeout is 70 ms
    (False, 0.101, False),
    (True, 0.109, True),  # the shortest timeout, which is longer here
    (True, 0.111, False),
])
def test_a_peer_that_is_quick_now_and_then_is_not_busy(long_range, took, quick) -> None:
    sender = _sender()
    sender.long_range = long_range
    for step in range(0, 40, 2):
        for number, at, answer in ((step, step, took), (step + 1, step + 0.03, 0.170)):
            sender.on_sent(number, at)
            sender.on_status(Status(number), at + answer)
            busy = sender.peer_busy_until > at + answer
            assert busy != quick
    assert sender.snapshot()["timeout_ms"] == 200.0


def test_a_pause_is_soon_forgotten() -> None:
    sender = _sender()
    now = _answered(sender, 0, 0.0, 0.045)
    now = _answered(sender, 30, now, 1.0, count=2)
    assert sender.snapshot()["timeout_ms"] == 200.0
    now = _answered(sender, 32, now, 0.045, count=10)
    assert sender.snapshot()["timeout_ms"] < 200.0


def test_an_answer_counts_as_300_ms_at_most() -> None:
    def timeout_after(took: float) -> float:
        """The timeout when one STATUS took so long and eight usual ones came since."""

        sender = _sender()
        now = _answered(sender, 0, 0.0, 0.045)
        now = _answered(sender, 30, now, took, count=1)
        _answered(sender, 31, now, 0.045, count=8)
        return sender.snapshot()["timeout_ms"]

    assert timeout_after(0.2) < timeout_after(0.3) == timeout_after(1.0) < 200.0


def test_with_a_busy_peer_a_status_goes_alone_once_in_a_lifetime() -> None:
    receiver = RetxReceiver(RetxSettings())
    receiver.peer_busy_until = 5.0
    _take(receiver, 0.0, 0, _good(0))
    assert receiver.status_due_at() == pytest.approx(0.002)  # after a pause: at once
    receiver.on_status_sent(receiver.pending_status(0.002), 0.002)
    _take(receiver, 0.010, 1, _good(1))
    assert receiver.status_due_at() == pytest.approx(0.202)
    assert receiver.pending_status(0.011).latest_burst_id == 1  # it may ride at any time
    receiver.on_status_sent(receiver.pending_status(0.011), 0.011)
    _take(receiver, 0.012, 2, _good(2))
    assert receiver.status_due_at() == pytest.approx(0.211)
    receiver.peer_busy_until = 0.100  # what waits does not wait longer than that
    assert receiver.status_due_at() == pytest.approx(0.100)
    for over in (0.015, 0.0):  # but as long as with any peer
        receiver.peer_busy_until = over
        assert receiver.status_due_at() == pytest.approx(0.021)


def test_a_block_that_timed_out_waits_twice_as_long() -> None:
    sender = RetxSender(RetxSettings(), _airtime, v6_entries(), tx_lead_s=0.005)
    assert _repeated_at(sender, 5, 0.0) == [40, 120]


def test_only_the_first_status_that_names_a_burst_is_timed() -> None:
    sender = _sender()
    now = _answered(sender, 0, 0.0, 0.045)
    for late in range(1, 50):
        sender.on_status(Status(29), now + 0.01 * late)  # repeated
        sender.on_status(Status(20), now + 0.01 * late)  # overtaken
    assert sender.snapshot()["timeout_ms"] == 70.0


def _unanswered(sender, bursts: int, reports: int) -> None:
    """Bursts 0, 1, ... one every 0.1 s, each timed out; then what else the peer says."""

    for number in range(bursts):
        sender.on_sent(number, 0.1 * number, _first(0))
        sender.next_retransmission(0.1 * number + 0.08, FAST)
    for _ in range(reports):
        sender.on_report()


def test_a_peer_that_reports_but_never_sends_a_status_gets_no_repeats() -> None:
    sender = _sender()
    _unanswered(sender, 8, 3)
    sender.on_sent(20, 1.0, _first(0))
    assert sender.next_retransmission(1.08, FAST) is None
    assert sender.snapshot()["peer_silent"] == 1 and sender.snapshot()["buffered_bursts"] == 1
    # A STATUS can still ask for what is kept, and timeouts count again after it.
    sender.on_sent(21, 1.081)
    sender.on_status(Status(21, (_missing(20),)), 1.085)
    assert sender.next_retransmission(1.09, FAST).original_burst_id == 20
    sender.on_sent(22, 1.10, sender.next_retransmission(1.10, FAST))
    assert sender.next_retransmission(1.171, FAST).attempt == 2
    sender.next_retransmission(1.3, FAST)
    assert sender.snapshot()["buffered_bursts"] == sender.snapshot()["in_flight"] == 0


@pytest.mark.parametrize("bursts, reports", [(8, 0), (8, 2), (7, 50)])
def test_a_peer_not_heard_or_not_asked_enough_still_gets_repeats(bursts, reports) -> None:
    sender = _sender()
    _unanswered(sender, bursts, reports)
    sender.on_sent(20, 1.0, _first(0))
    assert sender.next_retransmission(1.08, FAST).original_burst_id == 20


def test_reports_while_nothing_waits_for_a_status_do_not_count() -> None:
    sender = _sender()
    for number in range(20):
        sender.on_sent(number, 0.001 * number, _first(0))
    sender.on_status(Status(19), 0.03)
    assert sender.next_retransmission(0.3, FAST) is None  # all of them long overdue
    for _ in range(50):
        sender.on_report()
    sender.on_sent(20, 1.0, _first(0))
    assert sender.next_retransmission(1.08, FAST) is not None


def test_nothing_goes_out_again_after_its_lifetime() -> None:
    sender = _sender()
    sender.on_sent(5, 0.0, _first(0))
    sender.on_status(Status(5, (_missing(5),)), 0.045)
    assert sender.next_retransmission(0.199, FAST) is not None
    assert sender.next_retransmission(0.201, FAST) is None
    assert sender.drain_given_up() == (GivenUp(5, (0,), "expired"),)
    assert sender.wake_at(0.201, FAST) is None


def test_what_the_peer_cannot_tell_stays_buffered() -> None:
    sender = _sender()
    for burst_id in range(60):
        sender.on_sent(burst_id, 0.001 * burst_id, _first(0))
    listed = (_missing(10, 0), _missing(11), _missing(59))
    sender.on_status(Status(59, listed, unknown_to=20), 0.06)
    # 21-58 are confirmed, and 10, which is listed although it is that old.
    assert sender.snapshot()["buffered_bursts"] == 21
    assert sender.next_retransmission(0.06, FAST).original_burst_id == 11
    # The others are sent again when their time is up, not before.
    sender.on_sent(60, 0.06, sender.next_retransmission(0.06, FAST))
    sender.on_sent(61, 0.061, sender.next_retransmission(0.061, FAST))
    assert sender.next_retransmission(0.069, FAST) is None
    assert sender.next_retransmission(0.071, FAST).original_burst_id == 0


def test_a_status_about_bursts_not_sent_yet_is_ignored() -> None:
    sender = _sender()
    sender.on_status(Status(700), 0.0)
    sender.on_sent(5, 0.0, _first(0))
    sender.on_status(Status(6), 0.045)
    assert sender.snapshot()["status_ignored"] == 2
    assert sender.snapshot()["buffered_bursts"] == 1


def test_burst_numbers_wrap_and_are_void_after_half_a_turn() -> None:
    sender = _sender()
    sender.on_sent(1022, 0.0, _first(0))
    sender.on_sent(1023, 0.0, _first(0))
    sender.on_sent(0, 0.0, _first(0))
    sender.on_status(Status(0, (_missing(1022),)), 0.005)
    assert sender.snapshot()["buffered_bursts"] == 1
    assert sender.next_retransmission(0.01, FAST).original_burst_id == 1022
    sender.on_sent((1022 + WINDOW_IDS - 1) % BURST_ID_MODULUS, 0.01)
    assert sender.next_retransmission(0.01, FAST) is not None
    sender.on_sent((1022 + WINDOW_IDS) % BURST_ID_MODULUS, 0.01)
    assert sender.next_retransmission(0.01, FAST) is None


def test_the_buffer_keeps_the_newest_bursts() -> None:
    sender = _sender()
    for burst_id in range(MAX_BUFFERED_BURSTS + 10):
        sender.on_sent(burst_id, 1e-4 * burst_id, _first(0))
        assert sender.snapshot()["buffered_bursts"] <= MAX_BUFFERED_BURSTS
    given_up = sender.drain_given_up()
    assert [item.original_burst_id for item in given_up] == list(range(10))
    assert {item.reason for item in given_up} == {"buffer_full"}


def test_retransmissions_take_at_most_their_share_of_the_air() -> None:
    sender = _sender()
    for burst_id in range(100):
        sender.on_sent(burst_id, 0.0, _first(0, 1, entry=SLOW))
    sender.on_status(Status(99, tuple(_missing(i) for i in range(60, 100))), 0.0)
    spent = 0.0
    for step in range(200):
        again = sender.next_retransmission(step * 1e-3, SLOW)
        if again is not None:
            assert again.airtime_s <= RetxSettings().max_burst_airtime_s
            sender.on_sent(100 + step, step * 1e-3, again)
            spent += again.airtime_s
    assert 0.8 * 0.25 * AIRTIME_WINDOW_S < spent <= 0.25 * AIRTIME_WINDOW_S


def test_one_block_goes_out_however_small_the_share() -> None:
    sender = _sender(max_airtime_share=1e-4)
    sender.on_sent(5, 0.0, _first(0, 1))
    sender.on_status(Status(5, (_missing(5),)), 0.005)
    again = sender.next_retransmission(0.01, FAST)
    assert tuple(again.blocks) == (0,)
    sender.on_sent(6, 0.01, again)
    assert sender.next_retransmission(0.02, FAST) is None


def test_a_retransmission_uses_the_slower_format_and_always_a_new_one() -> None:
    usable = v6_entries()
    assert retransmission_entry(FAST, SLOW, usable) is SLOW
    assert retransmission_entry(SLOW, FAST, usable) is SLOW
    # Old entries have no SIG2: MCS 12 carries 2.0 bits a symbol, 33 is the next below.
    assert retransmission_entry(mcs_entry(46), mcs_entry(12), usable).index == 33
    assert retransmission_entry(FAST, SLOW, (FAST,)) is FAST


# -- the receive side ------------------------------------------------------------


def test_a_block_counts_as_received_only_if_every_packet_checked() -> None:
    receiver = RetxReceiver(RetxSettings())
    falsely_decoded = BlockOutcome(True, False, (Packet(1, 1),))
    assert _take(receiver, 0.0, 9, _good(0), falsely_decoded) == (0,)
    status = receiver.pending_status(0.0)
    assert status == Status(9, (_missing(9, 0),), unknown_to=8)


def test_missing_bursts_are_listed_and_later_packets_wait_for_them() -> None:
    receiver = RetxReceiver(RetxSettings())
    assert _take(receiver, 0.0, 10, _good(0)) == (0,)
    assert receiver.status_due_at() == pytest.approx(0.002)
    status = receiver.pending_status(0.002)
    assert status == Status(10, (), unknown_to=9)
    receiver.on_status_sent(status, 0.002)
    assert receiver.status_due_at() is None

    assert _take(receiver, 0.010, 13, _good(3)) == ()
    unseen = BurstState.NOT_SEEN
    assert receiver.pending_status(0.012) == Status(
        13, (_missing(11, state=unseen), _missing(12, state=unseen)), unknown_to=9
    )
    assert _again(receiver, 0.05, 14, 11, (0,), _good(1)) == (1,)
    # Its header was never read, so only the peer knows whether block 0 was all of it.
    assert receiver.pending_status(0.05).entries[0] == _missing(11, 0)
    assert _again(receiver, 0.06, 15, 12, (0,), _good(2)) == (2, 3)


def test_a_copy_of_a_block_already_here_is_dropped_but_confirmed() -> None:
    receiver = RetxReceiver(RetxSettings())
    assert _take(receiver, 0.0, 1, _good(0), _good(1)) == (0, 1)
    receiver.on_status_sent(receiver.pending_status(0.002), 0.002)
    assert _again(receiver, 0.08, 2, 1, (0, 1), _good(0), _good(1)) == ()
    assert receiver.snapshot()["duplicate_blocks"] == 2
    assert receiver.pending_status(0.08) == Status(2, (), unknown_to=0)


def test_a_packet_waits_no_longer_than_the_hold_and_a_late_one_still_goes_up() -> None:
    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 1, _good(0))
    assert _take(receiver, 0.010, 2, LOST, _good(2)) == ()
    assert _take(receiver, 0.100, 3, _good(4)) == ()  # 3 is missing as well
    assert receiver.release(0.159) == ()
    assert receiver.release(0.161) == (Packet(2, 2),)
    assert _again(receiver, 0.170, 4, 2, (0,), _good(1)) == (1,)
    assert receiver.snapshot()["late_packets"] == 1
    assert receiver.release(0.249) == ()
    assert receiver.release(0.251) == (Packet(4, 4),)
    assert receiver.snapshot()["held_packets"] == 0


@pytest.mark.parametrize("long_range, interval", [(False, 0.010), (True, 0.030)])
def test_bad_news_goes_into_three_status(long_range, interval) -> None:
    receiver = RetxReceiver(RetxSettings())
    receiver.long_range = long_range
    _take(receiver, 0.0, 1, _good(0), LOST)
    sent = []
    while (due := receiver.status_due_at()) is not None:
        status = receiver.pending_status(due)
        assert status.entries == (_missing(1, 0),)
        receiver.on_status_sent(status, due)
        sent.append(due)
    assert sent == pytest.approx([0.002, 0.002 + interval, 0.002 + 2 * interval])


def test_a_status_alone_never_asks_for_a_status() -> None:
    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 1, _good(0))
    receiver.on_status_sent(receiver.pending_status(0.002), 0.002)
    _take(receiver, 0.1, 4, PLAIN, status_only=True)
    assert receiver.status_due_at() is None
    # The gap is told as soon as anything else arrives.
    _take(receiver, 0.11, 5, PLAIN)
    assert [entry.burst_id for entry in receiver.pending_status(0.11).entries] == [2, 3]


def test_losses_without_reliable_traffic_ask_for_nothing() -> None:
    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 1, PLAIN)
    _take(receiver, 0.01, 5, PLAIN, LOST)
    assert receiver.status_due_at() is None
    # A retransmission is reliable traffic even if nothing of it can be read.
    assert _again(receiver, 0.02, 6, 5, (1,), LOST) == ()
    assert receiver.status_due_at() == pytest.approx(0.022)


def test_a_restarted_peer_is_recognised_and_loses_nothing_new() -> None:
    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 300, _good(5000))
    _take(receiver, 0.01, 302, _good(5002))
    assert _take(receiver, 0.02, 0, _good(0)) == (5002, 0)  # the number goes back
    assert receiver.snapshot()["restarts"] == 1

    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 2, _good(5000))
    assert _take(receiver, 0.01, 5, _good(3)) == (3,)  # it seems to advance, the packets do not
    assert receiver.snapshot()["restarts"] == 1
    assert receiver.pending_status(0.01) == Status(5, (), unknown_to=4)


def test_a_peer_that_was_down_for_long_is_recognised_at_its_first_burst() -> None:
    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 300, _good(5000))
    assert _take(receiver, 5.0, 0, _good(0)) == (0,)
    assert _take(receiver, 5.01, 1, _good(1)) == (1,)
    assert receiver.snapshot()["restarts"] == 1
    # Its first burst is remembered: a copy of it is a copy.
    assert _again(receiver, 5.08, 2, 0, (0,), _good(0)) == ()


@pytest.mark.parametrize("heard_first", [0, 300])
def test_a_receiver_that_just_started_confirms_only_what_it_saw(heard_first) -> None:
    sender, receiver = _sender(), RetxReceiver(RetxSettings())
    for step in range(10):
        sender.on_sent((heard_first + step - 9) % BURST_ID_MODULUS, 0.001 * step, _first(0))
    _take(receiver, 0.015, heard_first, _good(9))
    status = receiver.pending_status(0.017)
    sender.on_status(decode_status_lcp(decode_lcp(status_lcp(status, src_node=1))), 0.018)
    assert sender.snapshot()["buffered_bursts"] == 9
    again = sender.next_retransmission(0.0701, FAST)
    assert again.original_burst_id == (heard_first - 9) % BURST_ID_MODULUS


def test_a_long_silence_leaves_nothing_confirmed_that_was_not_seen() -> None:
    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 5, _good(0))
    receiver.on_status_sent(receiver.pending_status(0.002), 0.002)
    # Two more bursts, or 1026: this receiver cannot know.
    assert _take(receiver, 1.0, 8, _good(1)) == (1,)
    assert receiver.pending_status(1.0) == Status(8, (), unknown_to=7)
    # Number 5 is another burst now: its blocks are no copies of the old ones.
    assert _again(receiver, 1.01, 9, 5, (0,), _good(2)) == (2,)
    assert "duplicate_blocks" not in receiver.snapshot()
    assert receiver.pending_status(1.02).entries == (_missing(5, 0),)
    # What was sent before the first burst heard is given up by now.
    _take(receiver, 1.22, 10, _good(3))
    assert receiver.pending_status(1.22) == Status(10)


def test_a_repeat_that_comes_after_a_long_silence_is_not_delivered_twice() -> None:
    """The samples were held up for a second on their way, or in this program."""

    receiver = RetxReceiver(RetxSettings())
    _take(receiver, 0.0, 5, _good(0, 1), _good(2))
    _take(receiver, 0.01, 7, _good(5))  # 6 is lost, with 3 and 4
    assert receiver.release(0.2) == (Packet(5, 5),)
    assert _again(receiver, 1.0, 8, 5, (0, 1), _good(0, 1), _good(2)) == ()
    assert _again(receiver, 1.001, 9, 6, (0,), _good(3)) == (3,)  # that one is new
    assert _again(receiver, 1.002, 10, 6, (0,), _good(3)) == ()
    assert receiver.snapshot()["duplicate_packets"] == 3
    # A peer that started again is no copy, not even with its first sequences.
    assert _again(receiver, 2.0, 1, 0, (0,), _good(0)) == (0,)


def test_what_a_receiver_remembers_of_the_packets_it_took_is_bounded() -> None:
    receiver = RetxReceiver(RetxSettings())
    for number in range(3000):
        assert _take(receiver, number * 1e-3, number % BURST_ID_MODULUS, _good(number)) == (number,)
    assert len(receiver._taken) == 2048


def test_status_keep_their_distance_however_many_bursts_are_lost() -> None:
    receiver, sent = RetxReceiver(RetxSettings()), []
    for number in range(0, 400, 2):  # every other burst is lost, one a millisecond
        now = number * 1e-3
        _take(receiver, now, number, _good(number))
        if receiver.status_due_at() <= now:
            receiver.on_status_sent(receiver.pending_status(now), now)
            sent.append(now)
    assert 30 < len(sent) <= 40 and min(np.diff(sent)) >= 0.0099


@pytest.mark.parametrize("since_contact, room", [(0.01, 41), (0.25, 42)])
def test_a_status_without_room_lists_the_newest_and_says_so(since_contact, room) -> None:
    def status_after(missing: int) -> Status:
        receiver = RetxReceiver(RetxSettings())
        _take(receiver, 0.0, 0, _good(0))
        _take(receiver, since_contact, missing + 1, _good(1))
        return receiver.pending_status(since_contact)

    status = status_after(room)
    assert [entry.burst_id for entry in status.entries] == list(range(1, room + 1))
    assert status.unknown_to == (BURST_ID_MODULUS - 1 if room == 41 else None)
    status = status_after(60)
    assert [entry.burst_id for entry in status.entries] == list(range(20, 61))
    assert len(status.entries) == MAX_STATUS_ENTRIES - 1
    assert status.unknown_to == 19


def test_what_the_receiver_keeps_is_bounded() -> None:
    receiver = RetxReceiver(RetxSettings())
    handed_up = []
    for number in range(5000):
        if number != 1:  # everything after it waits
            handed_up += _take(receiver, number * 1e-5, number % BURST_ID_MODULUS, _good(number))
        kept = receiver.snapshot()
        assert kept["known_bursts"] <= WINDOW_IDS
        assert kept["held_packets"] <= MAX_HELD_PACKETS
    assert handed_up == [0, *range(2, 5000)]


def test_the_packet_order_survives_the_sequence_wrap() -> None:
    receiver = RetxReceiver(RetxSettings())
    assert _take(receiver, 0.0, 1, _good(65534)) == (65534,)
    assert _take(receiver, 0.01, 2, LOST, _good(0, 1)) == ()
    assert _again(receiver, 0.05, 3, 2, (0,), _good(65535)) == (65535, 0, 1)


def test_soft_information_is_named_for_the_store_that_owns_it() -> None:
    receiver = RetxReceiver(RetxSettings())
    kept = BlockOutcome(False, soft_kept=True)
    _take(receiver, 0.0, 1, _good(0), kept, kept)
    listed = receiver.pending_status(0.0).entries
    assert listed == (_missing(1, 0, state=BurstState.SOFT_KEPT),)
    _again(receiver, 0.05, 2, 1, (1,), _good(1))
    assert receiver.drain_forgotten() == ((1, 1),)
    _take(receiver, 0.25, 3, PLAIN)  # burst 1 is too old to be repaired
    assert receiver.drain_forgotten() == ((1, 2),)
    assert receiver.drain_forgotten() == ()


# -- both ends, in virtual time ----------------------------------------------------

TICK_S = 0.001
DECODE_S = 0.005


@dataclass
class _OnAir:
    """One burst on its way: what each block holds, and the STATUS riding in the last one."""

    burst_id: int | None  # None: in the old format, which has no number
    blocks: tuple[tuple[tuple[int, int], ...], ...]  # packets (life, sequence) by block
    original: int | None = None
    numbers: tuple[int, ...] = ()
    status: bytes | None = None
    status_only: bool = False


@dataclass
class _End:
    """A node.  Its radio sends one burst at a time: a STATUS alone, blocks again, new data, or
    a link report, which a STATUS that waits rides on.  Reports are at least 0.1 s apart, as in
    ``LinkController``, and 0.2 s without data from the peer."""

    life: int = 0
    sender: RetxSender = field(default_factory=_sender)
    receiver: RetxReceiver = field(default_factory=lambda: RetxReceiver(RetxSettings()))
    burst_id: int = 0
    sequence: int = 0
    queue: deque = field(default_factory=deque)
    busy_until: float = 0.0
    first_sent: dict = field(default_factory=dict)  # burst number -> when
    offered: dict = field(default_factory=dict)  # packet -> when it was first on the air
    resent: list = field(default_factory=list)  # (when, air time)
    arrived: dict = field(default_factory=dict)  # packet -> when
    handed_up: list = field(default_factory=list)  # packets
    status_alone: list = field(default_factory=list)  # when
    old_control: bool = False  # control bursts in the old format
    reported_at: float = 0.0
    heard_data: bool = False

    def offer(self) -> None:
        self.queue.append((self.life, self.sequence))
        self.sequence += 1

    def _status(self, now: float) -> bytes | None:
        status = self.receiver.pending_status(now)
        if status is None:
            return None
        self.receiver.on_status_sent(status, now)
        return status_lcp(status, src_node=1)

    def next_burst(self, now: float) -> tuple[_OnAir, float] | None:
        if now < self.busy_until:
            return None
        burst_id = self.burst_id % BURST_ID_MODULUS
        due = self.receiver.status_due_at()
        if due is not None and due <= now and not self.queue:  # else it rides on the data
            burst, airtime = self._control(burst_id, now, status_only=True)
            self.status_alone.append(now)
        elif (again := self.sender.next_retransmission(now, FAST)) is not None:
            assert again.attempt <= 2
            assert now <= self.first_sent[again.original_burst_id] + 0.200
            numbers = tuple(again.blocks)
            burst = _OnAir(
                burst_id, tuple(again.blocks.values()), again.original_burst_id, numbers
            )
            airtime = again.airtime_s
            self.sender.on_sent(burst_id, now, again)
            self.resent.append((now, airtime))
        elif self.queue:
            blocks = tuple((self.queue.popleft(),) for _ in range(min(4, len(self.queue))))
            burst = _OnAir(burst_id, blocks, status=self._status(now))
            airtime = _airtime(FAST, BLOCK_BYTES, len(blocks))
            first = FirstTransmission(FAST, 1, BLOCK_BYTES, dict(enumerate(blocks)))
            self.sender.on_sent(burst_id, now, first)
            self.first_sent[burst_id] = now
            self.offered.update((packet, now) for block in blocks for packet in block)
        elif now >= self.reported_at + (0.101 if self.heard_data else 0.2):
            burst, airtime = self._control(burst_id, now, status_only=False)
            self.reported_at, self.heard_data = now, False
        else:
            return None
        self.burst_id += burst.burst_id is not None
        self.busy_until = now + airtime
        return burst, airtime

    def _control(self, burst_id: int, now: float, *, status_only: bool) -> tuple[_OnAir, float]:
        if self.old_control:
            burst_id = None
        else:
            self.sender.on_sent(burst_id, now)
        burst = _OnAir(burst_id, ((),), status=self._status(now), status_only=status_only)
        return burst, _airtime(SLOW, 60, 1)

    def take(self, burst: _OnAir, failed: set[int], now: float) -> None:
        self.heard_data = self.heard_data or (burst.original is None and any(burst.blocks))
        outcomes = []
        for index, packets in enumerate(burst.blocks):
            if index in failed:
                outcomes.append(LOST)
                continue
            for packet in packets:
                self.arrived.setdefault(packet, now)
            held = tuple(Packet(sequence % 65536, (life, sequence)) for life, sequence in packets)
            outcomes.append(BlockOutcome(True, True, held))
        if burst.status is not None and len(burst.blocks) - 1 not in failed:
            self.sender.on_status(decode_status_lcp(decode_lcp(burst.status)), now)
            self.receiver.peer_busy_until = self.sender.peer_busy_until  # only now: RetxNode
        if burst.burst_id is None:
            return
        self._hand_up(
            self.receiver.on_burst(
                ReceivedBurst(
                    burst.burst_id, tuple(outcomes), burst.original, burst.numbers,
                    burst.status_only and not failed,
                ),
                now,
            ),
            now,
        )

    def tick(self, now: float) -> None:
        self._hand_up(self.receiver.release(now), now)
        kept, known = self.sender.snapshot(), self.receiver.snapshot()
        assert kept["buffered_bursts"] <= MAX_BUFFERED_BURSTS
        assert kept["in_flight"] <= WINDOW_IDS
        assert known["known_bursts"] <= WINDOW_IDS
        assert known["held_packets"] <= MAX_HELD_PACKETS

    def _hand_up(self, packets, now: float) -> None:
        for packet in packets:
            assert now <= self.arrived[packet.content] + 0.150 + 1.5 * TICK_S
            self.handed_up.append(packet.content)


class _Link:
    """Two ends; ``loss(rng, now, sender index, burst)`` gives the failed blocks, None: no burst."""

    def __init__(self, loss, *, seed: int = 1, old_control: bool = False) -> None:
        self.ends = [_End(old_control=old_control), _End(old_control=old_control)]
        self.loss = loss
        self.rng = random.Random(seed)
        self.on_air: list[deque] = [deque(), deque()]  # by receiving end
        self.down: set[int] = set()  # ends that neither hear nor send
        self.takes_s = [0.0, 0.0]  # what one burst costs a receiver; 64 can wait
        self.free_at = [0.0, 0.0]
        self.pause = (0.0, 0.0)  # what would arrive between these arrives at the second
        self.now = 0.0
        self.step = 0

    def run(self, seconds: float, *, offer_every: int | None = 4, offers=None) -> None:
        """``offer_every``: ticks from one new packet to the next, at both ends.
        ``offers(index, step)`` instead: whether this end has a new packet in this tick."""

        if offers is None:
            def offers(index, step):
                return offer_every is not None and step % offer_every == 0
        for _ in range(round(seconds / TICK_S)):
            self.step += 1
            self.now = now = self.step * TICK_S
            for index, end in enumerate(self.ends):
                arriving = self.on_air[index]
                if index in self.down:
                    while arriving and arriving[0][0] <= now:
                        arriving.popleft()
                    continue
                while arriving and arriving[0][0] <= now and self.free_at[index] <= now:
                    _, burst, failed = arriving.popleft()
                    self.free_at[index] = max(self.free_at[index], now - TICK_S) + (
                        self.takes_s[index])
                    end.take(burst, failed, now)
                while len(arriving) > 64 and arriving[64][0] <= now:
                    del arriving[64]
                end.tick(now)
                if offers(index, self.step):
                    end.offer()
                sent = end.next_burst(now)
                if sent is not None:
                    burst, airtime = sent
                    failed = self.loss(self.rng, now, index, burst)
                    if failed is not None:
                        at = now + LEAD_S + airtime + DECODE_S
                        if self.pause[0] <= at < self.pause[1]:
                            at = self.pause[1]
                        self.on_air[1 - index].append((at, burst, failed))

    def lost_share(self, index: int, *, sent_from: float = 0.0) -> float:
        """Of the packets end ``index`` sent, those the other never handed up."""

        sent = {p for p, at in self.ends[index].offered.items() if at >= sent_from}
        assert len(sent) > 100
        return len(sent - set(self.ends[1 - index].handed_up)) / len(sent)

    def finish(self) -> None:
        """Stop the traffic; both ends come to rest and kept all promises."""

        self.run(0.6, offer_every=None)
        for end in self.ends:
            kept, known = end.sender.snapshot(), end.receiver.snapshot()
            assert not end.queue
            assert kept["buffered_bursts"] == kept["in_flight"] == 0
            assert known["held_packets"] == 0
            assert end.receiver.status_due_at() is None
            assert not [at for at in end.status_alone if at > self.now - 0.1]
            assert len(end.handed_up) == len(set(end.handed_up))
            # Out of order only where a packet came after its turn was given up.
            top, late = -1, 0
            for _, sequence in end.handed_up:
                late += sequence < top
                top = max(top, sequence)
            if known.get("restarts", 0) == 0:
                assert late == known.get("late_packets", 0)
            window: deque = deque()
            for at, airtime in end.resent:
                window.append((at, airtime))
                while window[0][0] + AIRTIME_WINDOW_S <= at + 1e-9:  # one time, two roundings
                    window.popleft()
                assert sum(used for _, used in window) <= 0.25 * AIRTIME_WINDOW_S + 1e-9


def _no_loss(rng, now, index, burst):
    return set()


def _random_loss(block: float, burst_share: float = 0.0):
    def loss(rng, now, index, burst):
        if rng.random() < burst_share:
            return None
        return {number for number in range(len(burst.blocks)) if rng.random() < block}

    return loss


def test_without_loss_nothing_is_sent_twice() -> None:
    link = _Link(_no_loss)
    link.run(2.0)
    link.finish()
    for index, end in enumerate(link.ends):
        assert link.lost_share(index) == 0.0
        assert end.resent == []


@pytest.mark.parametrize("seed", range(3))
def test_random_losses_are_repaired_across_the_number_wrap(seed) -> None:
    link = _Link(_random_loss(0.10, 0.05), seed=seed)
    link.run(5.0)
    link.finish()
    for index, end in enumerate(link.ends):
        assert end.burst_id > BURST_ID_MODULUS
        assert link.lost_share(index) < 0.01  # 14.5 % without retransmission


def test_whole_bursts_lost_are_repaired() -> None:
    link = _Link(_random_loss(0.0, 0.20))
    link.run(4.0)
    link.finish()
    assert max(link.lost_share(0), link.lost_share(1)) < 0.02


def test_losses_in_a_row_are_repaired() -> None:
    # 30 ms of nothing, both ways, every 200 ms: 15 % of the bursts.
    link = _Link(lambda rng, now, index, burst: None if now % 0.2 >= 0.17 else set())
    link.run(3.0)
    link.finish()
    assert max(link.lost_share(0), link.lost_share(1)) == 0.0


def test_lost_status_cost_copies_but_neither_duplicates_nor_the_share() -> None:
    def loss(rng, now, index, burst):
        if index == 1:
            if burst.status_only:
                return None
            burst.status = None
        return {number for number in range(len(burst.blocks)) if rng.random() < 0.10}

    link = _Link(loss)
    link.run(3.0)
    link.finish()
    assert link.lost_share(0) < 0.02
    assert link.lost_share(1) < 0.01
    assert link.ends[1].receiver.snapshot()["duplicate_blocks"] > 100


def test_a_very_bad_link_neither_blocks_nor_talks_to_itself() -> None:
    link = _Link(_random_loss(0.3, 0.5))
    link.run(3.0)
    link.finish()  # both come to rest
    link.loss = _no_loss
    good_from = link.now
    link.run(1.0)
    link.finish()
    assert link.lost_share(0, sent_from=good_from) == 0.0
    assert link.lost_share(1, sent_from=good_from) == 0.0


def test_a_receiver_too_slow_is_not_given_more_to_do() -> None:
    link = _Link(_no_loss)
    link.run(1.0)
    link.takes_s[1] = 0.0045  # a burst every 4 ms comes in
    link.run(3.0)
    slow = link.now
    end = link.ends[0]
    assert sum(at > slow - 2.0 for at, _ in end.resent) < 10  # of 500 bursts
    assert sum(at > slow - 2.0 for at in end.status_alone) <= 10
    assert end.sender.peer_busy_until > slow
    link.takes_s[1] = 0.0
    link.run(2.0)
    assert end.sender.peer_busy_until < link.now
    assert end.sender.snapshot()["timeout_ms"] == 70.0
    link.finish()
    assert link.lost_share(0, sent_from=slow + 0.2) == 0.0


@pytest.mark.parametrize("old_control", [False, True])
@pytest.mark.parametrize("every", [5, 12])
def test_after_a_pause_one_way_traffic_goes_out_once(every, old_control) -> None:
    """The other end took this one for busy, and gets no STATUS any more that says otherwise."""

    link = _Link(_no_loss, old_control=old_control)
    link.run(2.0, offer_every=every)
    link.pause = (link.now, link.now + 1.0)
    link.run(0.3, offer_every=every)
    link.run(6.0, offers=lambda index, step: index == 0 and step % every == 0)
    one, two = link.ends
    assert link.pause[1] < two.receiver.peer_busy_until < link.pause[1] + 1.5
    late = [at for at, _ in one.resent if at > two.receiver.peer_busy_until + 0.1]
    assert late == []
    assert one.sender.snapshot()["timeout_ms"] < 80.0
    link.finish()


def _back_and_forth(index: int, step: int) -> bool:
    """Once a second two packets 30 ms apart one way, then two the other way."""

    return step % 1000 in ((100, 130) if index == 0 else (150, 180))


@pytest.mark.parametrize("old_control", [False, True])
@pytest.mark.parametrize("paused", [False, True])
def test_a_few_packets_back_and_forth_keep_their_timeout(paused, old_control) -> None:
    link = _Link(_no_loss, old_control=old_control)
    link.run(3.0, offers=_back_and_forth)
    if paused:
        link.pause = (link.now, link.now + 1.0)
        link.run(1.06, offers=_back_and_forth)
        if old_control:  # else a report soon says that a newer burst came at once
            assert all(end.sender.snapshot()["timeout_ms"] == 200.0 for end in link.ends)
        link.run(5.0, offers=_back_and_forth)
    before = link.now
    for _ in range(100):
        link.run(0.1, offers=_back_and_forth)
        for end in link.ends:
            assert end.sender.peer_busy_until < link.now
            assert end.sender.snapshot()["timeout_ms"] < 180.0
    assert all(end.sender.snapshot()["timeout_ms"] == 70.0 for end in link.ends)
    assert not [at for end in link.ends for at, _ in end.resent if at > before]
    link.finish()


@pytest.mark.parametrize("old_control", [False, True])
def test_after_a_pause_a_packet_each_way_now_and_then_is_answered_at_once(old_control) -> None:
    """If STATUS had to be further apart than the packets, many would wait for a report to ride
    on, and the two ends would go on taking each other for busy."""

    def offers(index, step):
        return step % 230 == 0

    link = _Link(_no_loss, old_control=old_control)
    link.run(3.02, offers=offers)  # the STATUS for the packets sent at 2.99 are on their way
    link.pause = (link.now, link.now + 1.0)
    link.run(1.1, offers=offers)
    assert all(end.sender.peer_busy_until > link.now for end in link.ends)
    link.run(10.0, offers=offers)
    before = link.now
    for _ in range(50):
        link.run(0.1, offers=offers)
        for end in link.ends:
            assert end.sender.peer_busy_until < link.now
            assert end.sender.snapshot()["timeout_ms"] == 70.0
    assert not [at for end in link.ends for at, _ in end.resent if at > before]
    link.finish()


@pytest.mark.parametrize("old_control", [False, True])
def test_a_receiver_too_slow_gets_few_status_where_none_can_ride(old_control) -> None:
    link = _Link(_no_loss, old_control=old_control)

    def offers(index, step):  # 100 packets a second each way, 5 ms apart
        return step % 10 == 5 * index

    link.run(1.0, offers=offers)
    alone = link.ends[0].status_alone
    assert len(alone) > 40
    link.takes_s[1] = 0.012
    link.run(2.0, offers=offers)
    seen = len(alone)
    link.run(4.0, offers=offers)
    assert len(alone) - seen <= 21  # one in 0.2 s, however long it lasts
    link.takes_s[1] = 0.0
    link.run(2.0, offers=offers)
    assert len(alone) - seen > 50
    link.finish()


def test_after_a_second_of_silence_new_data_flows_at_once() -> None:
    link = _Link(lambda rng, now, index, burst: None if 1.0 <= now < 2.0 else set())
    link.run(3.0)
    link.finish()
    assert link.lost_share(0, sent_from=2.0) == 0.0
    assert link.lost_share(1, sent_from=2.0) == 0.0


def test_what_was_sent_before_the_first_contact_is_repaired() -> None:
    link = _Link(lambda rng, now, index, burst: None if now < 0.05 else set())
    link.run(1.0)
    link.finish()
    assert link.lost_share(0) == link.lost_share(1) == 0.0


def test_a_restarted_receiver_confirms_nothing_it_never_saw() -> None:
    # The last 30 ms before the restart are lost: only the new receiver can tell.
    link = _Link(lambda rng, now, index, burst: None if 0.97 <= now < 1.0 else set())
    link.run(0.999)
    old = link.ends[0]
    link.ends[0] = new = _End(life=1)
    link.run(1.0)
    link.finish()
    assert set(old.handed_up) | set(new.handed_up) == set(link.ends[1].offered)


@pytest.mark.parametrize("down_s", [0.0, 0.3, 1.0])
def test_one_end_restarts(down_s) -> None:
    link = _Link(_no_loss)
    link.run(1.0)
    old = link.ends[0]
    link.down.add(0)
    link.run(down_s)
    link.down.clear()
    link.ends[0] = new = _End(life=1)
    restarted_at = link.now
    link.run(1.0)
    link.finish()
    peer = link.ends[1]
    assert peer.receiver.snapshot()["restarts"] == 1
    assert set(old.offered) | set(new.offered) == set(peer.handed_up)
    assert len(old.handed_up) == len(set(old.handed_up))
    # What the peer sent while this end was down for long is lost, nothing after that.
    # (Only a receiver that lost its memory may take a packet a second time.)
    since = 0.0 if down_s == 0.0 else restarted_at
    sent = {packet for packet, at in peer.offered.items() if at >= since}
    assert sent <= set(old.handed_up) | set(new.handed_up)
