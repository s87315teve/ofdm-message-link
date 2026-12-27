"""Keep the cyclic garbage collector out of a long-running process's way.

After start-up, a process holds every module, configuration and table it will
ever need, hundreds of thousands of objects that live until it exits.  The
collector's full pass walks all of them while every thread of the process
waits for the GIL; :func:`settle_after_startup` collects once, then moves
them to the permanent generation (:func:`gc.freeze`), where no later pass
looks.

The objects made later are collected in small pieces.  Most die by reference
count, but GNU Radio's Python blocks leave 11 objects in a cycle at every
``work()`` call (``pointer_to_ndarray`` makes a class each time), about 50,000
a second on the B210 link.  A pass every 50,000 objects (until 2026-12-27)
stopped every thread for 9-17 ms about once a second, longer than a 5 ms TX
lead; every 2,000 the same work comes in pieces of about 1 ms.
"""

from __future__ import annotations

import gc

# (gen0 allocations, gen0 passes per gen1 pass, gen1 passes per gen2 pass);
# Python's default is (2000, 10, 10).  The last number grew as the first shrank
# from (50_000, 20, 100), so that full passes stay rare: very roughly one an
# hour before and after (estimated from 180 s of gen1 passes, without a radio).
ENGINE_GC_THRESHOLD = (2_000, 20, 2_500)


def settle_after_startup(threshold: tuple[int, int, int] = ENGINE_GC_THRESHOLD) -> int:
    """Collect, freeze what exists now and set ``threshold``; returns the objects frozen."""

    gc.collect()
    gc.freeze()
    gc.set_threshold(*threshold)
    return gc.get_freeze_count()


__all__ = ["ENGINE_GC_THRESHOLD", "settle_after_startup"]
