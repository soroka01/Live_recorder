"""What the dashboard and the bot see of the uploader, and the few things they ask it to do.

`UploadPanel` keeps the immutable `UploadView` snapshot that any thread may read (`view`), refreshes it from the journal and the
userbot (`run`, a task of the uploader's loop), and answers the questions about the journal that other threads ask (the backlog,
the recent files of a room, the requeue). It owns nothing else: the journal, the userbot, the settings and the timing are read
through the getters it is given, at the moment they are needed.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Callable
from typing import TypeVar

from ..core.settings import UploadSettings
from . import journal as states
from .journal import FileRecord, UploadJournal
from .telegram_types import UploadHandle
from .timing import UploadTiming
from .userbot import Userbot
from .views import BacklogSummary, Transfer, UploadView

BACKLOG_PRIORITY = 1

_T = TypeVar("_T")


def _speed(handle: UploadHandle) -> float:
    elapsed = time.monotonic() - handle.started_at
    return handle.sent / elapsed if elapsed >= 1 and handle.sent > 0 else 0.0


class UploadPanel:
    def __init__(
        self,
        initial: UploadView,
        get_settings: Callable[[], UploadSettings],
        get_timing: Callable[[], UploadTiming],
        get_journal: Callable[[], UploadJournal | None],
        get_userbot: Callable[[], Userbot | None],
        uploads: dict[str, UploadHandle],
        slow_part_counts: Callable[[], dict[str, int]],
    ) -> None:
        self._get_settings = get_settings
        self._get_timing = get_timing
        self._get_journal = get_journal
        self._get_userbot = get_userbot
        self._uploads = uploads  # the service's own dict (the same object): the transfers that are running now
        self._slow_part_counts = slow_part_counts
        self._view_lock = threading.Lock()
        self._view = initial

    def view(self) -> UploadView:
        with self._view_lock:
            return self._view

    def publish(self, view: UploadView) -> None:
        with self._view_lock:
            self._view = view

    async def run(self) -> None:
        journal, userbot = self._get_journal(), self._get_userbot()
        assert journal is not None and userbot is not None
        while True:
            delete_mode = self._get_settings().delete_after_upload
            counts = await asyncio.to_thread(journal.counts)
            deleted = await asyncio.to_thread(journal.deleted_count) if delete_mode else 0
            self.publish(
                UploadView(
                    state=userbot.state,
                    note=userbot.error,
                    account=userbot.account_name,
                    premium=userbot.premium,
                    group=userbot.chat_title,
                    pending=counts.get(states.PENDING, 0),
                    uploading=counts.get(states.UPLOADING, 0),
                    uncertain=counts.get(states.UNCERTAIN, 0),
                    failed=counts.get(states.FAILED, 0),
                    backlog=counts.get(states.BACKLOG, 0),
                    uploaded=counts.get(states.UPLOADED, 0),
                    cut_off=counts.get(states.SKIPPED_INVALID, 0),
                    delete_mode=delete_mode,
                    deleted=deleted,
                    transfers=tuple(
                        Transfer(handle.name, handle.sent, handle.total, handle.stage, _speed(handle))
                        for handle in list(self._uploads.values())
                    ),
                )
            )
            await asyncio.sleep(self._get_timing().publish_interval_seconds)

    # --- questions from other threads -------------------------------------------------------------
    def _from_journal(self, read: Callable[[UploadJournal], _T], default: _T) -> _T:
        """`read(journal)`; `default` while there is no journal, or when the exit that is under way has closed it."""
        journal = self._get_journal()
        if journal is None:
            return default
        try:
            return read(journal)
        except sqlite3.ProgrammingError:
            return default

    def backlog_summary(self) -> BacklogSummary:
        def present(records: list[FileRecord]) -> tuple[tuple[str, ...], int]:
            paths, total = [], 0
            for record in records:
                try:
                    total += record.path.stat().st_size
                except OSError:
                    continue
                paths.append(str(record.path))
            return tuple(paths), total

        def read(journal: UploadJournal) -> BacklogSummary:
            backlog = present(journal.backlog())
            failed = present(journal.exhausted(self._get_settings().max_attempts))
            return BacklogSummary(backlog[0], backlog[1], failed[0], failed[1])

        return self._from_journal(read, BacklogSummary((), 0, (), 0))

    def recent_files(self, room_key: str, limit: int = 15) -> list[FileRecord]:
        return self._from_journal(lambda journal: journal.recent(room_key, limit), [])

    def requeue(self, summary: BacklogSummary) -> int:
        return self._from_journal(
            lambda journal: journal.requeue(summary.backlog_paths, BACKLOG_PRIORITY) + journal.requeue(summary.failed_paths, 0), 0
        )

    def slow_part_counts(self) -> dict[str, int]:
        """Per room key: how many parts took much longer to fill than their length over the last 24 hours (memory only;
        rooms without any are absent). Noted by the scanner, see `FileScanner._note_if_slow`."""
        return self._slow_part_counts()
