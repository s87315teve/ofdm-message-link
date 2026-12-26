"""Stand-ins for the B210 sink's radio side, at the real device's cadence.

``Device`` is the usrp_sink block as the sink uses it: a device clock whose read
is a USB round trip (0.1-0.5 ms; 0.3 ms here), running at the host's rate from a
settable time.  ``Radio`` is GNU Radio's scheduler thread calling the source
block's ``work()`` (``HandoffQueue.fill``) with room for a whole burst, as
``set_min_noutput_items`` makes it, and keeping what each call handed over.
``start(sink)`` runs a real :class:`UhdSampleSink` on them, without GNU Radio.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import numpy as np

from ofdm_link.radio.uhd_faults import UhdFaultCollector
from ofdm_message_link import transport

READ_S = 0.0003


class Device:
    def __init__(self, at: float = 10.0, read_s: float = READ_S) -> None:
        self.offset = at - time.monotonic()
        self.read_s = read_s
        self.fail: Exception | None = None
        self.reads = 0
        self.gain = 0.0

    def set_gain(self, gain: float, _channel: int) -> None:
        self.gain = gain

    def get_gain(self, _channel: int) -> float:
        return self.gain

    def get_time_now(self) -> float:
        if self.fail is not None:
            raise self.fail
        time.sleep(self.read_s / 2)
        value = time.monotonic() + self.offset
        time.sleep(self.read_s / 2)
        self.reads += 1
        return value

    def now(self) -> float:
        return time.monotonic() + self.offset

    def set_time(self, seconds: float) -> None:
        """The device time is set again (e.g. the radio re-clocks)."""

        self.offset = seconds - time.monotonic()


class _Top:
    def stop(self) -> None:
        pass

    def wait(self) -> None:
        pass


def start(sink: transport.UhdSampleSink, device: Device | None = None) -> Device:
    """``sink.start()`` with the stand-ins in place of the device and the flowgraph."""

    device = device or Device()
    sink._sink_block = device
    sink._fault_collector = UhdFaultCollector(max_events=64)
    sink._start_queue()
    sink._read_clock()
    sink._source_block = sink._queue
    sink._top = _Top()
    transport._RUNNING_SINKS.add(sink)
    return device


def sink(rate: float = 5_000_000.0, **limits) -> transport.UhdSampleSink:
    from types import SimpleNamespace

    given = transport.UhdSinkLimits(**limits) if limits else None
    return transport.UhdSampleSink(
        SimpleNamespace(sample_rate=rate, device_args="stand-in", center_frequency=2.42e9,
                        tx_gain=0.0),
        rf_enable=None,
        limits=given,
    )


@dataclass
class Handed:
    start: float | None  # tx_time of the run this call opened; None for anything else
    count: int  # items this call handed over
    sob: bool
    eob: bool
    samples: np.ndarray
    device_at: float  # the device time right after the call


class Radio(threading.Thread):
    """GNU Radio's thread: ``fill`` again and again; ``pause_s`` holds it before the next call."""

    def __init__(self, queue, device: Device, *, space: int = 131072) -> None:
        super().__init__(daemon=True, name="stand-in-radio")
        self.queue = queue
        self.device = device
        self.space = space
        self.handed: list[Handed] = []
        self.pause_s = 0.0
        self._stop_event = threading.Event()

    def run(self) -> None:
        output = np.zeros(self.space, dtype=np.complex64)
        while not self._stop_event.is_set():
            if self.pause_s:
                pause, self.pause_s = self.pause_s, 0.0
                time.sleep(pause)
            count, start, sob, eob = self.queue.fill(output)
            if count:
                self.handed.append(Handed(start, count, sob, eob, output[:count].copy(),
                                          self.device.now()))
            elif self.queue.stopping:
                time.sleep(0.001)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2.0)

    def starts(self) -> list[tuple[float, int]]:
        """(tx_time, samples) of each run's first hand-over: every burst, without keyed runs."""

        return [(h.start, h.count) for h in self.handed if h.start is not None]


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.001)
    return predicate()
