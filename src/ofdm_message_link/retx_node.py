"""Retransmission in a running node: :mod:`.retx` behind a lock, and its STATUS as LCPs.

One object per node, made only when ``link.retx.mode`` is not ``off``.  It is the only
place where the transmit thread, the receive thread and the two state machines meet::

    transmit thread (TransmitWorker)       receive thread (MessageReceiver, LinkController)
      status(now) -> STATUS to put in        on_burst(burst) -> packets to hand up
      next_retransmission(now, mcs)          release(now) -> packets that waited long enough
      on_sent(every burst)                   on_status(STATUS from the peer)
      wait_s(now, mcs) until the next        on_report() (a link report from it)
                                             set_long_range(own / peer)

Every method takes the lock for well under a millisecond and calls nothing outside while
it holds it.  ``wake`` (the transmit worker's) is called after the lock is released, when
something the receive thread did gives the transmit thread work before it would look again.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ofdm_link.config import RetxConfig
from ofdm_link.phy.mcs_table import McsTableEntry

from .control import FLAG_CONTROL_ONLY, FLAG_TX_QUEUE_NONEMPTY, status_lcp
from .link import MessageTransmitter, OutgoingBurst
from .retx import (
    Packet,
    ReceivedBurst,
    Retransmission,
    RetxReceiver,
    RetxSender,
    RetxSettings,
    Status,
)


def retx_settings(config: RetxConfig, max_burst_airtime_s: float) -> RetxSettings:
    """``link.retx`` in seconds."""

    return RetxSettings(
        max_retx=config.max_retx,
        lifetime_s=config.lifetime_ms / 1e3,
        rto_s=None if config.rto_ms is None else config.rto_ms / 1e3,
        max_airtime_share=config.max_airtime_share,
        reorder_hold_s=config.reorder_hold_ms / 1e3,
        max_burst_airtime_s=max_burst_airtime_s,
    )


class RetxNode:
    """Both ends of one node's retransmission, for its transmit and receive threads."""

    def __init__(
        self,
        settings: RetxSettings,
        transmitter: MessageTransmitter,
        *,
        node_id: int,
        peer_id: int,
        tx_lead_s: float = 0.020,
    ) -> None:
        self._lock = threading.Lock()
        self._sender = RetxSender(
            settings,
            transmitter.retransmission_airtime_s,
            transmitter.profile.tx_entries,
            tx_lead_s=tx_lead_s,
        )
        self._receiver = RetxReceiver(settings)
        self._node_id = node_id
        self._peer_id = peer_id
        self._own_long = self._peer_long = False
        self._sent_samples = self._retransmitted_samples = 0
        self.wake: Callable[[], None] = lambda: None

    # -- transmit thread

    def status(self, now: float, *, control_only: bool) -> tuple[Status, bytes] | None:
        """The STATUS that waits to go out, and its LCP; it can ride on any new burst."""

        with self._lock:
            status = self._receiver.pending_status(now)
        if status is None:
            return None
        flags = FLAG_CONTROL_ONLY if control_only else FLAG_TX_QUEUE_NONEMPTY
        return status, status_lcp(status, self._node_id, self._peer_id, flags)

    def status_due(self, now: float) -> bool:
        """The STATUS has waited long enough for a burst to ride on."""

        with self._lock:
            due_at = self._receiver.status_due_at()
        return due_at is not None and now >= due_at

    def next_retransmission(self, now: float, current: McsTableEntry) -> Retransmission | None:
        with self._lock:
            return self._sender.next_retransmission(now, current)

    def wait_s(self, now: float, current: McsTableEntry) -> float | None:
        """Seconds until there is something to send, 0 if there is now; None: nothing known."""

        with self._lock:
            times = (self._receiver.status_due_at(), self._sender.wake_at(now, current))
        return min((max(0.0, at - now) for at in times if at is not None), default=None)

    def on_sent(self, burst: OutgoingBurst, now: float) -> None:
        """The transport took ``burst``.  All of them are reported: the numbers must match."""

        with self._lock:
            self._sent_samples += burst.sample_count
            if burst.is_retransmission:
                self._retransmitted_samples += burst.sample_count
            if burst.burst_id is not None:
                self._sender.on_sent(burst.burst_id, now, burst.carried)
            if burst.status is not None:
                self._receiver.on_status_sent(burst.status, now)

    # -- receive thread

    def on_burst(self, burst: ReceivedBurst, now: float) -> tuple[Packet, ...]:
        with self._lock:
            before = self._receiver.status_due_at()
            packets = self._receiver.on_burst(burst, now)
            due_at = self._receiver.status_due_at()
        if due_at is not None and (before is None or due_at < before):
            self.wake()
        return packets

    def release(self, now: float) -> tuple[Packet, ...]:
        with self._lock:
            return self._receiver.release(now)

    def on_status(self, status: Status, now: float) -> None:
        with self._lock:
            self._sender.on_status(status, now)
            self._receiver.peer_busy_until = self._sender.peer_busy_until
        self.wake()

    def on_report(self) -> None:
        with self._lock:
            self._sender.on_report()

    # -- any thread

    def set_tx_lead(self, seconds: float) -> None:
        with self._lock:
            self._sender.tx_lead_s = seconds

    def set_long_range(self, *, own: bool | None = None, peer: bool | None = None) -> None:
        """Whether the control bursts of this node, or of the peer, have the long opening."""

        with self._lock:
            self._own_long = self._own_long if own is None else own
            self._peer_long = self._peer_long if peer is None else peer
            self._receiver.long_range = self._own_long
            self._sender.long_range = self._own_long or self._peer_long

    def snapshot(self) -> dict[str, Any]:
        """Counters of both ends.  ``airtime_share``: of all samples sent, those sent again."""

        with self._lock:
            sent = self._sent_samples
            return {
                "tx": {
                    **self._sender.snapshot(),
                    "airtime_share": self._retransmitted_samples / sent if sent else 0.0,
                },
                "rx": self._receiver.snapshot(),
            }


__all__ = ["RetxNode", "retx_settings"]
