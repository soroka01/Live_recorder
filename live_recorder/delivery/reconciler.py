"""Unconfirmed deliveries: finding out, from the topic itself, whether a message that may have gone out is there.

A delivery is `uncertain` when the final request may have reached Telegram (the answer never came, or the message was sent without
an id we could read). It is never sent again blindly: every few minutes `Reconciler.run` looks in the topic for an own message
with the file's marker, name and exact size. `confirm_delivery` is the one way a confirmed delivery is written down, for the
upload and for the reconciler alike.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from ..core.settings import UploadSettings
from ..i18n import tr
from ..i18n.reasons import reason_of
from .cleaner import LocalFileCleaner
from .journal import FileRecord, UploadJournal, retry_write
from .notices import Notices
from .telegram_types import is_transient
from .timing import UploadTiming
from .userbot import Userbot


class Reconciler:
    def __init__(
        self,
        get_settings: Callable[[], UploadSettings],
        get_timing: Callable[[], UploadTiming],
        get_journal: Callable[[], UploadJournal | None],
        get_userbot: Callable[[], Userbot | None],
        cleaner: LocalFileCleaner,
        notices: Notices,
        thread_for: Callable[[FileRecord], int | None] | None = None,
    ) -> None:
        self._get_settings = get_settings  # the service's current settings and timing, read whenever they are needed
        self._get_timing = get_timing
        self._get_journal = get_journal
        self._get_userbot = get_userbot
        self.cleaner = cleaner
        self.notices = notices
        self._thread_for = thread_for or self.topic_to_search

    async def confirm_delivery(self, path_text: str, chat_id: int, thread_id: int, message_id: int) -> bool:
        """A delivery Telegram has confirmed: write it down first (nothing comes between), then delete the local file if the
        user asked for that. Whether the file was deleted. The write is tried again if it fails; if it still fails the error is
        raised, and the delivery stays unconfirmed in the journal, to be found by the reconciler, never sent again."""
        journal = self._get_journal()
        assert journal is not None
        retry_write(lambda: journal.mark_uploaded(path_text, chat_id, thread_id, message_id), self._get_timing().journal_write_tries)
        return await self.cleaner.remove_local(path_text)

    async def run(self) -> None:
        journal, userbot = self._get_journal(), self._get_userbot()
        assert journal is not None and userbot is not None
        while True:
            await asyncio.sleep(self._get_timing().reconcile_interval_seconds)
            if not userbot.ready:
                continue
            for record in await asyncio.to_thread(journal.uncertain_files):
                if not await self._check(journal, userbot, record):
                    break

    async def _check(self, journal: UploadJournal, userbot: Userbot, record: FileRecord) -> bool:
        """One unconfirmed file against the topic. False when the round has to stop: no connection, a flood wait, a server
        hiccup are not evidence, and the next files would meet the same trouble."""
        max_checks = self._get_settings().reconcile_max_checks
        thread_id = self._thread_for(record)
        if thread_id is None:
            journal.record_reconcile(record.path, tr("the topic is not created yet"), max_checks)
            return True
        window = self._get_settings().reconcile_window_hours * 3600
        started = record.upload_started_at
        try:
            matches = await userbot.find_uploaded(
                thread_id=thread_id,
                marker=record.marker,
                filename=record.path.name,
                file_size=record.size,
                window_start=started - window if started else None,
                window_end=started + window if started else None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not userbot.ready or is_transient(exc):
                return False  # try again next round
            journal.record_reconcile(record.path, tr("the check failed: {reason}", reason=reason_of(exc)), max_checks)
            return True
        if not matches and not userbot.ready:
            return False  # "nothing found" over a dropped link proves nothing
        if matches:
            # Several matches mean the file was delivered more than once: it is in Telegram, which is what counts.
            removed = await self.confirm_delivery(str(record.path), matches[0].chat_id, matches[0].thread_id, matches[0].message_id)
            self.notices.emit(
                record.folder,
                tr("upload confirmed by checking the topic · deleted from disk") if removed
                else tr("upload confirmed by checking the topic"),
            )
        else:
            journal.record_reconcile(record.path, tr("message not found in the topic"), max_checks)
        return True

    def topic_to_search(self, record: FileRecord) -> int | None:
        """Where to look for an unconfirmed delivery: the topic it was sent to, else the room's current topic."""
        chat_id = self._get_settings().chat_id
        if record.thread_id is not None and record.chat_id == chat_id:
            return record.thread_id
        journal = self._get_journal()
        assert journal is not None
        topic = journal.topic_for(record.room_key)
        return topic[1] if topic is not None and topic[0] == chat_id else None
