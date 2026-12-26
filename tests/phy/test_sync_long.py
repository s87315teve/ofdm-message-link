"""Long-preamble detector: waveform, both backends against the simulation, chunks, gaps, thread."""

from __future__ import annotations

import threading

import numpy as np
import pytest
from long_reference import LONG, T2, long_candidates, long_metrics

from ofdm_link.phy import native_backend, sync_long
from ofdm_link.phy.burst_v5 import encode_burst_v5
from ofdm_link.phy.burst_v6 import encode_burst_v6
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_link.phy.sync import acquire_all
from ofdm_link.phy.sync_long import (
    HOP_OFFSETS,
    LONG_PREAMBLE_SAMPLES,
    LongSync,
    LongSyncConfig,
    LongSyncWorker,
    long_preamble,
    start_long_sync,
)
from ofdm_link.phy.sync_v5 import V5SyncConfig

OCCUPIED = 52 / 64  # signal power per sample
CFO_23K = 23e3 / 156.25e3  # in subcarrier spacings
MULTIPATH = np.array([0.8, 0.0, 0.45j, -0.3, 0.0, 0.2])


@pytest.fixture(params=["native", "python"])
def backend(request, monkeypatch):
    if request.param == "native":
        pytest.importorskip("ofdm_link.phy._sync_long_native")
    monkeypatch.setenv(native_backend.GLOBAL_ENV, request.param)
    native_backend.reset()
    yield request.param
    native_backend.reset()


def _noise(size: int, snr_db: float, rng) -> np.ndarray:
    scale = np.sqrt(OCCUPIED / 10 ** (snr_db / 10) / 2)
    return scale * (rng.standard_normal(size) + 1j * rng.standard_normal(size))


def _stream(starts, snr_db, *, seed=0, cfo=CFO_23K, taps=(1.0,), size=None, tail=1500):
    """Openings (preamble and random header-like samples) at ``starts``, in noise."""

    rng = np.random.default_rng(seed)
    size = starts[-1] + 2272 + tail if size is None else size
    x = np.zeros(size, complex)
    for start in starts:
        rest = np.sqrt(OCCUPIED / 2) * (rng.standard_normal(1440) + 1j * rng.standard_normal(1440))
        sent = np.convolve(np.concatenate((LONG, rest)), taps)
        x[start : start + sent.size] += sent * np.exp(2j * np.pi * rng.random())
    x *= np.exp(2j * np.pi * cfo / 64 * np.arange(size))
    return (0.1 * (x + _noise(size, snr_db, rng))).astype(np.complex64)


def _all(stream, chunk=None, **options):
    sync = LongSync(**options)
    chunk = stream.size if chunk is None else chunk
    found = [c for i in range(0, stream.size, chunk) for c in sync.feed(stream[i : i + chunk])]
    return found + sync.flush()


def test_the_preamble_is_the_simulated_one() -> None:
    preamble = long_preamble()
    np.testing.assert_allclose(preamble, LONG, atol=1e-6)
    assert preamble.size == LONG_PREAMBLE_SAMPLES == 832
    assert np.mean(np.abs(preamble) ** 2) == pytest.approx(OCCUPIED, rel=1e-6)


@pytest.mark.parametrize("snr_db", [-9.0, -6.0, 0.0, 15.0, 40.0])
@pytest.mark.parametrize("taps", [(1.0,), MULTIPATH], ids=["flat", "multipath"])
def test_metrics_match_the_simulation(backend, snr_db, taps) -> None:
    stream = _stream([700, 5000, 12345], snr_db, seed=int(snr_db) + 50, taps=taps)
    at, value, turn = long_metrics(stream)
    good = value >= T2
    expected = {int(a): (v, t) for a, v, t in zip(at[good], value[good], turn[good], strict=True)}
    result = sync_long.scan(stream, LongSyncConfig())
    got = {hit.start: (hit.metric, hit.cfo) for hit in result.hits}
    # An offset exactly on a threshold may fall on either side.  The native stage 2 also stops
    # after 32 offsets of 512, which a loud burst exceeds: never at the largest of a preamble.
    for start in set(expected) ^ set(got):
        metric = (expected.get(start) or got.get(start))[0]
        capped = backend == "native" and snr_db > 0.0 and any(
            abs(start - other) < LONG_PREAMBLE_SAMPLES and value[0] > metric
            for other, value in got.items()
        )
        assert capped or metric == pytest.approx(T2, rel=2e-4), start
    for start in set(expected) & set(got):
        assert got[start][0] == pytest.approx(expected[start][0], rel=2e-4)
        assert got[start][1] == pytest.approx(expected[start][1], abs=2e-5)
    assert result.first_stage == pytest.approx(at.size, abs=2)
    if snr_db <= 0.0 and np.any(~good):
        assert result.rejected == pytest.approx(np.max(value[~good]), rel=2e-3)


@pytest.mark.parametrize("snr_db", [-7.0, 0.0, 30.0])
@pytest.mark.parametrize("cfo", [-CFO_23K, 0.0, CFO_23K])
def test_one_candidate_per_burst_as_in_the_simulation(backend, snr_db, cfo) -> None:
    starts = [900, 4100, 10_000, 26_000]
    stream = _stream(starts, snr_db, cfo=cfo, seed=3)
    found = _all(stream)
    simulated = long_candidates(*long_metrics(stream))
    assert [c.start for c in found] == [start for start, _ in simulated]
    assert [c.start for c in found] == pytest.approx(starts, abs=1)
    for candidate in found:
        assert candidate.cfo == pytest.approx(cfo, abs=0.02)
        assert candidate.kind == "long" and candidate.metric >= T2


def test_every_chunking_gives_the_same(backend) -> None:
    stream = _stream([900, 4100, 10_000, 26_000], -5.0, seed=4, taps=MULTIPATH)
    whole = _all(stream)
    assert len(whole) == 4
    for chunk in (333, 8192, 9043, 20_000):
        assert _all(stream, chunk) == whole


def test_a_preamble_across_the_border_of_two_scans_is_found_once() -> None:
    for start in range(HOP_OFFSETS - 1000, HOP_OFFSETS + 200, 75):
        stream = _stream([start], 10.0, seed=start, tail=12_000)
        found = _all(stream, 4096)
        assert [c.start for c in found] == pytest.approx([start], abs=1)


def test_nothing_settled_is_taken_back() -> None:
    """The owner of a stream may act on everything before ``settled``."""

    starts = [900, 4100, 10_000, 26_000, 29_000]
    stream = _stream(starts, -5.0, seed=5)
    sync = LongSync()
    settled, found = 0, []
    for i in range(0, stream.size, 1000):
        new = sync.feed(stream[i : i + 1000])
        assert all(candidate.start >= settled for candidate in new)
        assert sync.settled >= settled
        settled = sync.settled
        assert min(i + 1000, stream.size) - settled <= HOP_OFFSETS + 3 * LONG_PREAMBLE_SAMPLES
        found += new
    found += sync.flush()
    assert sync.settled == stream.size
    assert [c.start for c in found] == pytest.approx(starts, abs=1)


def test_missing_samples_cost_only_the_preamble_they_cut() -> None:
    stream = _stream([2000, 6000, 12_000], 10.0, seed=6, tail=9000)
    sync = LongSync()
    # The gap begins right after the first opening, and in the middle of the second preamble.
    found = sync.feed(stream[:2832], 0)
    found += sync.feed(stream[4000:6400], 4000)
    found += sync.feed(stream[6500:], 6500)
    found += sync.flush()
    # What is left of the second preamble may look like one somewhere else, not at its start.
    starts = [c.start for c in found]
    assert min(starts) == pytest.approx(2000, abs=1)
    assert max(starts) == pytest.approx(12_000, abs=1)
    assert not any(abs(start - 6000) <= 16 for start in starts)
    assert sync.gaps == 2
    # A cut without missing offsets: what follows is not joined to what came before.
    begin = sync.settled
    found = sync.feed(stream[2000:2400]) + sync.flush()
    found += sync.feed(stream[2400:4000]) + sync.flush()
    assert not any(abs(c.start - begin) <= 16 for c in found)


def test_the_other_formats_are_not_long_preambles(backend) -> None:
    rng = np.random.default_rng(7)
    parts = [np.zeros(500)]
    for index, mcs in enumerate((8, 10, 12, 15, 17, 24, 33, 46)):
        entry = mcs_entry(mcs)
        if entry.family == "v5":
            burst = encode_burst_v5(rng.bytes(900), entry, scrambler_seed=index + 1)
        else:
            burst = encode_burst_v6(
                [rng.bytes(900)], entry, scrambler_seed=index + 1, burst_id=index
            )
        parts += [burst.samples, np.zeros(700)]
    sent = np.concatenate(parts)
    turned = sent * np.exp(2j * np.pi * CFO_23K / 64 * np.arange(sent.size))
    for snr_db in (3.0, 25.0):
        stream = (0.1 * (turned + _noise(sent.size, snr_db, rng))).astype(np.complex64)
        assert _all(stream) == []


def test_noise_tones_and_zeros_are_not_long_preambles(backend) -> None:
    rng = np.random.default_rng(8)
    noise = _noise(60_000, 0.0, rng)
    assert _all(noise.astype(np.complex64)) == []
    for frequency in (0.0, 0.031, -0.172, 0.29):
        tone = 10 * np.exp(2j * np.pi * frequency * np.arange(noise.size))
        assert _all((tone + noise).astype(np.complex64)) == []
    assert _all(np.zeros(30_000, np.complex64)) == []


def test_exact_zeros_around_a_loud_burst_give_no_candidate(backend) -> None:
    stream = np.zeros(40_000, np.complex64)
    stream[15_000 : 15_000 + 832] = long_preamble()
    (found,) = _all(stream)
    assert found.start == 15_000 and found.metric == pytest.approx(1.0, abs=1e-3)


def test_the_short_detector_does_not_take_a_long_opening() -> None:
    stream = _stream([900, 5000, 9000], 25.0, seed=9)
    assert not acquire_all(stream, None, V5SyncConfig())


def test_the_thread_finds_what_the_plain_detector_finds() -> None:
    starts = [900, 4100, 10_000, 26_000]
    stream = _stream(starts, 0.0, seed=10)
    worker = LongSyncWorker()
    try:
        for i in range(0, stream.size, 3000):
            worker.submit(stream[i : i + 3000], i)
        worker.flush()
        assert worker.wait_settled(stream.size, timeout=60.0)
        found, settled = worker.take()
        assert found == _all(stream) and settled == stream.size
        assert worker.take() == ([], stream.size)
    finally:
        worker.close()


def test_a_detector_that_falls_behind_drops_the_oldest_samples(monkeypatch) -> None:
    release, scan = threading.Event(), sync_long.scan

    def slow(samples, config):
        assert release.wait(60.0)
        return scan(samples, config)

    monkeypatch.setattr(sync_long, "scan", slow)
    stream = _stream([95_000], 10.0, seed=11, size=100_000)
    worker = LongSyncWorker(max_backlog_samples=30_000)
    try:
        for i in range(0, stream.size, 10_000):
            worker.submit(stream[i : i + 10_000], i)
        worker.flush()
        assert worker.dropped_samples >= 50_000
        release.set()
        assert worker.wait_settled(stream.size, timeout=60.0)
        assert [c.start for c in worker.take()[0]] == pytest.approx([95_000], abs=1)
    finally:
        release.set()
        worker.close()


def test_the_owner_gets_the_error_of_the_thread(monkeypatch) -> None:
    def broken(samples, config):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(sync_long, "scan", broken)
    worker = LongSyncWorker()
    try:
        worker.submit(np.zeros(20_000, np.complex64), 0)
        assert worker.wait_settled(20_000, timeout=60.0)
        with pytest.raises(RuntimeError, match="scan failed"):
            worker.take()
    finally:
        worker.close()


def test_switched_off_there_is_no_thread() -> None:
    before = threading.active_count()
    assert start_long_sync(False) is None
    assert threading.active_count() == before
    worker = start_long_sync(True)
    assert threading.active_count() == before + 1
    worker.close()
    assert threading.active_count() == before
