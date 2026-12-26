"""The new air format without its native modules: what starts, what stops, what still arrives."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import numpy as np
import pytest
from stream_fixtures import MEASUREMENT, profile

from ofdm_link.phy import native_backend
from ofdm_link.phy.mcs_table import mcs_entry
from ofdm_message_link import node_app, node_options, rx_app, tx_app
from ofdm_message_link.burst_events import read_events
from ofdm_message_link.link import MessageReceiver, MessageTransmitter

NEW_FORMAT = "configs/profiles/new_format_tx.yaml"
REBUILD = "python setup.py build_ext --inplace"


class _Started(Exception):
    pass


@pytest.fixture
def no_ldpc(monkeypatch):
    """As if ``_ldpc_native`` had never been built."""

    from ofdm_link import phy

    monkeypatch.setitem(sys.modules, native_backend.LDPC_MODULE, None)
    monkeypatch.delattr(phy, "_ldpc_native", raising=False)


@pytest.fixture
def start(monkeypatch):
    """``start(app, *argv)``: the app's ``main`` until it would start an engine or a window."""

    from ofdm_link.runtime import allocator

    def started(*_args, **_kwargs):
        raise _Started

    monkeypatch.setattr(allocator, "keep_freed_memory", lambda: None)
    monkeypatch.setattr(node_app.options, "apply_cpu_budget", lambda *_: None)
    monkeypatch.setattr(node_app, "run_headless", started)
    for app in (rx_app, tx_app):
        monkeypatch.setattr(app.qt_runtime, "create_application", started)

    def run(app, *argv):
        node = ("--node-id", "1", "--headless") if app is node_app else ()
        app.main([*node, *argv])

    return run


@pytest.fixture
def no_long_detector(monkeypatch):
    monkeypatch.setitem(native_backend._resolved, "sync_long", None)


def _overlays(app, *more: str) -> list[str]:
    default = (node_options.DEFAULT_NODE_OVERLAY if app is node_app
               else node_app.options.DEFAULT_OVERLAY)
    return [word for overlay in (default, *more) for word in ("--overlay", overlay)]


@pytest.mark.parametrize("app", [node_app, rx_app, tx_app])
def test_a_node_that_may_send_the_new_format_does_not_start_without_the_module(
    app, no_ldpc, start
) -> None:
    with pytest.raises(SystemExit) as stopped:
        start(app, *_overlays(app, NEW_FORMAT))
    message = str(stopped.value)
    assert "_ldpc_native" in message and REBUILD in message and "enabled_tx" in message


@pytest.mark.parametrize("app", [node_app, rx_app, tx_app])
def test_a_node_that_only_receives_it_starts_with_a_warning(app, no_ldpc, start, capsys) -> None:
    with pytest.raises(_Started):
        start(app, *_overlays(app))
    said = capsys.readouterr().err
    if app is tx_app:  # neither sends nor receives it
        assert "new-format" not in said
    else:
        assert "WARNING" in said and "_ldpc_native" in said and REBUILD in said


def test_without_the_long_range_detector_a_sender_stops_and_a_receiver_warns(
    no_long_detector, start, capsys, tmp_path
) -> None:
    with pytest.raises(SystemExit, match="_sync_long_native.*build_ext"):
        start(node_app, *_overlays(node_app, NEW_FORMAT))
    with pytest.raises(_Started):
        start(node_app, *_overlays(node_app))
    said = capsys.readouterr().err
    assert "LDPC module loaded" in said  # the rest of the format is there
    assert "WARNING" in said and "_sync_long_native" in said and "MCS 20-23" in said
    # Not listening for it: nothing to miss.
    deaf = tmp_path / "deaf.yaml"
    deaf.write_text("phy: {v6: {long_rx: false}}\n")
    for overlays in ((str(deaf),), (NEW_FORMAT, str(deaf))):
        with pytest.raises(_Started):
            start(node_app, *_overlays(node_app, *overlays))
        assert "WARNING" not in capsys.readouterr().err


def test_an_old_transmit_module_stops_the_start_unless_python_transmits(
    monkeypatch, start, capsys
) -> None:
    from ofdm_link.phy import _tx_native

    old = SimpleNamespace(__file__="/old/_tx_native.so", gather=_tx_native.gather,
                          map_bits=_tx_native.map_bits, modulate=_tx_native.modulate)
    monkeypatch.setitem(native_backend._resolved, "tx", old)
    with pytest.raises(SystemExit, match="/old/_tx_native.so.*modulate_payload.*build_ext"):
        start(node_app, *_overlays(node_app, NEW_FORMAT))
    # Receiving needs nothing of it, and the Python transmitter neither.
    with pytest.raises(_Started):
        start(node_app, *_overlays(node_app))
    monkeypatch.setitem(native_backend._resolved, "tx", None)
    with pytest.raises(_Started):
        start(node_app, *_overlays(node_app, NEW_FORMAT))
    assert "WARNING" not in capsys.readouterr().err


def _loaded() -> str:
    from ofdm_link.phy import _ldpc_native

    return _ldpc_native.__file__


def test_the_start_says_where_the_module_came_from(start, capsys) -> None:
    with pytest.raises(_Started):
        start(node_app, *_overlays(node_app, NEW_FORMAT))
    assert f"[new-format] LDPC module loaded from {_loaded()}\n" in capsys.readouterr().err


@pytest.mark.parametrize("missing", [False, True])
def test_the_events_start_line_has_the_module(tmp_path, request, missing) -> None:
    expected = None if missing else _loaded()
    if missing:
        request.getfixturevalue("no_ldpc")
    path = tmp_path / "events.jsonl"
    args = node_options.parse_args(["--node-id", "1", "--headless", "--events", str(path)])
    setup = node_options.resolve_node(args)
    spec = node_app.build_spec(args, setup)
    node_app.open_events(args, setup, spec, node_app.udp_factory(args, setup)).stop()
    (line,) = read_events(str(path), kinds=["start"])
    assert line["ldpc_module"] == expected


def test_one_worker_goes_on_with_the_old_format_when_the_module_is_missing(request) -> None:
    v6 = profile(MEASUREMENT, NEW_FORMAT)
    transmitter = MessageTransmitter(v6)
    rng = np.random.default_rng(1)
    parts, sent = [np.zeros(2000)], []
    new = (5, 6, 12)
    for number in range(20):
        transmitter.select_mcs_entry(mcs_entry(33 if number in new else 12))
        data = rng.bytes(300)
        if number not in new:
            sent.append(data)
        parts += [transmitter.encode_message(data)[0].samples, np.zeros(3000)]
    samples = 0.15 * np.concatenate(parts)
    samples = samples + 0.003 * (rng.normal(size=(samples.size, 2)) @ [1, 1j])
    request.getfixturevalue("no_ldpc")
    receiver = MessageReceiver(profile(MEASUREMENT), decode_workers=1)
    received = []
    for start in range(0, samples.size, 8192):
        received += receiver.feed(samples[start : start + 8192].astype(np.complex64))
    received += receiver.flush(10.0)
    counters = receiver.decoder_snapshot()
    receiver.close()
    assert [message.message.payload for message in received] == sent
    assert (counters.detected_burst_candidates, counters.bursts_v6) == (20, 0)
