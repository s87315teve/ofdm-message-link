"""Small bursts decoded on the receive thread while the pool is idle: what the workers deliver.

``inline_decode_max_samples`` lets ``SegmentDecodePool`` decode a short segment on its
owner when nothing is in flight.  Whatever it decides, the messages, their order, every
counter, the decode errors and the ``--events`` records must be those of the workers
alone: a stream of mixed sizes (small, large, fragmented), noisy bursts that fail, and a
worker that raises on one MCS, fed in chunks with a flush every other chunk so both
paths are taken.
"""

from __future__ import annotations

import dataclasses
import functools

import numpy as np
import pytest
from stream_fixtures import MEASUREMENT, profile, v5_stream

from ofdm_link.phy.streaming import BurstSegment
from ofdm_link.runtime.segment_decode_pool import SegmentDecodePool, failed_result
from ofdm_message_link.burst_events import BurstEventRecorder
from ofdm_message_link.link import MessageReceiver, burst_quality

_BAD_MCS = 12


def _annotate_or_raise(bad_mcs: int, burst):
    """Inline or in a worker, after the payload decoded: raise for one MCS."""

    if burst.mcs_index == bad_mcs:
        raise ValueError("injected decode failure")
    return burst_quality(burst)


def _mixed_stream(link):
    parts = []
    for seed, size, snr in ((3, 60, 18.0), (4, 1400, 18.0), (5, 120, 18.0), (6, 2500, 18.0),
                            (7, 90, 7.0), (8, 700, 7.0), (9, 80, 18.0)):
        stream, _ = v5_stream(link, seed=seed, bursts=6, payload_bytes=size, snr_db=snr,
                              mcs_indices=(8, 12, 16))
        parts.append(stream)
    return np.concatenate(parts)


def _run(link, stream, *, inline: int, annotate=None, chunk: int = 4096):
    receiver = MessageReceiver(link, decode_workers=2, inline_decode_max_samples=inline)
    if annotate is not None:
        receiver._pool.close()
        receiver._pool = SegmentDecodePool(link.config, workers=2, annotate=annotate,
                                           inline_max_samples=inline)
    recorder = BurstEventRecorder(link.sample_rate)
    receiver.enable_burst_events(recorder)
    delivered = []
    try:
        for index, start in enumerate(range(0, stream.size, chunk)):
            delivered.extend(receiver.feed(stream[start : start + chunk]))
            if index % 2:
                delivered.extend(receiver.flush(120.0))
        delivered.extend(receiver.flush(120.0))
        recorder.flush()
        events, _ = recorder.drain()
        pool = receiver.decode_pool_snapshot()
        outcome = {
            "messages": [(m.message.payload, m.sequence, m.mcs_index, m.evm, m.effective_snr_db)
                         for m in delivered],
            "stats": receiver.stats,
            "decoder": receiver.decoder_snapshot(),
            "reports": [dataclasses.replace(r, t_s=0.0) for r in receiver.drain_burst_reports()],
            "errors": receiver.drain_decode_errors(),
            # every field but the host clocks of when it was seen
            "events": [event._replace(mono=0.0, wall=0.0) for event in events],
            "pool": (pool.submitted, pool.completed, pool.in_flight, pool.worker_errors),
        }
    finally:
        receiver.close()
    return outcome, pool.inline_decoded


@pytest.mark.parametrize("annotate", [None, functools.partial(_annotate_or_raise, _BAD_MCS)],
                         ids=["plain", "worker-raises"])
def test_inline_decoding_changes_nothing_but_where(annotate):
    link = profile(MEASUREMENT)
    stream = _mixed_stream(link)
    pool_only, none = _run(link, stream, inline=0, annotate=annotate)
    assert none == 0
    assert pool_only["messages"] and pool_only["decoder"].payload_decode_failure > 0
    if annotate is not None:
        assert pool_only["errors"]
    sizes = []
    for threshold in (6000, 10**9):
        inline, count = _run(link, stream, inline=threshold, annotate=annotate)
        assert inline == pool_only
        sizes.append(count)
    total = pool_only["pool"][0]
    # A threshold between the burst sizes takes some bursts inline, not all; no limit takes more.
    assert 0 < sizes[0] < total and sizes[0] <= sizes[1] <= total


def test_nothing_inline_while_a_burst_is_with_the_workers():
    link = profile(MEASUREMENT)
    stream, _ = v5_stream(link, seed=11, bursts=4, payload_bytes=80, mcs_indices=(16,))
    receiver = MessageReceiver(link, decode_workers=2)
    try:
        segments = [s for start in range(0, stream.size, 4096)
                    for s in receiver._decoder.feed_segments(stream[start : start + 4096])]
    finally:
        receiver.close()
    assert len(segments) == 4 and all(isinstance(s, BurstSegment) for s in segments)
    pool = SegmentDecodePool(link.config, workers=2, annotate=burst_quality,
                             inline_max_samples=10**9, max_batch=1)
    try:
        big = BurstSegment(np.concatenate([segments[0].samples] * 50), segments[0].acquisition,
                           segments[0].stream_offset)
        pool._inline_max_samples = segments[0].samples.size      # the big one goes to a worker
        first = pool.submit_many([big, *segments[1:]])
        while pool.snapshot().in_flight:
            first += pool.drain(120.0)
        # Behind the one in flight, the small ones went to the workers too.
        assert pool.snapshot().inline_decoded == 0 and len(first) == 4
        # Idle: the first of a call here, the rest of it (an owner behind) to the workers.
        second = pool.submit_many(segments[1:]) + pool.drain(120.0)
        assert pool.snapshot().inline_decoded == 1 and len(second) == 3
        # One call per segment, the pool idle each time: all here.
        third = [r for s in segments[1:] for r in pool.submit_many([s])]
        assert pool.snapshot().inline_decoded == 4 and pool.snapshot().in_flight == 0
        bodies = [r.burst.body for r in first[1:]]
        assert [r.burst.body for r in second] == bodies == [r.burst.body for r in third]
    finally:
        pool.close()


def test_an_inline_decode_that_raises_is_a_worker_error(monkeypatch):
    link = profile(MEASUREMENT)
    stream, _ = v5_stream(link, seed=13, bursts=2, payload_bytes=80, mcs_indices=(16,))
    receiver = MessageReceiver(link, decode_workers=2, inline_decode_max_samples=10**9)
    try:
        from ofdm_link.runtime import segment_decode_pool

        def boom(*_args, **_kwargs):
            raise RuntimeError("inline boom")

        monkeypatch.setattr(segment_decode_pool, "decode_segment", boom)
        # The workers' own copy of the module is not patched: only the inline decodes raise.
        delivered = receiver.feed(stream) + receiver.flush(60.0)
        pool = receiver.decode_pool_snapshot()
        counts = receiver.decoder_snapshot()
        errors = receiver.drain_decode_errors()
    finally:
        receiver.close()
    # Both bursts in one feed: the first here (raises), the second to a worker.
    assert len(delivered) == 1
    assert pool.inline_decoded == pool.worker_errors == 1
    assert pool.submitted == pool.completed == 2
    assert counts.payload_decode_attempts == 2 and counts.unclassified_decode_failures == 1
    assert errors == (failed_result(RuntimeError("inline boom")).error,)


def test_the_threshold_is_checked():
    link = profile(MEASUREMENT)
    with pytest.raises(ValueError):
        SegmentDecodePool(link.config, workers=2, inline_max_samples=-1)


def test_the_node_option_reaches_the_receiver():
    from ofdm_message_link import node_app, node_options

    base = ["--node-id", "1", "--transport", "udp", "--headless"]
    args = node_options.parse_args(base)
    assert args.rx_inline_decode_samples == node_options.DEFAULT_RX_INLINE_DECODE_SAMPLES > 0
    spec = node_app.build_spec(args, node_options.resolve_node(args))
    assert spec.rx_inline_decode_samples == node_options.DEFAULT_RX_INLINE_DECODE_SAMPLES
    off = node_options.parse_args([*base, "--rx-inline-decode-samples", "0"])
    assert off.rx_inline_decode_samples == 0
    with pytest.raises(SystemExit):
        node_options.parse_args([*base, "--rx-inline-decode-samples", "-1"])
