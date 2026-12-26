"""Long-range bursts in the streaming receiver, beside the short ones."""

from __future__ import annotations

import gc
import itertools
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from ofdm_link.phy import burst_v6, long_stream, native_backend, sync_long
from ofdm_link.phy.burst import BurstConfig, BurstDecodeError, V6Config
from ofdm_link.phy.burst_v5 import encode_burst_v5
from ofdm_link.phy.burst_v6 import encode_burst_v6
from ofdm_link.phy.long_stream import LongStream
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_link.phy.streaming import StreamingBurstDecoder, decode_burst_segment
from ofdm_link.phy.sync_long import LongCandidate

LISTENING = BurstConfig(v6=V6Config(long_rx=True))
MIX = (20, 12, 33, 23, 21, 24, 20, 20, 12, 22, 46, 20, 33)
TAIL = 12_000  # the detector needs this much after a preamble to be sure


def _stream(rates=MIX, *, seed=1, snr_db=26.0, gap=(80, 900), tail=TAIL):
    """Bursts of these rates in noise: the samples, and (start, contents) of each."""

    rng = np.random.default_rng(seed)
    pieces, sent, position = [], [], 0
    for number, rate in enumerate(rates):
        quiet = int(rng.integers(*gap))
        blocks = (rng.bytes(int(rng.choice([40, 60, 150, 500]))),)
        if rate < 20:
            samples = encode_burst_v5(blocks[0], mcs_entry(rate), scrambler_seed=5).samples
        else:
            samples = encode_burst_v6(blocks, mcs_entry(rate), scrambler_seed=1 + number,
                                      burst_id=number).samples
        pieces += [np.zeros(quiet), samples]
        sent.append((position + quiet, rate, blocks))
        position += quiet + samples.size
    pieces.append(np.zeros(tail))
    stream = np.concatenate(pieces)
    stream = stream * np.exp(2j * np.pi * 0.1 / 64 * np.arange(stream.size))
    noise = rng.normal(size=(stream.size, 2)) @ [1, 1j]
    return (0.1 * (stream + np.sqrt(0.5 * 10 ** (-snr_db / 10)) * noise)).astype(np.complex64), sent


def _contents(burst):
    return getattr(burst, "blocks", None) or (burst.body,)


def _receive(stream, cuts, *, segments=False, config=LISTENING):
    """Every burst as (start, contents, SNR), in the order of delivery, and the counters."""

    decoder = StreamingBurstDecoder(config)
    out = []

    def take(chunk):
        if not segments:
            return decoder.feed(chunk)
        got = [decode_burst_segment(item, config) for item in decoder.feed_segments(chunk)]
        for burst in got:
            decoder.record_payload_outcome(None, burst)
        return got

    for first, last in zip([0, *cuts], [*cuts, stream.size], strict=True):
        out += take(stream[first:last])
    if decoder.wait_long(60.0):
        out += take(stream[:0])
    decoder.close()
    return [(b.burst_start, _contents(b), decoder.snr_at(b.burst_start)) for b in out], (
        decoder.snapshot())


def test_a_long_burst_is_never_received_again(monkeypatch) -> None:
    """Receiving again is for the short preamble's frequency offset; here every burst asks for it."""

    monkeypatch.setattr(burst_v6, "_CFO_SHARE", -1.0)
    stream, sent = _stream((20, 24, 23, 46))
    got, _ = _receive(stream, [])
    assert sorted((start, contents) for start, contents, _ in got) == [
        (start, contents) for start, _, contents in sent
    ]


def test_long_and_short_bursts_come_out_the_same_however_the_stream_is_cut() -> None:
    stream, sent = _stream()
    expected, counters = _receive(stream, [])
    assert [(pytest.approx(start, abs=3), blocks) for start, _, blocks in sent] == [
        item[:2] for item in sorted(expected)]
    assert (counters.detected_long_candidates, counters.header_decode_failure) == (7, 0)
    assert (counters.bursts_v6, counters.valid_decoded_bursts) == (11, 13)
    rng = np.random.default_rng(3)
    for cuts in (range(777, stream.size, 777), range(8192, stream.size, 8192),
                 np.sort(rng.integers(1, stream.size, 40))):
        for segments in (False, True):
            got, same = _receive(stream, list(cuts), segments=segments)
            assert same == counters
            for (start, blocks, snr), wanted in zip(sorted(got), sorted(expected), strict=True):
                assert (start, blocks) == wanted[:2]
                assert snr == pytest.approx(wanted[2], abs=1e-3)


def test_short_bursts_neither_change_nor_wait_when_the_detector_is_behind(monkeypatch) -> None:
    release, scan = threading.Event(), sync_long.scan

    def stuck(samples, config):
        assert release.wait(60.0)
        return scan(samples, config)

    monkeypatch.setattr(sync_long, "scan", stuck)
    stream, sent = _stream()
    plain, listening = StreamingBurstDecoder(), StreamingBurstDecoder(LISTENING)
    try:
        for first in range(0, stream.size, 5000):
            chunk = stream[first : first + 5000]
            assert ([(b.burst_start, _contents(b)) for b in listening.feed(chunk)]
                    == [(b.burst_start, _contents(b)) for b in plain.feed(chunk)])
        assert plain.snapshot().valid_decoded_bursts == 6
        assert not listening.wait_long(0.0)
        release.set()
        assert listening.wait_long(60.0)
        late = listening.feed(stream[:0])
        assert [_contents(b) for b in late] == [blocks for _, rate, blocks in sent
                                                if 20 <= rate < 24]
        # The readings of the late ones went to their places among the others.
        starts = [start for start, _ in listening._snr_by_start]
        assert starts == sorted(starts) and len(starts) == len(sent)
    finally:
        release.set()
        listening.close()


def test_a_bad_header_costs_that_burst_only() -> None:
    stream, sent = _stream((20, 23, 20))
    start = sent[1][0]
    rng = np.random.default_rng(6)
    stream[start + 832 : start + 2272] = 0.1 * (rng.normal(size=(1440, 2)) @ [1, 1j])
    got, counters = _receive(stream, [])
    assert [contents for _, contents, _ in got] == [sent[0][2], sent[2][2]]
    assert (counters.header_decode_success, counters.header_decode_failure) == (2, 1)


def test_a_cut_stream_forgets_the_burst_it_ended_in() -> None:
    first, sent = _stream((20,), seed=4, tail=0)
    second, wanted = _stream((21, 12), seed=5)
    decoder = StreamingBurstDecoder(LISTENING)
    decoder.feed(first[: sent[0][0] + 3000])
    decoder.reset_stream()
    out = [*decoder.feed(second)]
    assert decoder.wait_long(60.0)
    out += decoder.feed(second[:0])
    decoder.close()
    assert sorted(map(_contents, out)) == sorted(blocks for _, _, blocks in wanted)


def test_a_cut_stream_forgets_where_its_bursts_lay() -> None:
    """The header decoded and told how long the burst is; the next stream begins inside that."""

    first, sent = _stream((20,), seed=4, tail=0)
    second, wanted = _stream((20, 21), seed=5, gap=(300, 301))
    decoder = StreamingBurstDecoder(LISTENING)
    decoder.feed(first[:-300])
    assert decoder.wait_long(60.0)
    decoder.feed(first[:0])
    decoder._long.note_burst(sent[0][0], sent[0][0] + 40_000)  # as a longer one would
    decoder.reset_stream()
    out = [*decoder.feed(second)]
    assert decoder.wait_long(60.0)
    out += decoder.feed(second[:0])
    decoder.close()
    assert [_contents(burst) for burst in out] == [blocks for _, _, blocks in wanted]


@pytest.mark.parametrize("name", ["probe_long_burst", "measure_long_preamble"])
def test_an_unexpected_error_costs_one_candidate(monkeypatch, name) -> None:
    from ofdm_link.phy import streaming

    module = long_stream if name == "probe_long_burst" else streaming
    real, calls = getattr(module, name), itertools.count()

    def once(*args):
        if next(calls) == 1:
            raise ValueError("unexpected")
        return real(*args)

    monkeypatch.setattr(module, name, once)
    stream, sent = _stream((20, 21, 22, 23))
    got, counters = _receive(stream, range(8192, stream.size, 8192))
    lost = name == "probe_long_burst"  # without its SNR a burst is delivered all the same
    assert [blocks for _, blocks, _ in got] == [
        blocks for number, (_, _, blocks) in enumerate(sent) if not (lost and number == 1)]
    assert counters.header_decode_failure == lost
    assert (counters.long_rx, counters.long_rx_errors, counters.long_rx_last_error) == (
        "on", 1, "ValueError: unexpected")


def test_a_detector_that_fails_once_is_replaced(monkeypatch) -> None:
    scan, calls = sync_long.scan, itertools.count()

    def once(samples, config):
        if next(calls) == 0:
            raise RuntimeError("scan failed")
        return scan(samples, config)

    monkeypatch.setattr(sync_long, "scan", once)
    before = threading.active_count()
    first, _ = _stream((20, 12), seed=4)
    second, wanted = _stream(seed=5)
    decoder = StreamingBurstDecoder(LISTENING)
    decoder.feed(first)
    assert decoder.wait_long(60.0)
    out = [*decoder.feed(first[:0])]
    assert decoder.long_settled == first.size  # nothing before it will come any more
    assert "restarted: RuntimeError: scan failed" in decoder.take_long_rx_error()
    assert decoder.take_long_rx_error() is None
    out += decoder.feed(second)
    assert decoder.wait_long(60.0)
    out += decoder.feed(second[:0])
    counters = decoder.snapshot()
    assert threading.active_count() == before + 1
    decoder.close()
    assert threading.active_count() == before
    assert sorted(map(_contents, out)) == sorted(blocks for _, _, blocks in wanted)
    assert (counters.long_rx, counters.long_rx_errors) == ("on", 1)
    assert counters.long_rx_dropped_samples == first.size


def test_samples_dropped_by_a_slow_detector_are_counted(monkeypatch) -> None:
    release, scan = threading.Event(), sync_long.scan
    monkeypatch.setattr(sync_long, "scan", lambda samples, config: (
        release.wait(60.0), scan(samples, config))[1])
    real = sync_long.LongSyncWorker
    monkeypatch.setattr(sync_long, "LongSyncWorker",
                        lambda config: real(config, max_backlog_samples=30_000))
    decoder = StreamingBurstDecoder(LISTENING)
    for _ in range(10):
        decoder.feed(np.zeros(10_000, np.complex64))
    dropped = decoder.snapshot().long_rx_dropped_samples
    release.set()
    decoder.close()
    assert 50_000 <= dropped <= 70_000 and decoder.snapshot().long_rx == "on"


def test_a_detector_that_keeps_failing_leaves_the_short_bursts(monkeypatch) -> None:
    def broken(samples, config):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(sync_long, "scan", broken)
    stream, sent = _stream()
    decoder = StreamingBurstDecoder(LISTENING)
    out, news = [], []
    for first in range(0, stream.size, 12_000):
        out += decoder.feed(stream[first : first + 12_000])
        decoder.wait_long(60.0)
        news.append(decoder.take_long_rx_error())
    out += decoder.feed(stream[:0])
    said = [text for text in news if text]
    limit = long_stream.MAX_FAILURES_IN_A_ROW
    assert ["restarted" in text for text in said] == [True] * (limit - 1) + [False]
    assert said[-1].startswith("no longer listening") and "scan failed" in said[-1]
    counters = decoder.snapshot()
    assert (counters.long_rx, counters.long_rx_errors) == ("failed", limit)
    assert counters.long_rx_last_error == "RuntimeError: scan failed"
    assert not decoder.wait_long(0.0) and decoder.long_settled is None
    assert [_contents(b) for b in out] == [b for _, rate, b in sent if not 20 <= rate < 24]


def test_the_thread_ends_with_the_decoder() -> None:
    before = threading.active_count()
    decoder = StreamingBurstDecoder()
    assert threading.active_count() == before  # not listening
    decoder = StreamingBurstDecoder(LISTENING)
    decoder.feed(np.zeros(20_000, np.complex64))
    assert threading.active_count() == before + 1
    del decoder
    gc.collect()
    assert threading.active_count() == before


def test_without_the_native_detector_only_the_short_opening_is_heard(monkeypatch) -> None:
    monkeypatch.setitem(native_backend._resolved, "sync_long", None)
    assert "_sync_long_native" in native_backend.long_rx_problem()
    stream, sent = _stream()
    got, _ = _receive(stream, [])
    assert [contents for _, contents, _ in got] == [
        b for _, rate, b in sent if not 20 <= rate < 24]
    monkeypatch.setenv(native_backend.GLOBAL_ENV, "python")  # asked for: runs
    assert native_backend.long_rx_problem() is None


class _Detector:
    """Hands out what a test puts in."""

    dropped_samples = 0

    def __init__(self) -> None:
        self.found, self.settled = [], 0

    def submit(self, samples, start) -> None:
        pass

    def take(self):
        found, self.found = self.found, []
        return found, self.settled

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_candidates_are_judged_in_order_and_dropped_inside_a_decoded_burst(monkeypatch) -> None:
    detector = _Detector()
    stream = LongStream(LISTENING, detector)

    def probe(samples, candidate, settings):
        # A longer header first (a SIG2), then a burst of 9000 samples.
        if samples.size < 3712:
            raise BurstDecodeError("more", required_sample_count=3712)
        return 9000

    monkeypatch.setattr(long_stream, "probe_long_burst", probe)
    data = np.arange(60_000, dtype=np.complex64)
    detector.found = [LongCandidate(20_000, 0.0, 0.5)]
    detector.settled = 15_000  # one before 20 000 may still come
    stream.append(data[:30_000], 0)
    assert stream.take() == []
    detector.found = [LongCandidate(16_000, 0.0, 0.5)]
    detector.settled = 21_000
    (burst,) = stream.take()  # 16 000 to 25 000, which covers the other
    assert (burst.start, burst.candidate.start, burst.header_ok) == (16_000, 0, True)
    np.testing.assert_array_equal(burst.samples, data[16_000:25_000])
    stream.note_burst(31_000, 40_000)  # a short one
    detector.found = [LongCandidate(32_000, 0.0, 0.5), LongCandidate(40_000, 0.0, 0.5)]
    detector.settled = 41_000
    stream.append(data[30_000:48_999], 30_000)
    assert stream.take() == []  # one sample short
    stream.append(data[48_999:], 48_999)
    (burst,) = stream.take()
    np.testing.assert_array_equal(burst.samples, data[40_000:49_000])
    assert stream._chunks[0][0] == 30_000  # what is settled is let go
    stream.close()


def test_samples_that_are_gone_cost_the_candidate(monkeypatch) -> None:
    monkeypatch.setattr(long_stream, "_MAX_HELD_SAMPLES", 20_000)
    detector = _Detector()
    stream = LongStream(LISTENING, detector)
    for start in range(0, 60_000, 10_000):
        stream.append(np.zeros(10_000, np.complex64), start)
        stream.take()
    assert len(stream._chunks) == 2
    detector.found, detector.settled = [LongCandidate(5_000, 0.0, 0.5)], 50_000
    assert stream.take() == [] and stream._waiting == []


def test_the_recorder_hears_of_every_long_burst() -> None:
    told = []
    observer = SimpleNamespace(
        long_burst=lambda *args, **kwargs: told.append((args, kwargs)),
        payload=lambda failure, has_burst: told.append("payload"),
    )
    stream, sent = _stream((23,), snr_db=20.0)
    decoder = StreamingBurstDecoder(LISTENING)
    decoder.burst_observer = observer
    decoder.feed(stream)
    decoder.wait_long(60.0)
    decoder.feed(stream[:0])
    decoder.close()
    ((start, snr, noise, signal), more), after = told
    assert after == "payload" and more["header_ok"]
    assert start == pytest.approx(sent[0][0], abs=1)
    assert snr == pytest.approx(20.0 - 0.9, abs=1.0)
    assert signal / noise * 52 / 64 == pytest.approx(10 ** (snr / 10))
    assert more["peak"] == pytest.approx(np.max(np.abs(stream.view(np.float32))), rel=0.2)
