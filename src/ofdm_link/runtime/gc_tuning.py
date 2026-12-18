"""Keep the cyclic garbage collector out of a long-running process's way.

After start-up, a process holds every module, configuration and table it will
ever need, hundreds of thousands of objects that live until it exits.  The
collector's full pass walks all of them while every thread of the process
waits for the GIL; :func:`settle_after_startup` collects once, then moves
them to the permanent generation (:func:`gc.freeze`), where no later pass
looks.  The raised thresholds make the passes over the objects made later
rarer: those die by reference count in this code, so a pass finds almost
nothing to free (W2, 2026-12-18: 300 s at 1,500 datagrams/s, see
``ENGINE_GC_THRESHOLD``).
"""

from __future__ import annotations

import gc

# (gen0 allocations, gen0 passes per gen1 pass, gen1 passes per gen2 pass);
# Python's default is (2000, 10, 10).
ENGINE_GC_THRESHOLD = (50_000, 20, 100)


def settle_after_startup(threshold: tuple[int, int, int] = ENGINE_GC_THRESHOLD) -> int:
    """Collect, freeze what exists now and set ``threshold``; returns the objects frozen."""

    gc.collect()
    gc.freeze()
    gc.set_threshold(*threshold)
    return gc.get_freeze_count()


__all__ = ["ENGINE_GC_THRESHOLD", "settle_after_startup"]
