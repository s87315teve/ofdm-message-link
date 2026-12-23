"""IQ recording while the link runs (iq_record): files, limits, and a receive thread that never waits."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from ofdm_message_link import iq_record, node_app
from ofdm_message_link.iq_record import NODE_EXIT, IqRecorder, IqRefused
from ofdm_message_link.transport import ReceiveFeed, RxTimeGapCounter, UhdSampleSource

ROOT = Path(__file__).resolve().parents[2]
RATE = 1e6
CHUNK = 8192


def _ramp(start, count):
    """Samples that say where they are: I counts to 30000, Q is the negative of it."""

    values = ((np.arange(start, start + count) % 30000) / iq_record.SCALE).astype(np.float32)
    return (values - 1j * values).astype(np.complex64)


class Radio:
    """A source fed in real time on its own thread, as the receive thread calls ``push``."""

    rx_gain_db = 60.0
    center_freq_hz = 5.8e9
    actual_sample_rate = RATE

    def __init__(self):
        self.tap = None
        self.sent = 0
        self.slowest = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def device_time_at(self, offset):
        return 100.0 + offset / RATE

    def set_iq_tap(self, tap):
        self.tap = tap

    def _run(self):
        began = time.perf_counter()
        while not self._stop.is_set():
            time.sleep(max(0.0, began + self.sent / RATE - time.perf_counter()))
            chunk, tap = _ramp(self.sent, CHUNK), self.tap
            if tap is not None:
                before = time.perf_counter()
                tap.push(chunk, self.sent)
                self.slowest = max(self.slowest, time.perf_counter() - before)
            self.sent += CHUNK

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()


@pytest.fixture
def recorder():
    made = IqRecorder(RATE, buffer_s=0.5, min_free_bytes=0)
    yield made
    if made.writer_pid is not None:
        os.kill(made.writer_pid, signal.SIGCONT)
        made.stop(NODE_EXIT)
        made.finish(5.0)


def _state(path):
    return json.loads(Path(f"{path}.json").read_text())


def _wait(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _wait_done(recorder, timeout=10.0):
    def reaped():
        recorder.poll()
        return recorder.writer_pid is None

    _wait(reaped, timeout)


def _check_samples(path, record):
    """Every sample in the file is the one its place, the drops and the start say."""

    iq = np.fromfile(f"{path}.iq16", "<i2").reshape(-1, 2)
    assert len(iq) == record["samples_written"]
    missing = np.zeros(len(iq) + 1, np.int64)
    for drop in record["drops"]:
        missing[drop["sample_index"]] += drop["count"]
    start = round((record["start_device_time_s"] - 100.0) * RATE)
    stream = start + np.arange(len(iq)) + np.cumsum(missing)[:-1]
    np.testing.assert_array_equal(iq[:, 0], stream % 30000)
    np.testing.assert_array_equal(iq[:, 1], -(stream % 30000))


def test_a_recording_ends_by_itself_and_holds_every_sample(tmp_path, recorder):
    path = str(tmp_path / "new folder" / "take")
    with Radio() as radio:
        before = time.time_ns()
        recorder.start(path, 1.5, radio)
        first = _state(path)
        assert first["state"] == "recording" and first["requested_s"] == 1.5
        _wait(lambda: _state(path)["samples_written"] > 0)
        assert _state(path)["state"] == "recording"
        _wait_done(recorder)
    record = _state(path)
    assert (record["state"], record["reason"]) == ("done", "duration")
    assert record["samples_written"] == 1.5 * RATE and record["recorded_s"] == 1.5
    assert record["samples_dropped"] == 0 and record["drops"] == []
    assert before < record["start_utc_ns"] < record["end_utc_ns"] < time.time_ns()
    assert (record["end_utc_ns"] - record["start_utc_ns"]) / 1e9 == pytest.approx(1.5, abs=0.2)
    assert record["sample_rate_hz"] == RATE and record["center_freq_hz"] == 5.8e9
    assert record["rx_gain_db_start"] == record["rx_gain_db_end"] == 60.0
    assert record["format"] == "int16_iq_le" and record["scale"] == 32767
    assert radio.tap is None
    assert sorted(os.listdir(tmp_path / "new folder")) == ["take.iq16", "take.json"]
    _check_samples(path, record)


def test_stop_ends_it_early_and_the_next_can_start_at_once(tmp_path, recorder):
    recorder.stop()  # nothing to stop: nothing happens
    with Radio() as radio:
        recorder.start(str(tmp_path / "a"), 60, radio)
        _wait(lambda: _state(tmp_path / "a")["samples_written"] > 0)
        radio.rx_gain_db = 50.0
        time.sleep(0.1)
        recorder.stop()
        recorder.start(str(tmp_path / "b"), 0.2, radio)
        _wait_done(recorder)
    first = _state(tmp_path / "a")
    assert (first["state"], first["reason"]) == ("done", "stopped")
    assert (first["rx_gain_db_start"], first["rx_gain_db_end"]) == (60.0, 50.0)
    _check_samples(tmp_path / "a", first)
    assert _state(tmp_path / "b")["reason"] == "duration"


def test_a_second_start_and_a_taken_path_are_refused(tmp_path, recorder):
    (tmp_path / "old.iq16").write_bytes(b"keep")
    with Radio() as radio:
        with pytest.raises(IqRefused, match="exists"):
            recorder.start(str(tmp_path / "old"), 1, radio)
        recorder.start(str(tmp_path / "a"), 1, radio)
        for name in ("a", "b"):
            with pytest.raises(IqRefused, match="already recording"):
                recorder.start(str(tmp_path / name), 1, radio)
        _wait_done(recorder)
        with pytest.raises(IqRefused, match="exists"):
            recorder.start(str(tmp_path / "a"), 1, radio)
    assert (tmp_path / "old.iq16").read_bytes() == b"keep"
    assert _state(tmp_path / "a")["samples_written"] == RATE
    assert not (tmp_path / "b.iq16").exists()


@pytest.mark.parametrize(("path", "seconds"), [
    ("relative", 1), (None, 1), ("/tmp/x", 0), ("/tmp/x", float("nan")), ("/tmp/x", "60"),
])
def test_bad_requests_are_refused(recorder, path, seconds):
    with pytest.raises(IqRefused):
        recorder.start(path, seconds, Radio())


def test_a_nearly_full_disk_refuses_and_stops(tmp_path):
    full = IqRecorder(RATE, min_free_bytes=1 << 60)
    with pytest.raises(IqRefused) as refused:
        full.start(str(tmp_path / "a"), 1, Radio())
    assert refused.value.reason == "disk" and os.listdir(tmp_path) == []

    # The disk fills while recording: the writer sees less than it must leave.
    config = {"path": str(tmp_path / "b"), "min_free_bytes": 1 << 60}
    writer = object.__new__(iq_record._Writer)
    writer.path, writer.min_free_bytes = config["path"], config["min_free_bytes"]
    writer.record, writer.rate = iq_record.new_record(1), RATE
    writer.written = writer.pending = 0
    writer.next_json = 0.0
    assert writer._drain(float("inf")) is False


def test_a_writer_that_falls_behind_costs_iq_and_never_the_receive_thread(tmp_path, recorder):
    path = tmp_path / "slow"
    with Radio() as radio:
        recorder.start(str(path), 3, radio)
        _wait(lambda: _state(path)["samples_written"] > 0)
        os.kill(recorder.writer_pid, signal.SIGSTOP)  # a disk that hangs for longer than the ring
        time.sleep(1.2)
        os.kill(recorder.writer_pid, signal.SIGCONT)
        _wait_done(recorder)
    record = _state(path)
    assert (record["state"], record["reason"]) == ("done", "duration")
    assert record["samples_dropped"] > 0.3 * RATE
    assert record["samples_dropped"] == sum(drop["count"] for drop in record["drops"])
    assert record["samples_written"] + record["samples_dropped"] == 3 * RATE
    assert radio.slowest < 0.1  # it hung for 1.2 s
    _check_samples(path, record)


def test_the_writer_finishes_the_files_when_the_node_is_killed(tmp_path):
    script = f"""
import sys, time
sys.path[:0] = [{str(ROOT / "src")!r}, {str(Path(__file__).parent)!r}]
from test_iq_record import Radio, RATE
from ofdm_message_link.iq_record import IqRecorder
with Radio() as radio:
    recorder = IqRecorder(RATE, min_free_bytes=0)
    recorder.start({str(tmp_path / "k")!r}, 60, radio)
    print(recorder.writer_pid, flush=True)
    time.sleep(60)
"""
    node = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        writer = int(node.stdout.readline())
        _wait(lambda: _state(tmp_path / "k")["samples_written"] > 0)
        os.kill(writer, signal.SIGTERM)  # what a service manager sends to the whole group
    finally:
        node.kill()
        node.wait()
    _wait(lambda: _state(tmp_path / "k")["state"] == "done", 5.0)
    record = _state(tmp_path / "k")
    assert record["reason"] == "node_exit"
    _check_samples(tmp_path / "k", record)
    _wait(lambda: not Path(f"/proc/{writer}").exists()
          or " Z " in Path(f"/proc/{writer}/stat").read_text(), 5.0)


def test_a_dead_writer_is_reported_and_the_stream_goes_on(tmp_path, recorder):
    with Radio() as radio:
        recorder.start(str(tmp_path / "a"), 60, radio)
        _wait(lambda: _state(tmp_path / "a")["samples_written"] > 0)
        os.kill(recorder.writer_pid, signal.SIGKILL)
        _wait_done(recorder)
        sent = radio.sent
        _wait(lambda: radio.sent > sent + 5 * CHUNK)
        assert _state(tmp_path / "a")["state"] == "error"
        recorder.start(str(tmp_path / "b"), 0.2, radio)
        _wait_done(recorder)
    assert _state(tmp_path / "b")["state"] == "done"


def test_the_uhd_source_gives_offsets_device_time_and_receiver_gaps(tmp_path):
    class Settings:
        sample_rate, center_frequency, rx_gain = RATE, 5.8e9, 42.0

    source = UhdSampleSource(Settings())
    source.set_receive_feed(ReceiveFeed())
    source._gaps = RxTimeGapCounter(RATE)
    source._stream = (source._queue, source._gaps)
    recorder = IqRecorder(RATE, min_free_bytes=0)

    def pass_on(count, tags=()):
        assert source._enqueue(np.zeros(count, np.complex64), tags)
        assert source.recv(1.0).size == count

    pass_on(1000, ((0, 7.0),))
    recorder.start(str(tmp_path / "u"), 60, source)
    tap = source._iq_tap
    while not tap._ready:
        tap._read_credits()
        time.sleep(0.01)
    pass_on(1000)
    pass_on(1000, ((2500, 7.0 + 2500 / RATE + 300 / RATE),))  # 300 samples lost before 2500
    recorder.stop()
    recorder.finish(5.0)
    record = _state(tmp_path / "u")
    assert record["samples_written"] == 2000 and record["samples_dropped"] == 0
    assert record["start_device_time_s"] == pytest.approx(7.001, abs=1e-9)
    assert record["rx_samples_lost"] == 300
    assert record["rx_gaps"] == [{"sample_index": 1500, "count": 300}]
    assert record["rx_gain_db_start"] == 42.0


def test_a_refusal_over_the_control_socket_is_left_in_the_json(tmp_path):
    class Worker:
        def iq_start(self, path, seconds):
            raise IqRefused("only 3.0 GB free on the disk", "disk")

    handle = node_app.control_handler(Worker(), None, log_mark=None, request_stop=None)
    request = {"cmd": "iq_start", "path": str(tmp_path / "a"), "seconds": 60}
    assert handle(request) == {"ok": False, "error": "only 3.0 GB free on the disk"}
    assert (_state(tmp_path / "a")["state"], _state(tmp_path / "a")["reason"]) == ("error", "disk")
    (tmp_path / "a.json").write_text("{}")
    assert not handle(request)["ok"]
    assert _state(tmp_path / "a") == {}


def _free_ports(count):
    sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    for probe in sockets:
        probe.bind(("127.0.0.1", 0))
    ports = [probe.getsockname()[1] for probe in sockets]
    for probe in sockets:
        probe.close()
    return ports


@pytest.mark.parametrize("how", ["stop", "duration", "sigterm"])
def test_a_node_records_on_command_and_closes_the_files_when_it_ends(tmp_path, how):
    if shutil.disk_usage(tmp_path).free < 1.1 * iq_record.MIN_FREE_BYTES:
        pytest.skip("the node does not record on a disk this full")
    ingress, egress, listen, peer, control = _free_ports(5)
    ready = tmp_path / "ready"
    node = subprocess.Popen(
        [sys.executable, "-m", "ofdm_message_link.node_app", "--node-id", "1", "--transport", "udp",
         "--headless", "--ingress-port", str(ingress), "--egress-port", str(egress),
         "--udp-listen-port", str(listen), "--udp-peer-port", str(peer),
         "--control-port", str(control), "--ready-file", str(ready),
         *(["--duration", "4"] if how == "duration" else [])],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.settimeout(10.0)

    def ask(**request):
        client.sendto(json.dumps(request).encode(), ("127.0.0.1", control))
        return json.loads(client.recv(65536))

    try:
        _wait(ready.exists, 60.0)
        assert ask(cmd="iq_stop") == {"ok": True}
        assert ask(cmd="iq_start", path=str(tmp_path / "a"), seconds=60) == {"ok": True}
        refused = ask(cmd="iq_start", path=str(tmp_path / "b"), seconds=60)
        assert not refused["ok"] and _state(tmp_path / "b")["state"] == "error"
        _wait(lambda: _state(tmp_path / "a")["samples_written"] > 0)
        if how == "stop":
            assert ask(cmd="stop") == {"ok": True}
        elif how == "sigterm":
            node.send_signal(signal.SIGTERM)
        assert node.wait(20.0) == 0
    finally:
        client.close()
        if node.poll() is None:
            node.kill()
    record = _state(tmp_path / "a")
    assert (record["state"], record["reason"]) == ("done", "node_exit")
    assert os.path.getsize(tmp_path / "a.iq16") == 4 * record["samples_written"] > 0
