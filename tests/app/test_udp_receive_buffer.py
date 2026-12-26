"""The receive buffer of the UDP sample transport, and what two_nodes_udp.py makes of it."""

from __future__ import annotations

import importlib
import socket
from pathlib import Path

import pytest

from ofdm_message_link.node_engine import UdpDuplexFactory

EXPERIMENT = Path(__file__).resolve().parents[2] / "experiments/v6_link"


def _granted(wanted: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, wanted)
        return probe.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)


@pytest.mark.parametrize(("wanted", "asked"), [(None, 1 << 21), (100_000, 100_000)])
def test_the_factory_sets_the_buffer_and_leaves_the_default_alone(wanted, asked) -> None:
    factory = UdpDuplexFactory(host="127.0.0.1", tx_port=9, rx_port=0,
                               receive_buffer_bytes=wanted)
    source = factory().source
    source.start()
    try:
        got = source._socket.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    finally:
        source.stop()
    assert got == _granted(asked)


def test_a_small_buffer_means_fewer_packets_on_their_way(monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(EXPERIMENT))
    two_nodes = importlib.import_module("two_nodes_udp")
    assert two_nodes.packets_that_fit(24, 32 << 20) == 24
    assert two_nodes.packets_that_fit(24, 4 << 20) == 11
    assert two_nodes.packets_that_fit(24, 425_984) == 2  # a stock kernel
    assert two_nodes.granted_buffer(100_000) == _granted(100_000)
