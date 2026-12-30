"""When every room was last on air and for how long it has been on air without a break; the order of the rooms follows.

The picture is kept in memory and written to `data/activity.json` every half minute, so it survives a restart. For rooms
that have no entry yet (the first start, a room added later) it is taken from what the recorder left behind: the upload
journal and the recordings folder.
"""
from __future__ import annotations

import contextlib
import json
import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .core.atomic import write_atomic
from .core.logging_setup import LOG
from .core.paths import AppPaths
from .core.vocabulary import KIND_CHECKING, KIND_FINISHED, KIND_NO_STREAM, KINDS_RECORDED
from .delivery.journal import UploadJournal
from .rooms import Room

GAP_SECONDS = 180.0  # a pause shorter than this is the same broadcast: the stream dropped, it did not end
FLUSH_SECONDS = 30.0
LIVE_KINDS = KINDS_RECORDED  # a room being recorded; the order puts the longest broadcast first
ONLINE_KIND = KIND_NO_STREAM  # on air, but BIGO gives no public stream: it is shown right after the recorded ones
GRACE_KINDS = (KIND_FINISHED, KIND_CHECKING)  # the stream dropped and is picked up again within seconds: the room keeps its place


@dataclass
class _Entry:
    last: float  # the last moment the room was seen on air
    since: float | None = None  # the start of the broadcast that is on now (None: unknown)


def display_key(kind: str, live_since: float | None, last_live: float | None, name: str) -> tuple[int, float, str]:
    """The sort key of a room. Recorded rooms first, the longest broadcast on top; then the other rooms that are on air
    the same way; then everybody else from the one seen most recently down to the one seen longest ago, never seen last."""
    label = name.casefold()
    if kind in LIVE_KINDS or (kind in GRACE_KINDS and live_since is not None):  # live_since: it was on air a moment ago
        return 0, live_since if live_since is not None else math.inf, label
    if kind == ONLINE_KIND:
        return 1, live_since if live_since is not None else math.inf, label
    return 2, -last_live if last_live is not None else math.inf, label


def folder_last_recorded(room_dir: Path) -> float | None:
    newest: float | None = None
    with contextlib.suppress(OSError):
        for item in room_dir.rglob("*.mp4"):
            with contextlib.suppress(OSError):
                moment = item.stat().st_mtime
                newest = moment if newest is None else max(newest, moment)
    return newest


class Activity:
    def __init__(self, paths: AppPaths, clock: Callable[[], float] = time.time) -> None:
        self.paths = paths
        self._clock = clock
        self._seeded: set[str] = set()  # the rooms that were looked up already: a room nothing is known about is not looked up again
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()  # one write of the file at a time: they would fight over the temporary file
        self._entries: dict[str, _Entry] = {}
        self._dirty = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._load()

    # --- file ---------------------------------------------------------------------------------------------
    def _load(self) -> None:
        try:
            raw = json.loads(self.paths.activity_file.read_text(encoding="utf-8"))
            self._entries = {
                str(key): _Entry(float(item["last"]), float(item["since"]) if item.get("since") is not None else None)
                for key, item in raw["rooms"].items()
            }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            LOG.warning("%s could not be read (%s): the order of the rooms will be rebuilt from the journal", self.paths.activity_file.name, exc)

    def flush(self) -> None:
        with self._write_lock:  # taken first: the snapshot is made inside it, so an older one can never land after a newer one
            with self._lock:
                if not self._dirty:
                    return
                data = {"rooms": {key: {"last": entry.last, "since": entry.since} for key, entry in self._entries.items()}}
                self._dirty = False
            try:
                write_atomic(self.paths.activity_file, json.dumps(data), temp_suffix=".json.tmp")
            except OSError as exc:
                with self._lock:
                    self._dirty = True  # the next round tries again
                LOG.warning("Could not save %s: %s", self.paths.activity_file.name, exc)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="activity", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)
        self.flush()

    def _run(self) -> None:
        while not self._stop.wait(FLUSH_SECONDS):
            self.flush()

    # --- the picture --------------------------------------------------------------------------------------
    def seed(self, rooms: Iterable[Room]) -> None:
        """Fill in what is known about rooms that have no entry yet, once for each room: from the upload journal and the
        recordings folder. Cheap when there is nothing new, so it is asked for with every state of the dashboard."""
        with self._lock:
            missing = [room for room in rooms if room.key not in self._entries and room.key not in self._seeded]
            self._seeded.update(room.key for room in missing)
        if not missing:
            return
        recorded = UploadJournal.last_recorded(self.paths.journal_file)  # where recordings that were delivered and deleted are still listed
        found = {
            room.key: max((m for m in (recorded.get(room.key), folder_last_recorded(self.paths.room_dir(room))) if m is not None), default=None)
            for room in missing
        }
        with self._lock:  # the folders were read outside the lock: the recordings do not wait for it
            for key, moment in found.items():
                if moment is not None and key not in self._entries:  # a room that went live meanwhile has its own entry
                    self._entries[key] = _Entry(moment)
                    self._dirty = True

    def note_live(self, key: str, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.since is None or now - entry.last > GAP_SECONDS:
                since = now  # a new broadcast
            else:
                since = entry.since
            self._entries[key] = _Entry(max(now, entry.last) if entry else now, since)
            self._dirty = True

    def last_live(self, key: str) -> float | None:
        with self._lock:
            entry = self._entries.get(key)
            return entry.last if entry else None

    def live_since(self, key: str) -> float | None:
        """The start of the broadcast that is on now, None when the room is not on air (or the start is not known)."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.since is None or self._clock() - entry.last > GAP_SECONDS:
                return None
            return entry.since
