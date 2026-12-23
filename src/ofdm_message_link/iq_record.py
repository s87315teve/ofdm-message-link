"""Record the node's receive IQ to a file while the link runs (control socket ``iq_start``/``iq_stop``).

Three parties, so that the receive thread never waits for a disk or for another interpreter:

* :class:`IqTap`, called by the sample source's ``recv`` on the receive thread, copies each chunk
  into a shared-memory ring and sends a small message down a non-blocking pipe.  No room
  in either: the chunk is left out of the file and counted as a drop.
* The **writer process** (this file run as a script) converts to int16, writes ``<path>.iq16`` and
  keeps ``<path>.json`` up to date.  It reports what it has consumed on a second pipe.
* :class:`IqRecorder`, on the engine's command thread, starts, stops and reaps the writer.

The pipes also order the memory accesses (the ring has no shared counters), and end of file on the
message pipe tells the writer that the engine is gone, however it died: it then writes what is in the
ring, the last JSON, and exits.  The writer therefore ignores SIGTERM/SIGINT/SIGHUP.

Files and JSON fields: ``docs/07-reference.md``, "IQ 錄製".
"""

from __future__ import annotations

import json
import math
import mmap
import os
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

SCALE = 32767
#: The ring holds this much of the stream (complex64), and never more bytes than the cap.
BUFFER_S = 4.0
MAX_BUFFER_BYTES = 512 << 20
MIN_FREE_BYTES = 20_000_000_000
MAX_DROPS = 1000

# kind, file position in samples (data: the end of what the ring holds), samples dropped or lost
# there, host UTC ns, device s of the first sample, RX gain dB
_MESSAGE = struct.Struct("<cQQqdd")
_CREDIT = struct.Struct("<Q")
_DATA, _DROP, _GAP = b"D", b"P", b"G"
DURATION, STOPPED, NODE_EXIT, FAILED = b"d", b"s", b"n", b"x"
_REASONS = {DURATION: "duration", STOPPED: "stopped", NODE_EXIT: "node_exit",
            FAILED: "the receive thread could not go on recording (see the node's stderr)"}

_WRITE_SAMPLES = 1 << 20
_WRITEBACK_BYTES = 32 << 20
_JSON_EVERY_S = 1.0
# The receive thread talks to the writer this often: every write to a pipe gives the GIL away, and
# getting it back cost more than the copy (100 us a chunk against 10, in a busy engine).
_TELL_EVERY_NS = 10_000_000
# A stream slower than its nominal rate (udp transport, a stalled radio) ends by the clock.
_LATE_S = 1.0
# After the node is gone the writer may take this long to empty the ring.
_EXIT_DRAIN_S = 3.0


class IqRefused(RuntimeError):
    """``iq_start`` was refused; ``reason`` is what the JSON file says."""

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason or message


def new_record(seconds: object = None) -> dict[str, Any]:
    return {
        "state": "recording", "reason": None, "requested_s": seconds, "recorded_s": 0.0,
        "samples_written": 0, "samples_dropped": 0, "drops": [],
        "rx_samples_lost": 0, "rx_gaps": [],
        "start_utc_ns": None, "end_utc_ns": None, "start_device_time_s": None,
        "sample_rate_hz": None, "center_freq_hz": None,
        "rx_gain_db_start": None, "rx_gain_db_end": None,
        "format": "int16_iq_le", "scale": SCALE,
    }


def write_json(path: str, record: dict[str, Any]) -> None:
    """``<path>.json``, replaced atomically."""

    temporary = f"{path}.json.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.replace(temporary, f"{path}.json")


def write_refusal(path: object, seconds: object, error: Exception) -> None:
    """Leave the refusal in ``<path>.json`` for whoever watches it, unless a file is there already."""

    if not isinstance(path, str) or not os.path.isabs(path) or os.path.lexists(f"{path}.json"):
        return
    now = time.time_ns()
    record = new_record(seconds) | {"state": "error", "start_utc_ns": now, "end_utc_ns": now,
                                    "reason": getattr(error, "reason", None) or str(error)}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, record)
    except OSError as failure:
        print(f"[iq] cannot write {path}.json: {failure}", file=sys.stderr, flush=True)


class IqTap:
    """The receive thread's end of one recording.  ``push`` never blocks and never raises."""

    def __init__(self, source: Any, rate: float, seconds: float, memory: mmap.mmap,
                 messages: int, credits: int) -> None:
        self._source = source
        self._memory = memory
        self._ring: Any = memoryview(memory)  # a slice assignment is a memcpy that keeps the GIL
        self._capacity = len(memory) // 8
        self._messages, self._credits = messages, credits
        self._device_time_at = getattr(source, "device_time_at", None)
        self._target = max(1, round(seconds * rate))
        self._ready = self._behind = False
        self._offered = 0  # stream samples since the start: written, dropped or lost
        self._accepted = self._told = self._consumed = 0
        self._told_at = 0
        self._device_time = math.nan
        self._events: list[list] = []  # [kind, file position, samples], not told to the writer yet
        # Held by the receive thread for one chunk, by the command thread only to end the recording.
        self._lock = threading.Lock()
        self.closed = False

    def push(self, samples: Any, offset: int, tags: tuple = ()) -> None:
        """One chunk: ``offset`` in the source's stream, ``tags`` (offset, device s, samples lost)."""

        if self.closed or not self._lock.acquire(blocking=False):
            return  # being ended by the command thread
        try:
            if not self.closed:
                self._push(samples, offset, tags)
        except BrokenPipeError:  # the writer has finished by itself
            self._close()
        except Exception as error:
            print(f"[iq] recording stopped: {type(error).__name__}: {error}",
                  file=sys.stderr, flush=True)
            self._end(FAILED)
            self._close()
        finally:
            self._lock.release()

    def _push(self, samples: Any, offset: int, tags: tuple) -> None:
        if not self._ready or 2 * self._free() < self._capacity:
            self._read_credits()
            if not self._ready:
                return  # the recording starts with the first chunk after the writer is up
        count = min(int(samples.size), self._target - self._offered)
        if count > 0:
            position = self._accepted
            kept = self._put(samples[:count], offset)
            if not kept:
                self._note(_DROP, position, count)
            for tag_offset, _seconds, lost in tags:
                inside = tag_offset - offset
                if lost and 0 <= inside < count and self._offered + inside > 0:
                    self._note(_GAP, position + (inside if kept else 0), lost)
                    self._offered += lost
            self._offered += count
        if self._offered >= self._target:
            self._end(DURATION)  # full pipe: again at the next chunk
        elif time.time_ns() - self._told_at >= _TELL_EVERY_NS:
            self._tell()

    def _free(self) -> int:
        return self._capacity - (self._accepted - self._consumed)

    def _put(self, samples: Any, offset: int) -> bool:
        count, free = int(samples.size), self._free()
        # Once behind, wait for half the ring: one long gap rather than many short ones.
        self._behind = count > free or (self._behind and 2 * free < self._capacity)
        if self._behind:
            return False
        if self._accepted == 0 and self._device_time_at is not None:
            device = self._device_time_at(offset)
            self._device_time = math.nan if device is None else device
        data = memoryview(np.ascontiguousarray(samples)).cast("B")
        head = 8 * (self._accepted % self._capacity)
        first = min(len(data), 8 * self._capacity - head)
        self._ring[head:head + first] = data[:first]
        self._ring[:len(data) - first] = data[first:]
        self._accepted += count
        return True

    def _note(self, kind: bytes, position: int, count: int) -> None:
        last = self._events[-1] if self._events else None
        if last is not None and ((last[0], last[1]) == (kind, position)
                                 or len(self._events) >= MAX_DROPS):
            last[2] += count
        else:
            self._events.append([kind, position, count])

    def _tell(self) -> bool:
        """Everything new to the writer; False if the pipe has no room for all of it."""

        self._told_at = time.time_ns()
        if self._accepted != self._told:
            if not self._send(_DATA, self._accepted):
                return False
            self._told = self._accepted
        while self._events:
            if not self._send(*self._events[0]):
                return False
            self._events.pop(0)
        return True

    def _send(self, kind: bytes, position: int = 0, count: int = 0) -> bool:
        gain = self._source.rx_gain_db
        try:  # shorter than PIPE_BUF: all of it or nothing
            os.write(self._messages, _MESSAGE.pack(kind, position, count, time.time_ns(),
                                                   self._device_time,
                                                   math.nan if gain is None else gain))
        except BlockingIOError:
            return False
        return True

    def _read_credits(self) -> None:
        try:
            data = os.read(self._credits, _CREDIT.size * 4096)
        except BlockingIOError:
            return
        if data:
            self._ready = True
            self._consumed = _CREDIT.unpack(data[-_CREDIT.size:])[0]

    def _end(self, kind: bytes) -> bool:
        if self.closed:
            return True
        try:
            if not (self._tell() and self._send(kind)):
                return False
        except OSError:  # the writer has finished already
            pass
        self._close()
        return True

    def _close(self) -> None:
        if not self.closed:
            self.closed = True
            os.close(self._messages)
            os.close(self._credits)

    def end(self, kind: bytes) -> None:
        """Command thread: end the recording now, whether or not samples still arrive."""

        with self._lock:
            deadline = time.monotonic() + 0.2
            while not self._end(kind) and time.monotonic() < deadline:
                time.sleep(0.01)
            self._close()

    def release(self) -> None:
        """Command thread, after the end: give the ring back."""

        with self._lock:
            if self._ring is not None:
                self._ring.release()
                self._ring = None
                self._memory.close()


class IqRecorder:
    """At most one recording at a time.  Every method runs on the engine's command thread."""

    def __init__(self, sample_rate: float, *, buffer_s: float = BUFFER_S,
                 min_free_bytes: int = MIN_FREE_BYTES) -> None:
        self._sample_rate = float(sample_rate)
        self._buffer_s = buffer_s
        self._min_free_bytes = int(min_free_bytes)
        self._path = ""
        self._source: Any = None
        self._tap: IqTap | None = None
        self._writer: subprocess.Popen | None = None

    @property
    def writer_pid(self) -> int | None:
        return None if self._writer is None else self._writer.pid

    def start(self, path: object, seconds: object, source: Any) -> None:
        """Start recording ``source``; :class:`IqRefused` (nothing changed) if it cannot."""

        self.poll()
        if self._tap is not None:
            # The last one may be only writing its end (its JSON can say so 10 ms before the tap).
            self.finish(1.0 if self._tap.closed else 0.2)
        if self._writer is not None:
            raise IqRefused(f"already recording {self._path}")
        if not isinstance(path, str) or not os.path.isabs(path) or path.endswith("/"):
            raise IqRefused("path must be an absolute path without extension")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not (
            math.isfinite(seconds) and seconds > 0.0
        ):
            raise IqRefused(f"seconds must be a finite positive number, not {seconds!r}")
        if source is None:
            raise IqRefused("the radio is not running")
        if not hasattr(source, "set_iq_tap"):
            raise IqRefused("this transport cannot record IQ")
        if os.path.lexists(f"{path}.iq16") or os.path.lexists(f"{path}.json"):
            raise IqRefused(f"{path}.iq16 or .json exists already")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            free = shutil.disk_usage(os.path.dirname(path)).free
            if free < self._min_free_bytes:
                raise IqRefused(f"only {free / 1e9:.1f} GB free on the disk", "disk")
            self._launch(path, float(seconds), source)
        except OSError as error:
            raise IqRefused(f"{type(error).__name__}: {error}") from error

    def _launch(self, path: str, seconds: float, source: Any) -> None:
        rate = float(getattr(source, "actual_sample_rate", None) or self._sample_rate)
        gain = source.rx_gain_db
        record = new_record(seconds) | {
            "start_utc_ns": time.time_ns(), "sample_rate_hz": rate,
            "center_freq_hz": source.center_freq_hz,
            "rx_gain_db_start": gain, "rx_gain_db_end": gain,
        }
        size = min(int(self._buffer_s * rate) * 8, MAX_BUFFER_BYTES)
        size = max(size // mmap.PAGESIZE, 1) * mmap.PAGESIZE
        opened: list[int] = []
        memory = None
        try:
            output = os.open(f"{path}.iq16", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            opened.append(output)
            shared = _anonymous_memory(size)
            opened.append(shared)
            memory = mmap.mmap(shared, size)
            # Maps every page here and not chunk by chunk on the receive thread (keeps no GIL).
            np.frombuffer(memory, np.uint8)[::mmap.PAGESIZE] = 0
            messages_in, messages_out = os.pipe()
            opened += [messages_in, messages_out]
            credits_in, credits_out = os.pipe()
            opened += [credits_in, credits_out]
            for end in (messages_in, messages_out, credits_in):
                os.set_blocking(end, False)
            _widen_pipe(messages_out)
            write_json(path, record)
            config = {"path": path, "record": record, "output": output, "memory": shared,
                      "messages": messages_in, "credits": credits_out,
                      "min_free_bytes": self._min_free_bytes}
            # The file itself, not -m: the same code whatever sys.path says, and only NumPy to import.
            writer = subprocess.Popen(
                [sys.executable, "-P", str(Path(__file__).resolve()), json.dumps(config)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                pass_fds=(output, shared, messages_in, credits_out),
                start_new_session=True,  # a kill of the node's process group leaves it to finish
                env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
            )
        except BaseException:
            for descriptor in opened:
                os.close(descriptor)
            if memory is not None:
                memory.close()
            if opened:  # .iq16 is ours; the caller reports the refusal in a new JSON
                for suffix in (".iq16", ".json"):
                    Path(path + suffix).unlink(missing_ok=True)
            raise
        for descriptor in (output, shared, messages_in, credits_out):
            os.close(descriptor)
        self._path, self._source, self._writer = path, source, writer
        self._tap = IqTap(source, rate, seconds, memory, messages_out, credits_in)
        source.set_iq_tap(self._tap)

    def stop(self, kind: bytes = STOPPED) -> None:
        """End the recording if there is one; the writer finishes the files by itself."""

        if self._tap is not None:
            self._source.set_iq_tap(None)
            self._tap.end(kind)

    def poll(self) -> None:
        """Called now and then: clean up after a recording that has ended."""

        if self._writer is None:
            return
        code = self._writer.poll()
        if code is None:
            return
        self.stop(NODE_EXIT)  # already ended, unless the writer died
        tap = self._tap
        self._source = self._tap = self._writer = None
        if code != 0:
            self._report_dead_writer(code)
        tap.release()

    def finish(self, timeout: float, *, leave: bool = False) -> None:
        """Wait at most ``timeout`` for the writer of an ended recording; ``leave``: then forget it."""

        if self._writer is None:
            return
        try:
            self._writer.wait(timeout)
        except subprocess.TimeoutExpired:
            if leave:  # it still ends by itself, see _EXIT_DRAIN_S
                print(f"[iq] {self._path}: still being written", file=sys.stderr, flush=True)
                self._tap.release()
                self._source = self._tap = self._writer = None
            return
        self.poll()

    def _report_dead_writer(self, code: int) -> None:
        try:
            with open(f"{self._path}.json", encoding="utf-8") as handle:
                record = json.load(handle)
            if record["state"] == "recording":
                record |= {"state": "error", "end_utc_ns": time.time_ns(),
                           "reason": f"the IQ writer process ended with code {code}"}
                write_json(self._path, record)
        except (OSError, ValueError, KeyError) as error:
            print(f"[iq] {self._path}.json: {error}", file=sys.stderr, flush=True)


def _anonymous_memory(size: int) -> int:
    """A descriptor of ``size`` bytes of shared memory with no name: gone with its last user.

    (conda's Python has no ``os.memfd_create``.)  Allocated here, so that the receive thread does not
    pay for it page by page, and a lack of room is an OSError now rather than a SIGBUS later.
    """

    with tempfile.TemporaryFile(dir="/dev/shm", buffering=0) as handle:
        os.posix_fallocate(handle.fileno(), 0, size)
        return os.dup(handle.fileno())


def _widen_pipe(descriptor: int) -> None:
    """Room for a whole ring of small chunks; a smaller pipe only means earlier drops."""

    import fcntl

    try:
        fcntl.fcntl(descriptor, fcntl.F_SETPIPE_SZ, 1 << 20)
    except OSError:
        pass


# --------------------------------------------------------------------------
# the writer process
# --------------------------------------------------------------------------


class _Writer:
    def __init__(self, config: dict[str, Any]) -> None:
        self.path = config["path"]
        self.record = config["record"]
        self.rate = self.record["sample_rate_hz"]
        self.output = config["output"]
        self.messages, self.credits = config["messages"], config["credits"]
        self.min_free_bytes = config["min_free_bytes"]
        self.ring = np.frombuffer(mmap.mmap(config["memory"], 0), np.complex64)
        self.written = self.pending = 0
        self.synced = 0
        self.next_json = 0.0
        self.last_utc_ns: int | None = None

    def run(self) -> None:
        self._credit()
        # Counted from here: the receive thread offers nothing before the credit above.
        deadline = time.monotonic() + self.record["requested_s"] + _LATE_S
        end, rest = None, b""
        while end is None:
            overdue = time.monotonic() >= deadline  # before reading: what is in the pipe still counts
            if not overdue:
                select.select([self.messages], [], [], 0.2)
                time.sleep(0.02)  # a batch of chunks at a time
            data, gone = self._read()
            data = rest + data
            whole = len(data) - len(data) % _MESSAGE.size
            rest = data[whole:]
            for message in _MESSAGE.iter_unpack(data[:whole]):
                end = self._take(*message) or end
            if end is None:
                end = NODE_EXIT if gone else DURATION if overdue else None
            limit = time.monotonic() + _EXIT_DRAIN_S if end == NODE_EXIT else math.inf
            if not self._drain(limit):
                self._finish("done", "disk")
                return
        self._finish("error" if end == FAILED else "done", _REASONS[end])

    def _read(self) -> tuple[bytes, bool]:
        """(everything in the pipe, the other end is closed)"""

        parts = []
        while True:
            try:
                data = os.read(self.messages, 1 << 20)
            except BlockingIOError:
                return b"".join(parts), False
            if not data:
                return b"".join(parts), True
            parts.append(data)

    def _take(self, kind: bytes, position: int, count: int, utc_ns: int, device: float,
              gain: float) -> bytes | None:
        record = self.record
        if kind == _DATA:
            if self.last_utc_ns is None:
                record["start_utc_ns"] = utc_ns - round(position / self.rate * 1e9)
                record["start_device_time_s"] = None if math.isnan(device) else device
                record["rx_gain_db_start"] = None if math.isnan(gain) else gain
                self.next_json = 0.0
            self.last_utc_ns = utc_ns
            record["rx_gain_db_end"] = None if math.isnan(gain) else gain
            self.pending = position - self.written
        elif kind == _GAP:
            record["rx_samples_lost"] += count
            if len(record["rx_gaps"]) < MAX_DROPS:
                record["rx_gaps"].append({"sample_index": position, "count": count})
        elif kind == _DROP:
            self._dropped(position, count)
        else:
            return kind
        return None

    def _dropped(self, index: int, count: int) -> None:
        drops = self.record["drops"]
        self.record["samples_dropped"] += count
        if drops and drops[-1]["sample_index"] == index:  # still the same gap
            drops[-1]["count"] += count
        elif len(drops) < MAX_DROPS:
            drops.append({"sample_index": index, "count": count})

    def _drain(self, limit: float) -> bool:
        """Write what the ring holds; False when the disk is nearly full."""

        while True:
            if not self._tick():
                return False
            if not self.pending:
                return True
            if time.monotonic() > limit:
                self._dropped(self.written, self.pending)
                self.pending = 0
                return True
            tail = self.written % self.ring.size
            count = min(self.pending, _WRITE_SAMPLES, self.ring.size - tail)
            values = self.ring[tail:tail + count].view(np.float32) * np.float32(SCALE)
            np.clip(np.rint(values, out=values), -32768, 32767, out=values)
            block = memoryview(values.astype("<i2")).cast("B")
            while block:
                block = block[os.write(self.output, block):]
            self.written += count
            self.pending -= count
            self._credit()
            size = 4 * self.written
            if size - self.synced >= _WRITEBACK_BYTES:
                # Starts writing the new pages back and forgets the ones already on the disk: a
                # steady trickle, never a page cache full of dirty IQ that everybody waits for.
                os.posix_fadvise(self.output, 0, size, os.POSIX_FADV_DONTNEED)
                self.synced = size

    def _credit(self) -> None:
        try:
            os.write(self.credits, _CREDIT.pack(self.written))
        except BrokenPipeError:
            pass  # the receive thread has ended the recording

    def _tick(self) -> bool:
        now = time.monotonic()
        if now < self.next_json:
            return True
        self.next_json = now + _JSON_EVERY_S
        self._save()
        return shutil.disk_usage(os.path.dirname(self.path)).free >= self.min_free_bytes

    def _save(self) -> None:
        self.record["samples_written"] = self.written
        self.record["recorded_s"] = round(self.written / self.rate, 6)
        write_json(self.path, self.record)

    def _finish(self, state: str, reason: str) -> None:
        # First, so the receive thread is done with us by the time the JSON says so.
        messages, self.messages = self.messages, -1
        if messages >= 0:
            os.close(messages)
        self.record |= {"state": state, "reason": reason,
                        "end_utc_ns": self.last_utc_ns or time.time_ns()}
        self._save()


def _main() -> None:
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    writer = _Writer(json.loads(sys.argv[1]))
    try:
        writer.run()
    except Exception as error:
        writer._finish("error", f"{type(error).__name__}: {error}")


if __name__ == "__main__":
    _main()
