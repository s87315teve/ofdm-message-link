"""The radios of the probe.  Importing this opens nothing.

``Bench``: one B210, TX on RF A through gr-uhd's sink without a length tag, RX on RF B, as the node
has them.  ``SimBench``: the same flowgraph into a model of the B200's transmit control; nothing is
opened.  ``Observer``: the PC's USRP, receive only.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from collections.abc import Callable

import numpy as np

import schedule as s
from analysis import spectrum_row

from ofdm_message_link.tx_timing import ClockRead, DeviceClock


def tx_source(now: Callable[[], float], longest: int):
    """A GNU Radio source that hands over one Piece per work(), when its time has come."""

    import pmt
    from gnuradio import gr

    sob, eob, when = (pmt.intern(k) for k in ("tx_sob", "tx_eob", "tx_time"))

    class Source(gr.sync_block):
        def __init__(self) -> None:
            gr.sync_block.__init__(self, "keyed_probe_tx", None, [np.complex64])
            self.pieces: deque[s.Piece] = deque()
            self.margins: list[float] = []  # s before the air, at hand-over
            self.stopping = False
            self.set_min_output_buffer(1 << 18)
            self.set_min_noutput_items(longest)

        def work(self, _inputs, outputs) -> int:
            # Never return 0 while running: GNU Radio then leaves a source alone for 250 ms.
            while not self.stopping:
                wait = self.pieces[0].at / s.FS - now() if self.pieces else 0.002
                if wait <= 0:
                    break
                time.sleep(min(wait, 0.02))
            if self.stopping:
                return 0
            piece = self.pieces[0]
            self.pieces.popleft()
            n, offset = len(piece.samples), self.nitems_written(0)
            outputs[0][:n] = piece.samples
            if piece.sob:
                self.add_item_tag(0, offset, sob, pmt.PMT_T)
            if piece.timed:
                self.add_item_tag(0, offset, when, pmt.make_tuple(
                    pmt.from_uint64(piece.play // s.FS), pmt.from_double(piece.play % s.FS / s.FS)))
            if piece.eob:
                self.add_item_tag(0, offset + n - 1, eob, pmt.PMT_T)
            if piece.play is not None:
                self.margins.append(piece.play / s.FS - now())
            return n

    return Source()


def rx_sink(keep: list[tuple[int, int]]):
    """Keeps the received samples that touch the sample ranges in ``keep``."""

    import pmt
    from gnuradio import gr

    time_key = pmt.intern("rx_time")

    class Sink(gr.sync_block):
        def __init__(self) -> None:
            gr.sync_block.__init__(self, "keyed_probe_rx", [np.complex64], None)
            self.chunks: list[tuple[int, np.ndarray]] = []
            self.anchor: tuple[int, int] | None = None  # stream offset, device sample

        def work(self, inputs, _outputs) -> int:
            x = inputs[0]
            offset = self.nitems_read(0)
            cuts = [(t.offset, round(pmt.to_uint64(pmt.tuple_ref(t.value, 0)) * s.FS
                                     + pmt.to_double(pmt.tuple_ref(t.value, 1)) * s.FS))
                    for t in self.get_tags_in_window(0, 0, len(x), time_key)]
            at = offset
            for cut, device in [*cuts, (offset + len(x), None)]:
                if self.anchor is not None and cut > at:
                    start = self.anchor[1] + at - self.anchor[0]
                    if any(start < b and start + cut - at > a for a, b in keep):
                        self.chunks.append((start, x[at - offset : cut - offset].copy()))
                at = cut
                if device is not None:
                    self.anchor = (cut, device)
            return len(x)

    return Sink()


class _Flow:
    """What both benches share.  ``keep`` may be filled after start()."""

    def __init__(self) -> None:
        self.keep: list[tuple[int, int]] = []
        self.top = self.source = None

    def send(self, pieces: list[s.Piece]) -> None:
        self.source.pieces.extend(pieces)

    def margins_ms(self) -> dict[str, float]:
        m = np.array(self.source.margins) * 1e3
        return {"min": round(float(m.min()), 2), "median": round(float(np.median(m)), 2)} if len(m) else {}


def readback_problems(got: dict, tx_gain: float, rx_gain: float) -> list[str]:
    """What the radio says it is set to, against what was asked."""

    wrong = [f"{name} {got[name]:g}, not {asked:g}" for name, asked, within in (
        ("tx_gain_db", tx_gain, 0.5), ("rx_gain_db", rx_gain, 1.0),
        ("tx_lo_offset_hz", s.LO_OFFSET_HZ, 1e3)) if not abs(got[name] - asked) <= within]
    return wrong + [f"{name} {got[name]}, not TX/RX" for name in ("tx_antenna", "rx_antenna")
                    if got[name] != "TX/RX"]


class Bench(_Flow):
    def __init__(self, serial: str, tx_gain: float, rx_gain: float, token) -> None:
        super().__init__()
        from gnuradio import gr, uhd
        import pmt

        from ofdm_link.radio.uhd import B210Settings, create_b210_source, create_b210_untagged_diagnostic_sink
        from ofdm_link.radio.uhd_faults import UhdFaultCollector
        from ofdm_message_link.devices import ensure_images_dir
        from ofdm_message_link.transport import _build_uhd_async_sink_block, require_tuned

        ensure_images_dir()
        args = f"serial={serial}"
        self._rx = create_b210_source(
            B210Settings(args, s.FS, s.RX_HZ, rx_gain=rx_gain, bandwidth=float(s.FS),
                         rx_antenna="TX/RX", channel=1), recv_frames=512)
        self._tx = create_b210_untagged_diagnostic_sink(
            B210Settings(args, s.FS, s.TX_HZ, tx_gain=tx_gain, bandwidth=s.TX_BANDWIDTH_HZ,
                         channel=0, lo_offset=s.LO_OFFSET_HZ), token)
        # Tuned once more as the factory did it, for the result it does not give back.
        tuned = self._tx.set_center_freq(uhd.tune_request(s.TX_HZ, s.LO_OFFSET_HZ), 0)
        self.readback = {
            "tx_gain_db": float(self._tx.get_gain(0)), "rx_gain_db": float(self._rx.get_gain(0)),
            "tx_antenna": str(self._tx.get_antenna(0)), "rx_antenna": str(self._rx.get_antenna(0)),
            "tx_lo_offset_hz": float(tuned.actual_rf_freq) - s.TX_HZ,
            "lo_rx_hz": float(tuned.actual_rf_freq) - float(self._rx.get_center_freq(0))}
        wrong = readback_problems(self.readback, tx_gain, rx_gain)
        if wrong and tx_gain:  # at gain 0 (the off step) nothing is gained by refusing
            raise RuntimeError(f"nothing sent, the radio is not set as asked: {'; '.join(wrong)}")
        require_tuned(self._tx, s.TX_HZ)
        require_tuned(self._rx, s.RX_HZ)
        self.clock = DeviceClock()
        self._faults = UhdFaultCollector(max_events=4096)
        self.source, self.sink = tx_source(self.now, 2 * s.BURST), rx_sink(self.keep)
        self._async = _build_uhd_async_sink_block("keyed_probe_async", self._faults)()
        self.top, self._rx_top = gr.top_block("keyed_probe"), gr.top_block("keyed_probe_rx")
        self.top.connect(self.source, self._tx)
        self.top.msg_connect((self._tx, pmt.intern("async_msgs")), (self._async, pmt.intern("in")))
        self._rx_top.connect(self._rx, self.sink)

    def start(self) -> None:
        # The receiver last, as in the node: opening the second stream may set the device time,
        # and then the received samples and the clock read below both have the new one.
        self.top.start()
        self._rx_top.start()
        time.sleep(0.5)
        self.read_clock()

    def read_clock(self) -> None:
        before = time.monotonic()
        device = float(self._tx.get_time_now().get_real_secs())
        if self.clock.observe(ClockRead(before, device, time.monotonic())) == "jump":
            raise RuntimeError("the device time jumped while the schedule was running")

    def now(self) -> float:
        return self.clock.now(time.monotonic())

    def faults(self) -> dict:
        return self._faults.snapshot().to_dict()

    def close(self) -> None:
        """TX gain 0, then the flowgraph down: gr-uhd's stop() sends an end of burst."""

        self.source.stopping = True
        try:
            self._tx.set_gain(0.0, 0)
        finally:
            for top in (self.top, self._rx_top):
                top.stop()
                top.wait()

    def save(self, path) -> list[list[int]]:
        """Everything kept, as int16 I and Q one after the other; [first device sample, samples] of each stretch."""

        stretches: list[list[int]] = []
        with open(path, "wb") as file:
            for at, x in self.sink.chunks:
                (x.view(np.float32) * 32767).round().astype("<i2").tofile(file)
                if stretches and sum(stretches[-1]) == at:
                    stretches[-1][1] += len(x)
                else:
                    stretches.append([at, len(x)])
        return stretches

    def read(self, start: int, n: int) -> np.ndarray | None:
        out, got = np.empty(n, np.complex64), 0
        for at, x in self.sink.chunks:
            a, b = max(start, at), min(start + n, at + len(x))
            if a < b:
                out[a - start : b - start] = x[a - at : b - at]
                got += b - a
        return out if got == n else None


# ---------------------------------------------------------------- without a radio

def fpga(sends: list[tuple[int, s.Piece]], stuck_on: bool = False) -> dict:
    """The B200's transmit control (uhd fpga/usrp3/lib/vita_200/new_tx_control.v), packet by packet.

    ``sends``: (arrival in device samples, piece).  After an underrun the next packet is thrown away
    whole (policy next_packet); a packet's time is looked at only when idle.  ``stuck_on``: what an
    amplifier that stays on after an underrun would look like (the real one must be measured).
    """

    spans, on, under, late = [], [], 0, 0
    state, cursor, opened, clock = "idle", 0, 0, None
    for arrival, piece in sends:
        if piece.sob:
            clock = None
        if piece.timed:
            clock = piece.play
        for i in range(0, len(piece.samples), s.SPP):
            packet = piece.samples[i : i + s.SPP]
            last = piece.eob and i + s.SPP >= len(piece.samples)
            when, clock = clock, None if clock is None else clock + len(packet)
            if state == "run" and arrival > cursor:
                under += 1
                on.append((opened, 1 << 62 if stuck_on else cursor))
                state = "error"
            if state == "error":
                state = "idle"
                continue
            if state == "idle":
                if when is not None and arrival > when:
                    late += 1
                    continue
                cursor = opened = arrival if when is None else when
                state = "run"
            spans.append((cursor, packet))
            cursor += len(packet)
            if last:
                on.append((opened, cursor))
                state = "idle"
    if state == "run":
        under += 1
        on.append((opened, 1 << 62 if stuck_on else cursor))
    return {"spans": spans, "on": on, "tx_underflow": under, "tx_time_error": late}


def render(air: dict, start: int, n: int, *, lo_on_db=-55.0, lo_off_db=-80.0, noise_db=-60.0,
           dip_db=5.0, settle=600.0, delay=96, coupling_db=-200.0, lo_hz=s.LO_RX_HZ, others=()) -> np.ndarray:
    """What the receiver records of ``fpga``'s output: cold-start dip, LO leakage, noise.

    ``coupling_db``: LO inside the chip, always there; ``others``: (start, samples, dB) of somebody else.
    """

    t = np.arange(start, start + n)
    x, gain = np.zeros(n, complex), np.full(n, 10 ** (lo_off_db / 20))
    up = np.zeros(n)
    for a, b in air["on"]:
        i, j = max(a + delay, start) - start, min(b + delay, start + n) - start
        if i < j:
            gain[i:j] = 10 ** (lo_on_db / 20)
            up[i:j] = 10 ** (-dip_db * np.exp(-(t[i:j] - a - delay) / settle) / 20)
    for at, samples in air["spans"]:
        i, j = max(at + delay, start), min(at + delay + len(samples), start + n)
        if i < j:
            x[i - start : j - start] = samples[i - at - delay : j - at - delay]
    x = x * up * np.exp(-2j * np.pi * (s.RX_HZ - s.TX_HZ) / s.FS * t)
    x += (gain * np.exp(2j) + 10 ** (coupling_db / 20)) * np.exp(2j * np.pi * (lo_hz * t / s.FS % 1.0))
    rng = np.random.default_rng(start & 0xFFFFFFFF)
    for at, length, level in others:
        i, j = max(at - start, 0), min(at + length - start, n)
        if i < j:
            x[i:j] += rng.normal(0, 10 ** (level / 20) / 2**0.5, (2, j - i)).T @ (1, 1j)
    noise = rng.normal(0, 10 ** (noise_db / 20) / 2**0.5, (2, n))
    return (x + noise[0] + 1j * noise[1]).astype(np.complex64)


class SimBench(_Flow):
    """Same source block, same scheduler, a model instead of the radio."""

    readback = {"simulated": True, "lo_rx_hz": s.LO_RX_HZ}

    def __init__(self, tx_gain: float) -> None:
        super().__init__()
        from gnuradio import gr

        self._off_db = -80.0 if tx_gain else -150.0
        self.sends: list[tuple[int, s.Piece]] = []
        bench = self

        class Sink(gr.sync_block):  # takes the tags as gr-uhd does
            def __init__(self) -> None:
                gr.sync_block.__init__(self, "keyed_probe_sim", [np.complex64], None)

            def work(self, inputs, _outputs) -> int:
                import pmt

                x, offset = inputs[0], self.nitems_read(0)
                n, play, sob, eob = len(x), None, False, False
                for tag in sorted(self.get_tags_in_window(0, 0, n), key=lambda t: t.offset):
                    key, at = pmt.symbol_to_string(tag.key), tag.offset - offset
                    if key == "tx_eob":
                        n, eob = at + 1, True
                        break
                    if at:
                        n = at
                        break
                    sob |= key == "tx_sob"
                    if key == "tx_time":
                        play = pmt.to_uint64(pmt.tuple_ref(tag.value, 0)) * s.FS + round(
                            pmt.to_double(pmt.tuple_ref(tag.value, 1)) * s.FS)
                bench.sends.append((round(bench.now() * s.FS), s.Piece(
                    0, x[:n].copy(), play, timed=play is not None, sob=sob, eob=eob)))
                return n

        self.source, self._sink = tx_source(self.now, 2 * s.BURST), Sink()
        self.top = gr.top_block("keyed_probe_sim")
        self.top.connect(self.source, self._sink)
        self._air: dict | None = None

    def start(self) -> None:
        self.top.start()

    def read_clock(self) -> None:
        pass

    def now(self) -> float:
        return time.monotonic()

    def close(self) -> None:
        self.source.stopping = True
        self.top.stop()
        self.top.wait()

    @property
    def air(self) -> dict:
        self._air = self._air or fpga(self.sends)
        return self._air

    def faults(self) -> dict:
        return {**{k: self.air[k] for k in ("tx_underflow", "tx_time_error")},
                "tx_burst_ack": len(self.air["on"]) - self.air["tx_underflow"], "unknown": 0}

    def save(self, path) -> list:
        return []

    def read(self, start: int, n: int) -> np.ndarray:
        return render(self.air, start, n, lo_off_db=self._off_db)


# ---------------------------------------------------------------- the other radio

class Observer(threading.Thread):
    """Receives all the time; keeps 1 ms spectrum rows around the two carriers.  Never transmits."""

    def __init__(self, serial: str, rx_gain: float) -> None:
        super().__init__(name="observer", daemon=True)
        os.environ.setdefault("UHD_IMAGES_DIR", "/usr/share/uhd/images")  # where the PC has them
        import uhd

        self._uhd = uhd
        usrp = uhd.usrp.MultiUSRP(f"serial={serial},num_recv_frames=512")
        usrp.set_rx_rate(s.FS, 1)
        usrp.set_rx_bandwidth(s.FS, 1)
        usrp.set_rx_antenna("TX/RX", 1)
        usrp.set_rx_freq(uhd.types.TuneRequest(s.RX_HZ), 1)
        usrp.set_rx_gain(rx_gain, 1)
        args = uhd.usrp.StreamArgs("fc32", "sc16")
        args.channels = [1]
        self._usrp, self._stream = usrp, usrp.get_rx_stream(args)
        self.info = {"serial": serial, "rx_hz": usrp.get_rx_freq(1), "rx_gain_db": usrp.get_rx_gain(1)}
        self.times: list[float] = []
        self.rows: list[np.ndarray] = []
        self.errors: list[str] = []
        self.peak = 0.0
        self._end = threading.Event()

    def run(self) -> None:
        uhd = self._uhd
        command = uhd.types.StreamCMD(uhd.types.StreamMode.start_cont)
        command.stream_now = True
        self._stream.issue_stream_cmd(command)
        meta, part, row, have = uhd.types.RXMetadata(), np.empty((1, s.MS), np.complex64), np.empty(s.MS, np.complex64), 0
        while not self._end.is_set():
            k = self._stream.recv(part, meta, 1.0)
            if meta.error_code != uhd.types.RXMetadataErrorCode.none:
                self.errors.append(meta.strerror())
                have = 0
                continue
            take = min(k, s.MS - have)
            row[have : have + take] = part[0, :take]
            have += take
            if have == s.MS:
                self.times.append(time.monotonic())
                self.rows.append(spectrum_row(row))
                self.peak = max(self.peak, float(np.abs(row.real).max()), float(np.abs(row.imag).max()))
                have = k - take
                row[:have] = part[0, take:k]
        self._stream.issue_stream_cmd(uhd.types.StreamCMD(uhd.types.StreamMode.stop_cont))

    def finish(self) -> tuple[np.ndarray, np.ndarray]:
        self._end.set()
        self.join(5.0)
        return np.array(self.times), np.array(self.rows)


class SimObserver(threading.Thread):
    """Rows as the other radio would see them, from the state the test's events put the radio in."""

    info = {"simulated": True}
    errors: list[str] = []
    peak = 0.0

    def __init__(self) -> None:
        super().__init__(name="observer", daemon=True)
        self.state = "idle"
        self._end = threading.Event()
        self.times, self.rows = [], []

    def run(self) -> None:
        rng, k, ready = np.random.default_rng(0), np.arange(s.MS), {}
        for lo, tone in ((3e-5, 0), (1e-3, 0), (1e-3, 0.05)):
            x = lo * np.exp(2j * np.pi * (s.LO_RX_HZ + 13e3) / s.FS * k)
            x = x + tone * np.exp(2j * np.pi * (s.TONE_RX_HZ + 13e3) / s.FS * k)
            ready[lo, tone] = [spectrum_row(x + rng.normal(0, 1e-4, (2, s.MS)).T @ (1, 1j)) for _ in range(20)]
        began, n = time.monotonic(), 0
        while not self._end.is_set():
            state = {"zeros": (1e-3, 0), "signal": (1e-3, 0.05)}.get(self.state, (3e-5, 0))
            while n < (time.monotonic() - began) * 1e3:
                self.times.append(time.monotonic())
                self.rows.append(ready[state][n % 20])
                n += 1
            time.sleep(0.001)

    finish = Observer.finish
