"""The engine's collector settings after start-up (ofdm_link.runtime.gc_tuning)."""

from __future__ import annotations

import gc

from ofdm_link.runtime.gc_tuning import ENGINE_GC_THRESHOLD, settle_after_startup


def test_settle_freezes_what_exists_and_sets_the_threshold():
    before = gc.get_threshold()
    keep = [[index] for index in range(1000)]  # long-lived containers made before the call
    try:
        frozen = settle_after_startup()
        assert frozen == gc.get_freeze_count() >= len(keep)
        assert gc.get_threshold() == ENGINE_GC_THRESHOLD
        # A full pass no longer visits them: what is left to collect is what came after.
        assert gc.collect() == 0
    finally:
        gc.unfreeze()
        gc.set_threshold(*before)
