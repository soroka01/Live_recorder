"""Live view of a room in the browser: the stream is re-wrapped by ffmpeg into fragmented MP4 that a <video> plays.

The video is copied, not re-encoded (almost no load); only the sound is turned into AAC so it always plays. If a stream
does not play that way, "compatible" mode re-encodes the video to a small H.264. A view reads its own copy of the
stream, so recording is never touched. A few views at most, each ends when the page goes away or after half an hour.
Its limits are `LiveViewTiming`, defined here next to their only user.
"""
from __future__ import annotations

import contextlib
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from .core.errors import message_of
from .core.logging_setup import LOG
from .core.process import NO_WINDOW, ffmpeg_exe
from .i18n import localize, mark, tr
from .rooms import Room
from .streaming.recorder import CHUNK_SIZE

READ_SIZE = 64 * 1024
PROCESS_WAIT_SECONDS = 5  # a killed ffmpeg is given this long to be gone
MODES = ("copy", "transcode")
SHUTTING_DOWN = mark("The program is shutting down")  # a template: shown with tr(SHUTTING_DOWN)


@dataclass(frozen=True)
class LiveViewTiming:
    max_sessions: int = 2
    max_seconds: float = 30 * 60
    idle_seconds: float = 20.0  # ffmpeg says nothing for this long: the source has stalled and the view ends
    watch_interval_seconds: float = 2.0


class LiveViewError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.CONFLICT) -> None:
        super().__init__(message)
        self.status = int(status)


def preview_command(mode: str) -> list[str]:
    """The ffmpeg that turns a stream into the fragmented MP4 that a browser plays."""
    video = ["-c:v", "copy"] if mode == "copy" else [
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-vf", "scale=-2:480", "-g", "30",
        "-b:v", "1200k", "-pix_fmt", "yuv420p",
    ]
    return [
        ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
        "-fflags", "+genpts+nobuffer", "-analyzeduration", "1000000", "-probesize", "1000000",
        "-f", "mpegts", "-i", "pipe:0",
        "-map", "0:v:0?", "-map", "0:a:0?", *video, "-c:a", "aac", "-b:a", "96k", "-ac", "2",
        "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-flush_packets", "1", "pipe:1",
    ]


class LiveView:
    """One running view: the stream goes into ffmpeg, the MP4 comes out of `read()`."""

    def __init__(self, key: str, source: Any, mode: str, manager: "LiveViewManager") -> None:
        self.key = key
        self.mode = mode
        self.started = time.monotonic()
        self._source = source
        self._manager = manager
        self._closed = threading.Event()
        self._close_lock = threading.Lock()  # the check and the set of `_closed` are one step
        self._last_output = time.monotonic()
        try:
            self._process = subprocess.Popen(
                preview_command(mode), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
        except OSError as exc:
            self._close_source()
            raise LiveViewError(tr("could not start ffmpeg: {error}", error=exc), HTTPStatus.INTERNAL_SERVER_ERROR) from exc
        self._pump_thread = threading.Thread(target=self._pump, name=f"preview-{key}", daemon=True)
        self._pump_thread.start()
        threading.Thread(target=self._watch, name=f"preview-watch-{key}", daemon=True).start()

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.started > self._manager.timing.max_seconds

    def _watch(self) -> None:
        """Ends a view that ran out of time or whose source stalled. The reader of the view cannot do it: it is the
        one that waits for the next piece of video, and a page that has gone away is only noticed on a write."""
        while not self._closed.wait(self._manager.timing.watch_interval_seconds):
            if self.expired or time.monotonic() - self._last_output > self._manager.timing.idle_seconds:
                LOG.info("Live view of room %s closed: %s", self.key, "time ran out" if self.expired else "the stream went silent")
                self.close()
                return

    def _pump(self) -> None:
        stdin = self._process.stdin
        try:
            while not self._closed.is_set():
                chunk = self._source.read(CHUNK_SIZE)
                if not chunk:
                    break
                stdin.write(chunk)
        except (OSError, ValueError):
            pass
        except Exception:
            LOG.exception("Live view %s: error reading the stream", self.key)
        finally:
            with contextlib.suppress(OSError, ValueError):
                stdin.close()

    def read(self) -> bytes:
        """The next piece of the MP4; b"" when the stream or the view is over."""
        if self._closed.is_set():
            return b""
        try:
            data = self._process.stdout.read1(READ_SIZE)
        except (OSError, ValueError):
            return b""
        if data:
            self._last_output = time.monotonic()
        return data

    def _close_source(self) -> None:
        with contextlib.suppress(Exception):
            self._source.close()

    def close(self) -> None:
        with self._close_lock:
            if self._closed.is_set():
                return
            self._closed.set()
        with contextlib.suppress(OSError):
            self._process.kill()
        # Closing a stream reader can take a long time (streamlink joins its threads, up to 20 s each): in the
        # background, so that closing a view (or the whole exit) never waits for it.
        threading.Thread(target=self._close_source, name=f"preview-close-{self.key}", daemon=True).start()
        try:
            self._process.wait(timeout=PROCESS_WAIT_SECONDS)
        except Exception:
            pass
        else:
            with contextlib.suppress(Exception):
                self._process.stdout.close()  # the pipe the page was reading: it does not stay open until the garbage collector
        self._manager.forget(self)
        LOG.info("Live view of room %s ended (%.0f s)", self.key, time.monotonic() - self.started)


class LiveViewManager:
    def __init__(self, open_stream: Callable[[Room], Any], timing: LiveViewTiming = LiveViewTiming()) -> None:
        self._open_stream = open_stream
        self.timing = timing
        self._lock = threading.Lock()
        self._active: list[LiveView] = []
        self._pending = 0  # views being set up: counted against the limit already
        self._closed = False  # close_all() ran: the program is exiting and no view may be started any more
        self._last_error: dict[str, str] = {}  # (Msg: kept as said, rendered when asked for)

    @property
    def active(self) -> int:
        with self._lock:
            return len(self._active)

    @property
    def max_sessions(self) -> int:
        return self.timing.max_sessions

    def last_error(self, key: str) -> str:
        with self._lock:
            return localize(self._last_error.get(key, ""))  # (kept as it was said: shown in the language of the asker)

    def open(self, room: Room, mode: str = "copy") -> LiveView:
        if mode not in MODES:
            raise LiveViewError(tr("unknown mode"), HTTPStatus.BAD_REQUEST)
        with self._lock:
            if self._closed:
                raise LiveViewError(tr(SHUTTING_DOWN))
            if len(self._active) + self._pending >= self.timing.max_sessions:
                message = tr("Live views already running: {count}. Close one of them.", count=len(self._active) + self._pending)
                self._last_error[room.key] = message
                raise LiveViewError(message, HTTPStatus.TOO_MANY_REQUESTS)
            self._pending += 1
        view: LiveView | None = None
        try:
            source = self._open_stream(room)
            view = LiveView(room.key, source.open(), mode, self)
        except LiveViewError as exc:
            self._fail(room, message_of(exc))
            raise
        except Exception as exc:
            LOG.exception("Live view %s: could not open the stream", room.folder_name)
            message = tr("could not open the stream ({reason})", reason=type(exc).__name__)
            self._fail(room, message)
            raise LiveViewError(message, HTTPStatus.BAD_GATEWAY) from exc
        with self._lock:
            self._pending -= 1  # set-up is over: from now on the view counts as active, with no gap in between
            refused = self._closed
            if not refused:
                self._active.append(view)
                self._last_error.pop(room.key, None)
        if refused:  # close_all() ran while this view was being set up: nobody else would close it
            view.close()
            raise LiveViewError(tr(SHUTTING_DOWN))
        LOG.info("Live view of room %s started (mode %s)", room.folder_name, mode)
        return view

    def _fail(self, room: Room, message: str) -> None:
        with self._lock:
            self._pending -= 1
            self._last_error[room.key] = message

    def forget(self, view: LiveView) -> None:
        """A view has ended: it no longer counts against the limit."""
        with self._lock:
            if view in self._active:
                self._active.remove(view)

    def close_all(self) -> None:
        """Ends every view and refuses new ones for good (it is the exit of the program)."""
        with self._lock:
            self._closed = True
            active = list(self._active)
        for view in active:
            view.close()
