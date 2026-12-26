"""Link adaptation over a table that mixes the old and the new format."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from la_fakes import TABLE, context, report

from ofdm_link.phy.mcs_table import mcs_entry, tx_entries
from ofdm_message_link.control import decode_feedback, encode_feedback
from ofdm_message_link.la.api import BurstReport, ReporterContext, RxHealth
from ofdm_message_link.la.controller import LinkController
from ofdm_message_link.la.fixed import FixedMcs
from ofdm_message_link.la.olla import OllaLinkAdaptation
from ofdm_message_link.la.reporter import DefaultReporter
from ofdm_message_link.la.thresholds import build_ladder

# Invented thresholds, 1.5 dB under the old entry of about the same rate.
MIXED = {**TABLE, 24: 3.0, 27: 4.6, 33: 9.0, 36: 11.6, 39: 13.0, 42: 16.5, 44: 19.0, 46: 21.5}
HEALTH = RxHealth(0, 0, 0, clipping_seen=False, decode_backlog=False)


def _ladder(table=MIXED):
    return build_ladder(table, tx_entries(v6_tx=True))


def _context(**changes):
    return replace(context(thresholds=MIXED, ladder=_ladder()), v6_tx=True, **changes)


def test_the_ladder_is_ordered_by_bits_per_symbol_not_by_number() -> None:
    ladder = _ladder()
    rates = [entry.spectral_efficiency for entry in ladder]
    assert rates == sorted(set(rates))
    thresholds = [MIXED[entry.index] for entry in ladder]
    assert thresholds == sorted(thresholds)
    # MCS 24 carries less per symbol than MCS 8 although its number is higher.
    assert ladder[0].index == 24
    assert mcs_entry(24).spectral_efficiency < mcs_entry(8).spectral_efficiency
    # Without a threshold for them no new entry is ever sent.
    assert all(entry.index < 20 for entry in _ladder(TABLE))


def _settle(la, snr, *, start=0.0, seq=0, seconds=3.0, **fields):
    t, ok = start, seq * 10
    for step in range(int(seconds / 0.02)):
        t = start + 0.02 * step
        seq, ok = seq + 1, ok + 10
        la.on_feedback(report(seq, t, snr=snr, ok=ok, **fields))
        index = la.decide(t).mcs_index
    return index, t, seq


def test_the_fastest_entry_that_the_snr_allows_wins_whatever_its_format() -> None:
    for snr, best in ((4.0, 24), (11.0, 33), (30.0, 46)):
        la = OllaLinkAdaptation(_context(), outer_loop=False)
        assert _settle(la, snr)[0] == best
        allowed = [e for e in _ladder() if MIXED[e.index] + 1.0 <= snr] or _ladder()[:1]
        assert best == max(allowed, key=lambda e: e.spectral_efficiency).index


def test_the_snr_over_the_whole_burst_counts() -> None:
    la = OllaLinkAdaptation(_context(), outer_loop=False)
    index, *_ = _settle(la, 30.0, sinr_median_db=11.0, sinr_p10_db=10.0, clipped_share=0.0)
    assert index == 33


def test_a_link_that_always_clips_climbs_to_what_the_whole_burst_allows() -> None:
    for share in (0.1, 1.0):
        la = OllaLinkAdaptation(_context(initial_mcs_index=24))
        index, *_ = _settle(la, 30.0, sinr_median_db=18.0, sinr_p10_db=17.0, clipped_share=share)
        unclipped = OllaLinkAdaptation(_context(initial_mcs_index=24))
        assert index == _settle(unclipped, 18.0)[0] > 39


def test_a_dead_link_falls_to_the_slowest_entry() -> None:
    la = OllaLinkAdaptation(_context(initial_mcs_index=46))
    for t in np.arange(0.0, 12.0, 0.1):
        index = la.decide(float(t)).mcs_index
    assert index == 24


def _controller(**options):
    ladder = _ladder()
    return LinkController(
        node_id=1, peer_id=2, la=FixedMcs(_context()),
        reporter=DefaultReporter(ReporterContext(1, 2)), ladder=ladder,
        control_entry=mcs_entry(24), clock=lambda: 0.0, **options,
    )


@pytest.mark.parametrize(
    ("robust_mcs", "robust"), [(8, {8, 9, *range(20, 25), 27}), (24, {8, 9, *range(20, 25), 27})]
)
def test_robust_means_few_bits_per_symbol(robust_mcs, robust) -> None:
    controller = _controller(robust_mcs=robust_mcs, v6_tx=True)
    found = {e.index for e in tx_entries(v6_tx=True) if controller._is_robust(e)}
    assert found == robust


def test_the_operator_may_pick_new_entries_only_when_they_can_be_sent() -> None:
    controller = _controller(v6_tx=True)
    controller.set_fixed(mcs_entry(33))
    assert controller.entry_for_next_burst(0.0).index == 33
    controller.set_fixed(mcs_entry(20))
    assert controller.entry_for_next_burst(0.0).index == 20
    with pytest.raises(ValueError, match="phy.v6.enabled_tx"):
        _controller().set_fixed(mcs_entry(33))
    with pytest.raises(ValueError, match="phy.v6.enabled_tx"):
        FixedMcs(context(), 33)


def test_the_report_summarises_new_bursts_and_is_unchanged_without_them() -> None:
    reporter = DefaultReporter(ReporterContext(1, 2), session_id=1)

    def burst(sinr, clipped, first=10):
        return BurstReport(0.0, first, 33, 20.0, 1, 0, True, sinr, clipped)

    reporter.on_burst(BurstReport(0.0, 1, 12, 20.0, 1, 0, True))
    plain = reporter.build(0.1)
    assert plain.sinr_median_db is None and plain.clipped_share is None
    assert decode_feedback(encode_feedback(plain)).extras == ()

    for sinr, clipped in ((10.0, False), (12.0, True), (14.0, False)):
        reporter.on_burst(burst(sinr, clipped))
    reporter.on_burst(BurstReport(0.0, None, 33, 5.0, 0, 0, False, 4.0, False))
    sent = reporter.build(0.2)
    got = decode_feedback(encode_feedback(sent))
    assert got.sinr_median_db == pytest.approx(11.0)
    assert got.sinr_p10_db == pytest.approx(5.8)
    assert got.clipped_share == pytest.approx(0.25)
    assert [entry.first_sequence for entry in got.bursts] == [10, 10, 10]
    assert reporter.build(0.3).sinr_median_db is None

    # A custom reporter that fills the body keeps its TLVs; the summary gives way.
    full = replace(sent, bursts=(), extras=((0x80, bytes(255 - 36 - 6 - 2)),))
    got = decode_feedback(encode_feedback(full))
    assert got.extras == full.extras and got.sinr_median_db is None
