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
        assert gc.get_threshold() == ENGINE_GC_THRESHOLD == (2_000, 20, 2_500)
        # A full pass no longer visits them: what is left to collect is what came after.
        assert gc.collect() == 0
    finally:
        gc.unfreeze()
        gc.set_threshold(*before)


def test_cyclic_garbage_is_collected_in_small_pieces():
    """What GNU Radio's blocks leave behind: each pass stops every thread, so it must stay short."""

    before = gc.get_threshold()
    passes = []

    def watch(phase, info):
        if phase == "stop":
            passes.append((info["generation"], info["collected"]))

    try:
        settle_after_startup()
        gc.callbacks.append(watch)
        for _ in range(100_000):
            cycle = []
            cycle.append(cycle)
        gc.callbacks.remove(watch)
        assert sum(collected for _, collected in passes) > 90_000
        assert max(collected for _, collected in passes) < 5_000
        assert all(generation < 2 for generation, _ in passes)  # full passes stay rare
    finally:
        if watch in gc.callbacks:
            gc.callbacks.remove(watch)
        gc.unfreeze()
        gc.set_threshold(*before)


def test_the_node_engine_settles_after_start_up_and_before_serving(monkeypatch):
    """node_engine._node_main calls settle_after_startup once, after building
    everything long-lived and before it serves."""

    import queue

    from ofdm_link.runtime import cpu_budget
    from ofdm_message_link import node_app, node_engine

    started = {}

    def keep_pools(cores):  # this test process's thread pools stay as they are
        resolved = cpu_budget.resolve_cpu_cores(cores)
        return cpu_budget.CpuBudget(cores=resolved, numeric_threads=resolved,
                                    bounded_libraries=())

    monkeypatch.setattr(cpu_budget, "apply_cpu_budget", keep_pools)

    class _Reached(Exception):
        pass

    def process_worker(profile, spec, listener, **kwargs):
        started.update(profile=profile, spec=spec, **kwargs)
        raise _Reached

    monkeypatch.setattr(node_app, "ProcessNodeWorker", process_worker)
    try:
        node_app.main(["--node-id", "1", "--headless", "--ingress-port", "0",
                       "--udp-listen-port", "0", "--control-port", "0"])
    except _Reached:
        pass
    order = []
    monkeypatch.setattr(node_engine, "settle_after_startup", lambda: order.append("settle"))
    monkeypatch.setattr(node_engine, "_serve", lambda *a, **k: order.append("serve"))
    monkeypatch.setattr(node_engine, "_bound_numeric_threads", lambda cores: None)
    node_engine._node_main(started["profile"], started["spec"], 15, 1, started["aggregation"],
                           1, queue.Queue(), queue.Queue(), queue.Queue())
    assert order == ["settle", "serve"]
