"""Clips and pictures of the rooms for the web dashboard, cut from the stream that is being recorded.

Every few minutes a low-priority ffmpeg reads the tail of a recording room's stream (`streaming/tails.py`) and makes:
- a short silent clip of the last seconds that the room's tile plays in a loop (only while somebody looks at the page);
- the last frame, the picture of the tile of a room that is on air and the poster of a room that is not;
- one more frame from a random place of the tail, added to the room's gallery, so that a room that is not on air shows
  several moments of its broadcasts and not only the last one.
Nothing is requested from BIGO and the recording is never touched. The files stay on disk between runs.

Layout under the previews folder (names come from `_safe`):
    <name>.jpg              the latest still
    <name>/clip-<ms>.mp4    the clip (its name is its version: a file is never replaced while a browser may read it)
    <name>/<slot>.jpg       the gallery, GALLERY_SIZE slots
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import random
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .core.logging_setup import LOG
from .core.process import NO_WINDOW, ffmpeg_exe
from .streaming.tails import PACKET, StreamTails

CLIP_BOX = "480:480"  # a clip fits into this square, whatever the shape of the stream (BIGO is mostly 9:16)
STILL_BOX = "360:640"
MIN_STILL_BYTES = 600_000  # a tail shorter than this has no picture worth showing yet
MIN_CLIP_BYTES = 1_500_000
MIN_FRAME_BYTES = 6_000  # a smaller JPEG is a black or a flat picture, not worth a place in the gallery
MIN_CLIP_OUTPUT_BYTES = 2_000  # what ffmpeg wrote is a clip only if it is larger than this ...
MIN_STILL_OUTPUT_BYTES = 500  # ... and a picture only if it is larger than this
GALLERY_SIZE = 8
GALLERY_START = 3  # frames taken at once for a gallery that has fewer than this many
JOB_TIMEOUT_SECONDS = 60.0
PASS_SECONDS = 3.0
JOBS_PER_PASS = 8
RETRY_AFTER_FAILURE_SECONDS = 120.0
KEEP_CLIP_AFTER_RECORDING_SECONDS = 900.0  # a short break is not the end of a broadcast
KEPT_CLIPS = 2  # the newest and the one a browser may still be fetching
VIEWER_GRACE_SECONDS = 300.0  # the page counts as being looked at this long after its last visible poll
STOP_WAIT_SECONDS = 3.0
LOW_PRIORITY = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)

_CLIP_FILE = re.compile(r"clip-(\d+)\.mp4")
_SLOT_FILE = re.compile(r"(\d+)\.jpg")


def _safe(key: str) -> str:
    """A file-name part. A key that had to be altered gets a hash, so two of them never collide."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", key)[:80]
    return f"r_{cleaned}" + (f"-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:8]}" if cleaned != key else "")


@dataclass
class Snap:
    """What exists for one room (`*_at` are wall-clock times of the last successful job, kept in memory only)."""

    still: float | None = None  # modification time of the latest still
    clip: int | None = None  # version (milliseconds) of the newest clip
    frames: int = 0  # filled gallery slots; they are always 0..frames-1
    frames_ts: int = 0  # version of the gallery: changes whenever a frame is replaced
    still_at: float = 0.0
    clip_at: float = 0.0
    failed_at: float = 0.0  # monotonic time of the last failed job (0: none); the other `*_at` are wall-clock


class SnapshotService:
    def __init__(
        self,
        directory: Path,
        tails: StreamTails,
        known: Callable[[], list[str]],
        *,
        clip_seconds: int,
        refresh_seconds: float,
        rng: random.Random | None = None,
    ) -> None:
        self.directory = directory
        self.clip_seconds = max(0, int(clip_seconds))  # 0: no clips, pictures only
        self.refresh_seconds = max(30.0, refresh_seconds)
        self._tails = tails
        self._known = known  # the keys of the rooms in the list
        self._viewed_at = -VIEWER_GRACE_SECONDS  # monotonic time of the last poll from a page that is on screen
        self._random = rng or random.Random()
        self._lock = threading.Lock()
        self._index: dict[str, Snap] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None
        self._ffmpeg = ffmpeg_exe()

    # --- names ----------------------------------------------------------------------------------------------
    def still_path(self, key: str) -> Path:
        return self.directory / f"{_safe(key)}.jpg"

    def _folder(self, key: str) -> Path:
        return self.directory / _safe(key)

    def clip_path(self, key: str, version: int) -> Path:
        return self._folder(key) / f"clip-{version}.mp4"

    def frame_path(self, key: str, slot: int) -> Path:
        return self._folder(key) / f"{slot}.jpg"

    def touch(self) -> None:
        """A page that is on screen is asking for the state: clips are worth making for it."""
        self._viewed_at = time.monotonic()

    def _watched(self) -> bool:
        return time.monotonic() - self._viewed_at < VIEWER_GRACE_SECONDS

    def view(self, key: str) -> Snap | None:
        with self._lock:
            entry = self._index.get(key)
            return Snap(entry.still, entry.clip, entry.frames, entry.frames_ts) if entry else None

    # --- lifecycle ------------------------------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="snapshots", daemon=True)
            self._thread.start()

    def request_stop(self) -> None:
        """End the work without waiting for it: no new job starts and the running ffmpeg is killed."""
        self._stop.set()
        process = self._process
        if process is not None:
            with contextlib.suppress(OSError):
                process.kill()

    def stop(self) -> None:
        self.request_stop()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=STOP_WAIT_SECONDS)

    def forget(self, key: str) -> None:
        """The room was removed: its pictures go with it."""
        with self._lock:
            self._index.pop(key, None)
        self._erase(key)

    def _erase(self, key: str) -> None:
        with contextlib.suppress(OSError):
            self.still_path(key).unlink()
        shutil.rmtree(self._folder(key), ignore_errors=True)

    def _scan(self) -> None:
        """Finds what the previous run left: the pictures belong to the rooms, not to the process."""
        self.directory.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.directory / "work", ignore_errors=True)  # a job the previous run did not live to finish
        for leftover in self.directory.glob("*.tmp.jpg"):
            with contextlib.suppress(OSError):
                leftover.unlink()
        known = self._known()
        self._remove_strangers(known)
        for key in known:
            entry = Snap()
            with contextlib.suppress(OSError):
                entry.still = self.still_path(key).stat().st_mtime
                entry.still_at = entry.still
            try:
                names = os.listdir(self._folder(key))
            except OSError:
                names = []
            for name in [name for name in names if ".tmp." in name]:
                with contextlib.suppress(OSError):
                    (self._folder(key) / name).unlink()
                names.remove(name)
            clips = sorted(int(m[1]) for name in names if (m := _CLIP_FILE.fullmatch(name)))
            if clips:
                entry.clip = clips[-1]
                entry.clip_at = clips[-1] / 1000
            slots = {int(m[1]) for name in names if (m := _SLOT_FILE.fullmatch(name))}
            entry.frames = next((n for n in range(GALLERY_SIZE + 1) if n not in slots), GALLERY_SIZE)  # the unbroken run 0..n-1
            with contextlib.suppress(OSError):
                entry.frames_ts = int(max((self.frame_path(key, n).stat().st_mtime for n in range(entry.frames)), default=0) * 1000)
            if entry.still is not None or entry.clip is not None or entry.frames:
                with self._lock:
                    self._index[key] = entry
        with self._lock:
            current = set(self._known())  # a room removed while the folders were read has nothing left to show
            for key in [key for key in self._index if key not in current]:
                del self._index[key]

    def _remove_strangers(self, known: list[str]) -> None:
        """Pictures and folders (`r_*`) of rooms that are not in the list any more (removed while the program was not running)."""
        wanted = {_safe(key) for key in known}
        for item in self.directory.glob("r_*"):
            if item.is_dir():
                if item.name not in wanted:
                    shutil.rmtree(item, ignore_errors=True)
            elif item.suffix == ".jpg" and item.stem not in wanted:
                with contextlib.suppress(OSError):
                    item.unlink()

    # --- rounds ---------------------------------------------------------------------------------------------
    def _run(self) -> None:
        try:
            self._scan()
        except Exception:
            LOG.exception("Previews: could not read the folder %s", self.directory)
        while not self._stop.wait(PASS_SECONDS):
            try:
                self._round()
            except Exception:
                LOG.exception("Previews: error in a pass")

    def _round(self) -> None:
        now = time.time()
        clips_wanted = self.clip_seconds > 0 and self._watched()
        known = set(self._known())
        recording = {key for key in self._tails.keys() if key in known}
        due: list[tuple[float, str, bool]] = []
        for key in recording:
            tail = self._tails.get(key)
            if tail is None:
                continue
            with self._lock:
                entry = self._index.setdefault(key, Snap())
                failed_at, still_at, clip_at = entry.failed_at, entry.still_at, entry.clip_at
            size = tail.size
            if (failed_at and time.monotonic() - failed_at < RETRY_AFTER_FAILURE_SECONDS) or size < MIN_STILL_BYTES:
                continue
            clip_due = clips_wanted and size >= MIN_CLIP_BYTES and now - clip_at >= self.refresh_seconds
            if clip_due or now - still_at >= self.refresh_seconds:
                due.append((clip_at if clip_due else still_at, key, clip_due))
        due.sort()  # the stalest first
        for _, key, with_clip in due[:JOBS_PER_PASS]:
            if self._stop.is_set():
                return
            self._make(key, with_clip)
        self._drop_old_clips(now, recording)

    def _drop_old_clips(self, now: float, recording: set[str]) -> None:
        with self._lock:
            gone = [key for key, entry in self._index.items()
                    if entry.clip is not None and key not in recording and now - entry.clip / 1000 >= KEEP_CLIP_AFTER_RECORDING_SECONDS]
        for key in gone:
            self._remove_clips(key, keep=0)
            with self._lock:
                if key in self._index:
                    self._index[key].clip = None

    def _remove_clips(self, key: str, keep: int) -> None:
        """Deletes the clips of a room but the newest `keep` (a file that cannot be deleted now is deleted next time)."""
        try:
            found = sorted((int(m[1]), name) for name in os.listdir(self._folder(key)) if (m := _CLIP_FILE.fullmatch(name)))
        except OSError:
            return
        for _, name in found[: max(0, len(found) - keep)]:
            with contextlib.suppress(OSError):
                (self._folder(key) / name).unlink()

    # --- one room -------------------------------------------------------------------------------------------
    def _make(self, key: str, with_clip: bool) -> None:
        tail = self._tails.get(key)
        snapshot = tail.snapshot() if tail is not None else None
        with self._lock:
            entry = self._index.get(key)
        if entry is None or snapshot is None or len(snapshot.data) < (MIN_CLIP_BYTES if with_clip else MIN_STILL_BYTES):
            return
        work = self.directory / "work" / f"{_safe(key)}.ts"
        try:
            work.parent.mkdir(parents=True, exist_ok=True)
            self._folder(key).mkdir(parents=True, exist_ok=True)  # it may have been deleted while the room is recorded
            work.write_bytes(snapshot.data)
            made = self._cut_clip(key, work, entry) if with_clip else self._cut_still(key, work)
            if not made:
                entry.failed_at = time.monotonic()
                return
            now = time.time()
            entry.still_at = now
            entry.still = self.still_path(key).stat().st_mtime
            if with_clip:
                entry.clip_at = now
            for _ in range(GALLERY_START if entry.frames < GALLERY_START else 1):
                self._add_frame(key, work, entry, len(snapshot.data))
        except Exception:
            entry.failed_at = time.monotonic()
            if not self._stop.is_set():
                LOG.exception("The preview of room %s failed", key)
        finally:
            with contextlib.suppress(OSError):
                work.unlink()
            gone = key not in self._known()
            with self._lock:
                removed = self._index.get(key) is not entry
                if gone and not removed:
                    del self._index[key]  # the round put it back after the room had been forgotten
            if removed or gone:  # the room was removed while the job ran (or before it began): do not leave its files behind
                self._erase(key)

    def _cut_clip(self, key: str, source: Path, entry: Snap) -> bool:
        """The last seconds of the tail as a clip, and its last frame as the still, from one pass over the file.

        If the end of a short tail cannot be found by its length, the clip is cut from the start of it instead.
        """
        return self._cut_clip_from(key, source, entry, seek=True) or self._cut_clip_from(key, source, entry, seek=False)

    def _cut_clip_from(self, key: str, source: Path, entry: Snap, *, seek: bool) -> bool:
        version = int(time.time() * 1000)
        clip, clip_temp = self.clip_path(key, version), self._folder(key) / f"clip-{version}.tmp.mp4"
        still = self.still_path(key)
        still_temp = still.with_name(still.stem + ".tmp.jpg")
        seconds = str(self.clip_seconds)
        command = [
            self._ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            *(["-sseof", f"-{seconds}"] if seek else []), "-t", seconds, "-i", str(source),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"fps=15,scale={CLIP_BOX}:force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-f", "mp4", str(clip_temp),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"fps=1,scale={STILL_BOX}:force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-q:v", "5", "-update", "1", "-f", "image2", str(still_temp),
        ]
        try:
            if not self._ffmpeg_ok(command):
                return False
            if not (clip_temp.is_file() and clip_temp.stat().st_size > MIN_CLIP_OUTPUT_BYTES and still_temp.is_file() and still_temp.stat().st_size > MIN_STILL_OUTPUT_BYTES):
                return False
            os.replace(clip_temp, clip)
            entry.clip = version
            with contextlib.suppress(OSError):  # a picture that is being read right now stays as it was
                os.replace(still_temp, still)
        except OSError:
            return False
        finally:
            for leftover in (clip_temp, still_temp):
                with contextlib.suppress(OSError):
                    leftover.unlink()
        self._remove_clips(key, keep=KEPT_CLIPS)
        return True

    def _cut_still(self, key: str, source: Path) -> bool:
        still = self.still_path(key)
        temp = still.with_name(still.stem + ".tmp.jpg")
        command = [
            self._ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-sseof", "-3", "-i", str(source), "-an", "-sn", "-dn", "-frames:v", "1",
            "-vf", f"scale={STILL_BOX}:force_original_aspect_ratio=decrease:force_divisible_by=2", "-q:v", "5", str(temp),
        ]
        try:
            if self._ffmpeg_ok(command) and temp.is_file() and temp.stat().st_size > MIN_STILL_OUTPUT_BYTES:
                os.replace(temp, still)
                return True
            return False
        except OSError:
            return False
        finally:
            with contextlib.suppress(OSError):
                temp.unlink()

    def _add_frame(self, key: str, source: Path, entry: Snap, size: int) -> None:
        """One frame from a random place of the tail into the gallery (a random old one is replaced once it is full)."""
        slot = entry.frames if entry.frames < GALLERY_SIZE else self._random.randrange(GALLERY_SIZE)
        target = self.frame_path(key, slot)
        temp = target.with_name(f"{slot}.tmp.jpg")
        try:
            for _ in range(2):  # a black or flat frame is not kept: one more try at another place
                offset = int(size * self._random.uniform(0.05, 0.85)) // PACKET * PACKET
                command = [
                    self._ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-skip_initial_bytes", str(offset), "-i", str(source), "-an", "-sn", "-dn", "-frames:v", "1",
                    "-vf", f"scale={STILL_BOX}:force_original_aspect_ratio=decrease:force_divisible_by=2", "-q:v", "4", str(temp),
                ]
                if self._ffmpeg_ok(command) and temp.is_file() and temp.stat().st_size >= MIN_FRAME_BYTES:
                    os.replace(temp, target)
                    entry.frames = max(entry.frames, slot + 1)
                    entry.frames_ts = int(time.time() * 1000)
                    return
        except OSError:
            return
        finally:
            with contextlib.suppress(OSError):
                temp.unlink()

    def _ffmpeg_ok(self, command: list[str]) -> bool:
        if self._stop.is_set():
            return False
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW | LOW_PRIORITY,
            )
        except OSError:
            return False
        self._process = process
        try:
            if self._stop.is_set():  # stop() ran between the check and the assignment: nobody else kills this one
                process.kill()
            try:
                process.wait(timeout=JOB_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                return False
            return process.returncode == 0
        finally:
            if process.poll() is None:
                with contextlib.suppress(OSError):
                    process.kill()
                with contextlib.suppress(Exception):
                    process.wait(timeout=5)
            self._process = None
