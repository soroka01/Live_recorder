"""Discovery: finds finished recordings in the recordings folder and puts them in the journal."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from ..core.logging_setup import LOG
from ..core.paths import AppPaths, safe_name
from ..core.registry import RecordingRegistry
from ..i18n import tr
from ..rooms import Room, RoomStore
from ..streaming.recorder import SEGMENT_SECONDS, session_start
from . import journal as states
from .journal import UploadJournal
from .slow_parts import SlowParts
from .timing import UploadTiming

_PART_RE = re.compile(r"part(\d+)", re.IGNORECASE)
_SESSION_PART_RE = re.compile(r"^(.*-part)(\d+)(\.mp4)$", re.IGNORECASE)  # (the head, the number, the tail) of a part's file name


def _part_number(path: Path) -> int:
    match = _PART_RE.search(path.stem)
    return int(match.group(1)) if match else 0


def _marker(path: Path | str) -> str:
    return "bg:" + hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:16]


class FileScanner:
    def __init__(
        self,
        store: RoomStore,
        paths: AppPaths,
        registry: RecordingRegistry,
        get_timing: Callable[[], UploadTiming],
        is_finalized: Callable[[Path], bool],
    ) -> None:
        self.store = store
        self.paths = paths
        self.registry = registry  # the sessions that ffmpeg is writing into right now (shared with the recorder)
        self._get_timing = get_timing  # the service's current timing, read whenever it is needed
        self._is_finalized = is_finalized
        self._journal: UploadJournal | None = None
        self._observed: dict[str, tuple[int, int]] = {}
        self.segment_seconds = SEGMENT_SECONDS  # the length of a part, as the recorder cuts it
        self.slow_parts = SlowParts(lambda: self._get_timing().slow_part_window_seconds)

    def bind(self, journal: UploadJournal | None) -> None:
        self._journal = journal

    # --- discovery ---------------------------------------------------------------------------
    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.scan_once)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.exception("Scanning the recordings folder failed")
            await asyncio.sleep(self._get_timing().scan_interval_seconds)

    @staticmethod
    def _room_of_folder(folder: str, by_folder: dict[str, Room], by_id: dict[str, Room]) -> Room | None:
        """The listed room a recordings folder belongs to. Folders of rooms that are not listed are never uploaded."""
        room = by_folder.get(folder)
        if room is not None:
            return room
        # A room renamed after its folder was created: the folder still ends with the BIGO id.
        return by_id.get(folder.rpartition(" ")[2].lower() or folder.lower())

    def active_files(self) -> set[str]:
        """The newest part of every running recording, compared case-insensitively like the file system does."""
        active: set[str] = set()
        for session_dir in self.registry.snapshot():
            parts = sorted(
                (item for item in session_dir.glob("*.mp4")), key=lambda item: (_part_number(item), item.name)
            )
            if parts:
                active.add(os.path.normcase(str(parts[-1])))
        return active

    def scan_once(self) -> None:
        journal = self._journal
        assert journal is not None
        if not self.paths.output_root.is_dir():
            return
        since = float(journal.get_meta("since") or time.time())
        now = time.time()
        known = {os.path.normcase(key) for key in journal.known_paths()}  # compared like the file system does, as `active_files` is
        active_files = self.active_files()
        seen_now: set[str] = set()
        for folder, room_key in self._room_folders():
            for path in self._mp4_files(Path(folder.path)):
                key = str(path)
                if os.path.normcase(key) in known or os.path.normcase(key) in active_files:
                    continue
                seen_now.add(key)
                self._examine(journal, path, folder.name, room_key, since, now)
        for key in list(self._observed):
            if os.path.normcase(key) in known or key not in seen_now:
                self._observed.pop(key, None)

    def _room_folders(self) -> Iterator[tuple[os.DirEntry[str], str]]:
        """The folders of the recordings folder that belong to a listed room, with the room's key."""
        listed = self.store.snapshot()
        by_folder = {safe_name(room.folder_name): room for room in listed}
        by_id = {room.key: room for room in listed}
        for folder in os.scandir(self.paths.output_root):
            if not folder.is_dir():
                continue
            room = self._room_of_folder(folder.name, by_folder, by_id)
            if room is not None:
                yield folder, room.key

    def _examine(self, journal: UploadJournal, path: Path, folder: str, room_key: str, since: float, now: float) -> None:
        """One file the journal does not know: cut off for good, still being watched, or queued."""
        key = str(path)
        try:
            stat = os.stat(path)  # never DirEntry.stat(): on Windows it can be stale for files held open
        except OSError:
            return
        if not self._is_finalized(path):
            if now - stat.st_mtime >= self._get_timing().invalid_after_seconds:
                journal.add_file(
                    key, room_key, folder, stat.st_size, stat.st_mtime, states.SKIPPED_INVALID, _marker(key),
                    note=tr("recording cut off: the file has no moov"),
                )
            return
        signature = (stat.st_size, stat.st_mtime_ns)
        if self._observed.get(key) != signature:
            self._observed[key] = signature  # complete, but changed since the last scan: wait one more round
            return
        state = states.BACKLOG if stat.st_mtime < since else states.PENDING
        if journal.add_file(key, room_key, folder, stat.st_size, stat.st_mtime, state, _marker(key)):
            LOG.info("File queued for upload: %s (%s)", path.name, state)
            if state == states.PENDING:  # (a part from before the feature is old news: nothing to warn about)
                self._note_if_slow(path, folder, room_key, stat.st_mtime, now)

    # --- slow parts --------------------------------------------------------------------------
    # The scanner is the one place where the parts of a session are seen one by one (the recorder only sees the whole
    # session, the monitor only the whole recording). A part is closed the moment the next one is opened, so the time it
    # took to fill is the gap between the closing of the part before it and its own closing (the first part: the start
    # of the session, which is in the name of its folder). Longer than its length means the source gave less video than
    # the clock ran: gaps in the recording, or a delayed source.
    def _note_if_slow(self, path: Path, folder: str, room_key: str, closed_at: float, now: float) -> None:
        timing = self._get_timing()
        if now - closed_at > timing.slow_part_window_seconds:
            return
        took = self._seconds_to_fill(path, closed_at)
        if took is None:
            return
        if took <= timing.slow_part_ratio * self.segment_seconds + timing.slow_part_slack_seconds:
            return
        self.slow_parts.note(room_key, closed_at)
        LOG.warning(
            "The part took %d s to fill instead of %d: possible gaps or a delayed source (%s, %s)",
            took, self.segment_seconds, folder, path.name,
        )

    def _seconds_to_fill(self, path: Path, closed_at: float) -> float | None:
        """How long a closed part took to fill, or None when that cannot be told: the part before it is not known (then
        nothing is guessed - a restart of the program, a session of which only the end is here)."""
        match = _SESSION_PART_RE.match(path.name)
        if match is None:
            return None
        head, digits, tail = match.groups()
        number = int(digits)
        if number == 1:
            began = session_start(path.parent.name)
            return None if began is None else closed_at - began
        previous_closed = self._closed_at(path.with_name(f"{head}{number - 1:0{len(digits)}d}{tail}"))
        return None if previous_closed is None else closed_at - previous_closed

    def _closed_at(self, path: Path) -> float | None:
        """When a part was closed: its record in the journal (the file may be delivered and deleted already), else the file."""
        journal = self._journal
        record = journal.get(path) if journal is not None else None
        if record is not None:
            return record.mtime
        try:
            return os.stat(path).st_mtime
        except OSError:
            return None

    @staticmethod
    def _mp4_files(folder: Path) -> list[Path]:
        found: list[Path] = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.lower().endswith(".mp4"):
                    found.append(Path(entry.path))
                elif entry.is_dir():
                    with contextlib.suppress(OSError):
                        with os.scandir(entry.path) as inner:
                            found.extend(
                                Path(item.path) for item in inner if item.is_file() and item.name.lower().endswith(".mp4")
                            )
        return found
