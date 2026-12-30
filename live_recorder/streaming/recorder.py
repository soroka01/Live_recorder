"""Recording a stream: `StreamRecorder` pipes it into ffmpeg, which cuts it into the numbered parts of a session; the
sessions being written are listed in the shared `RecordingRegistry` (core/registry.py)."""
from __future__ import annotations

import contextlib
import re
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Protocol

from ..core.logging_setup import LOG
from ..core.paths import safe_name
from ..core.process import NO_WINDOW, ffmpeg_exe
from ..core.registry import RecordingRegistry
from ..i18n import tr
from ..rooms import Room
from .tails import StreamTails

CHUNK_SIZE = 256 * 1024
FFMPEG_FLUSH_TIMEOUT = 20
FFMPEG_TERMINATE_TIMEOUT = 5
STDERR_TAIL_BYTES = 16 * 1024
STDERR_READ_BYTES = 4096
STDERR_JOIN_SECONDS = 2  # how long the stderr reader may take to finish once ffmpeg has exited
HELPER_TICK_SECONDS = 0.25  # how often the helper threads of a recording look at their flags (a stop request, a blocked write)
STALL_KILL_SECONDS = 10.0  # ffmpeg that still takes no data this long after a stop was requested is killed
WRITE_STALL_SECONDS = 180.0  # ONE write to ffmpeg that stays blocked this long, with no stop requested: ffmpeg is stuck, it is killed
SESSION_STAMP_FORMAT = "%Y.%m.%d-%H.%M.%S"  # in the names of a session's folder and files
_SESSION_STAMP_RE = re.compile(r"\d{4}\.\d{2}\.\d{2}-\d{2}\.\d{2}\.\d{2}$")
SEGMENT_SECONDS = 900  # the length of one part of a session (ffmpeg's -segment_time); whoever judges a part's length reads it here


def session_start(folder_name: str) -> float | None:
    """When a session started (unix time of the local clock): the stamp that ends the name of its folder; None if there is none."""
    match = _SESSION_STAMP_RE.search(folder_name)
    if match:
        with contextlib.suppress(ValueError):
            return datetime.strptime(match.group(), SESSION_STAMP_FORMAT).timestamp()
    return None


def recording_command(pattern: Path, segment_seconds: int) -> list[str]:
    """The ffmpeg that cuts the stream into the numbered parts of a session."""
    return [
        ffmpeg_exe(),
        "-hide_banner",
        "-loglevel", "warning",
        "-y",
        "-fflags", "+genpts",
        "-f", "mpegts",
        "-i", "pipe:0",
        "-map", "0:v:0?",
        "-map", "0:a:0?",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", str(segment_seconds),
        "-reset_timestamps", "1",
        "-segment_start_number", "1",
        "-segment_format", "mp4",
        str(pattern),
    ]


class _StderrTail:
    """Reads ffmpeg's stderr while it runs and keeps the end of it.

    The pipe must be emptied all the time: once it is full (a few KB on Windows, which a stream with timestamp
    warnings reaches within minutes) ffmpeg stops reading its input, and our write to its stdin stops with it.
    """

    def __init__(self, stream) -> None:
        self._stream = stream
        self._tail = bytearray()
        self._thread = threading.Thread(target=self._drain, name="ffmpeg-stderr", daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        try:
            while chunk := self._stream.read1(STDERR_READ_BYTES):
                self._tail += chunk
                del self._tail[:-STDERR_TAIL_BYTES]
        except (OSError, ValueError):
            pass

    def collect(self) -> bytes:
        """The end of the output, once ffmpeg has exited."""
        self._thread.join(timeout=STDERR_JOIN_SECONDS)
        if not self._thread.is_alive():
            self._stream.close()
        return bytes(self._tail)


def _finish_ffmpeg(process: subprocess.Popen, stderr: _StderrTail | None) -> bytes:
    """Wait for ffmpeg to finalize the current MP4, escalating terminate -> kill. Returns the end of its stderr."""
    try:
        process.wait(timeout=FFMPEG_FLUSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=FFMPEG_TERMINATE_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    return stderr.collect() if stderr is not None else b""


def session_paths(room: Room, room_dir: Path, stamp: str) -> tuple[Path, Path]:
    """The folder of one recording session and the pattern of the part files in it (`%03d` is the number of the part)."""
    base_name = safe_name(room.folder_name)
    session_dir = room_dir / f"{base_name}-{stamp}"
    return session_dir, session_dir / f"{base_name}-{stamp}-part%03d.mp4"


def _list_parts(session_dir: Path) -> list[Path]:
    """The session's parts that have content. A session that produced none leaves no folder behind."""
    parts = []
    for item in session_dir.glob("*.mp4"):
        try:
            if item.stat().st_size > 0:
                parts.append(item)
            else:
                item.unlink()  # ffmpeg opened a part and stopped before writing anything
        except FileNotFoundError:
            continue  # delivered and deleted by the uploader while we were looking
        except OSError:
            parts.append(item)  # cannot tell (locked by a scanner?): never count it as empty, never touch it
    if not parts:
        with contextlib.suppress(OSError):
            session_dir.rmdir()  # refuses unless the folder is empty
    return parts


class _SourceCloser:
    """Closes a stream reader exactly once, from whichever thread gets there first.

    streamlink's reader waits for its download threads (up to 20 s each) when it is closed, and a read may wait for
    the next piece of video just as long. So the closing never happens on the thread that finishes the MP4.
    """

    def __init__(self, source, name: str) -> None:
        self._source = source
        self._name = name
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._source.close()
        except Exception:
            LOG.debug("Closing the stream %s ended with an error", self._name, exc_info=True)


class Recorder(Protocol):
    """Records a stream into the room's folder until it ends or `stop_event` is set; returns how many files were written."""

    def record(self, room: Room, stream, stop_event: threading.Event, room_dir: Path) -> int: ...


class _Pump:
    """The data path of one recording: the stream reader -> ffmpeg's stdin, and the helper threads around it.

    The thread that calls `run` reads the stream and writes to ffmpeg. A stop watcher closes the stream reader the moment a stop is
    requested (a read would otherwise wait for the next piece of video for up to 20 s). A stall killer kills ffmpeg when it stops
    taking data: a write to a stalled ffmpeg never returns and closing the reader does not help, but killing the process makes the
    write fail, and `run` already ends on that. Both cases are judged by how long ONE write has been blocked (`write_started`), so
    a pause of the stream (the pump waiting in a read) is never taken for a stall: `stall_kill_seconds` after a stop was requested,
    and `write_stall_seconds` when nobody asked for a stop (ffmpeg stuck while the room shows RECORDING).
    """

    def __init__(self, recorder: StreamRecorder, room: Room, process: subprocess.Popen, stop_event: threading.Event) -> None:
        self._recorder = recorder
        self._room = room
        self._process = process
        self._stop_event = stop_event
        self.done = threading.Event()  # the pump has finished: the helper threads end
        self.write_started: float | None = None  # when the write that may be blocking now began (None: no write is in progress)
        self.stalled = False  # the write watchdog killed ffmpeg
        self.bytes_written = 0

    def start_helpers(self, closer: _SourceCloser) -> None:
        threading.Thread(target=self._watch_stop, args=(closer,), name=f"stop-{self._room.room_id}", daemon=True).start()
        threading.Thread(target=self._kill_if_stalled, name=f"stall-{self._room.room_id}", daemon=True).start()

    def _watch_stop(self, closer: _SourceCloser) -> None:
        while not self.done.is_set():
            if self._stop_event.wait(HELPER_TICK_SECONDS):
                closer.close()
                return

    def _kill_if_stalled(self) -> None:
        stop_deadline: float | None = None
        while not self.done.wait(HELPER_TICK_SECONDS):
            now = time.monotonic()
            if stop_deadline is None and self._stop_event.is_set():
                stop_deadline = now + self._recorder.stall_kill_seconds  # (read when the stop is noticed)
            started = self.write_started
            if started is None:
                continue
            if stop_deadline is not None:
                if now >= stop_deadline:
                    LOG.warning("FFmpeg does not take data after the stop, the process is being killed: room=%s", self._room.folder_name)
                    self._kill()
                    return
            elif now - started >= self._recorder.write_stall_seconds:
                LOG.warning("FFmpeg has not taken data for %.0f s, the process is being killed: room=%s", now - started, self._room.folder_name)
                self.stalled = True
                self._kill()
                if self._recorder.on_stall is not None:
                    self._recorder.on_stall(self._room)
                return

    def _kill(self) -> None:
        with contextlib.suppress(OSError):
            self._process.kill()

    def run(self, source, tail) -> None:
        """Copy the stream into ffmpeg until it ends, a stop is requested or a read or write fails (OSError, ValueError)."""
        stdin = self._process.stdin
        assert stdin is not None
        while not self._stop_event.is_set():
            chunk = source.read(CHUNK_SIZE)
            if not chunk:
                break
            self.write_started = time.monotonic()
            try:
                stdin.write(chunk)
            finally:
                self.write_started = None
            tail.feed(chunk)
            self.bytes_written += len(chunk)

    def finish(self, stderr_tail: _StderrTail | None) -> bytes:
        """End the helpers, close ffmpeg's input and wait for it to finalize the MP4; returns the end of its stderr."""
        self.done.set()
        stdin = self._process.stdin
        if stdin is not None:
            try:
                stdin.close()
            except OSError:
                pass
            self._process.stdin = None
        return _finish_ffmpeg(self._process, stderr_tail)  # the MP4 is safe as soon as this returns


class StreamRecorder:
    """Pipes an HLS stream into ffmpeg. The sessions it writes are listed in `registry`, the end of the stream goes to `tails`."""

    def __init__(
        self,
        registry: RecordingRegistry,
        tails: StreamTails,
        segment_seconds: int = SEGMENT_SECONDS,
        *,
        stall_kill_seconds: float = STALL_KILL_SECONDS,
        write_stall_seconds: float = WRITE_STALL_SECONDS,
    ) -> None:
        self.registry = registry
        self.tails = tails
        self.segment_seconds = segment_seconds
        self.stall_kill_seconds = stall_kill_seconds  # read when a stop is requested: ffmpeg that still takes no data this long is killed
        self.write_stall_seconds = write_stall_seconds  # read all the time: ONE write blocked this long, with no stop requested, kills ffmpeg
        self.on_stall: Callable[[Room], None] | None = None  # told when the write watchdog killed ffmpeg (the monitor adds a line to its feed)

    def record(self, room: Room, stream, stop_event: threading.Event, room_dir: Path) -> int:
        """Pipe an HLS stream into ffmpeg until it ends or `stop_event` is set; return files written. The recordings go
        into `room_dir`, the folder of the room."""
        stamp = datetime.now().strftime(SESSION_STAMP_FORMAT)
        session_dir, pattern = session_paths(room, room_dir, stamp)
        session_dir.mkdir(parents=True, exist_ok=True)
        try:
            return self._record_session(room, stream, stop_event, session_dir, pattern)
        except BaseException:
            _list_parts(session_dir)  # the stream could not be opened, ffmpeg did not start: no empty folder is left behind
            raise

    def _record_session(self, room: Room, stream, stop_event: threading.Event, session_dir: Path, pattern: Path) -> int:
        # Everything is made inside the try and the finally frees only what exists: ffmpeg that was started is always finished,
        # whatever fails after it (the stderr reader, the stream, a write); a failed start leaves nothing registered.
        process: subprocess.Popen | None = None
        stderr_tail: _StderrTail | None = None
        pump: _Pump | None = None
        closer: _SourceCloser | None = None
        tail = None
        registered = False
        error_text = ""
        retired = 0  # parts of this session that the uploader has already delivered and deleted
        stderr = b""
        try:
            process = subprocess.Popen(
                recording_command(pattern, self.segment_seconds),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=NO_WINDOW,
            )
            pump = _Pump(self, room, process, stop_event)
            stderr_tail = _StderrTail(process.stderr)
            tail = self.tails.begin(room.key)  # the end of the stream, for the dashboard's previews
            self.registry.add(session_dir)
            registered = True
            LOG.info("FFmpeg started: room=%s pid=%s pattern=%s", room.folder_name, process.pid, pattern)
            try:
                source = stream.open()
                closer = _SourceCloser(source, room.folder_name)
                pump.start_helpers(closer)
                pump.run(source, tail)
            except (OSError, ValueError) as exc:  # BrokenPipeError is a subclass; ValueError: a reader closed under our feet
                error_text = str(exc)
        finally:
            if pump is not None:
                pump.done.set()
            if tail is not None:
                self.tails.end(room.key, tail)
            try:
                if pump is not None:
                    stderr = pump.finish(stderr_tail)
            finally:
                if registered:
                    retired = self.registry.remove(session_dir)
                if closer is not None:
                    threading.Thread(target=closer.close, name=f"close-{room.room_id}", daemon=True).start()
            if process is not None and process.returncode and not stop_event.is_set():
                lines = stderr.decode("utf-8", errors="replace").strip().splitlines()
                error_text = lines[-1] if lines else error_text or tr("ffmpeg: exit code {code}", code=process.returncode)
            if stderr:
                LOG.debug("FFmpeg stderr for %s:\n%s", room.folder_name, stderr.decode("utf-8", errors="replace"))
        if pump.stalled:
            error_text = tr("ffmpeg stopped taking data and was killed")

        files = _list_parts(session_dir)
        if error_text and not stop_event.is_set():
            if not files and not retired:
                raise RuntimeError(error_text)
            LOG.warning("FFmpeg ended with an error after %d file(s): room=%s: %s", len(files) + retired, room.folder_name, error_text)
        produced = len(files) + retired
        LOG.info(
            "FFmpeg finished: room=%s code=%s bytes=%s files=%s (already uploaded and deleted: %s) stopped=%s",
            room.folder_name, process.returncode, pump.bytes_written, produced, retired, stop_event.is_set(),
        )
        return produced
