"""The forum topic of each room: which one it is, finding it and creating it (never twice).

The title of a topic is `Room.topic_title`: `Name ID` (the folder name) for a Bigo room and `<nick> tango` for a Tango room (the
folder of a Tango room keeps the long account id, the topic does not). Topics that were made under an old title (a Tango topic
named after its folder) are found again through `topic_aliases` and renamed by `sync_titles`, once per start of the uploader; only a
topic that still has that old title is renamed, any other title is the owner's."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

from telethon import errors as tg_errors

from ..core.logging_setup import LOG
from ..core.settings import UploadSettings
from ..i18n import tr
from ..rooms import Room, RoomStore
from ..sites import SITE_BIGO, SITE_TANGO, clean_title_text, link_for, site_of_id
from .journal import FileRecord, UploadJournal
from .timing import UploadTiming
from .userbot import Userbot

GENERAL_TOPIC_ID = 1  # the topic every forum has: never a room's, never renamed
_DEFAULT_TIMING = UploadTiming()  # for a resolver that is given no timing of its own


class TopicUnavailable(RuntimeError):
    """The room's topic cannot be found or created right now (settings or rights); not the file's fault."""


@dataclass(frozen=True)
class _Blocked:
    """Why a room has no topic right now, and until when nobody asks Telegram again."""

    until: float  # time.monotonic()
    reason: str
    chat_id: int  # the settings it was found under: another group, or topic creation switched on, voids it
    auto_create: bool


@dataclass(frozen=True)
class TitleChange:
    thread_id: int
    old: str  # the title the topic has now
    new: str


class TopicResolver:
    def __init__(
        self, store: RoomStore, get_settings: Callable[[], UploadSettings], get_timing: Callable[[], UploadTiming] | None = None
    ) -> None:
        self.store = store
        self._get_settings = get_settings  # the service's current settings, read whenever they are needed
        self._get_timing = get_timing or (lambda: _DEFAULT_TIMING)  # the service's timing, read whenever a pause is needed
        self._journal: UploadJournal | None = None
        self._userbot: Userbot | None = None
        # An asyncio.Lock binds to the uploader's loop on first use, so it can exist before that thread starts.
        self._topic_lock = asyncio.Lock()
        # Room key -> why its topic cannot be found or made. Asked about on the uploader's loop only, so no lock. Without it every
        # file of such a room costs a listing of all the group's topics (the files themselves wait `topic_retry_seconds` anyway).
        self._blocked: dict[str, _Blocked] = {}

    def bind(self, journal: UploadJournal | None, userbot: Userbot | None) -> None:
        self._journal = journal
        self._userbot = userbot

    def _listed(self, record: FileRecord) -> Room | None:
        return next((room for room in self.store.snapshot() if room.key == record.room_key), None)

    @staticmethod
    def _folder_id(record: FileRecord) -> str:
        """The id in the last word of the folder name (`Name demo03`, `Name tango-<22>`): all that is left of a room removed from the list."""
        return record.folder.rpartition(" ")[2] or record.room_key

    def room_info(self, record: FileRecord) -> tuple[str, str]:
        """(topic title, name shown in the caption) for a file, also for rooms removed from the list."""
        room = self._listed(record)
        if room is not None:
            return room.topic_title, room.name.strip() or room.room_id
        name, _, candidate = record.folder.rpartition(" ")
        return record.folder, name.strip() or candidate

    def room_link(self, record: FileRecord) -> str:
        """The page of the room for the caption: the room's own link (bigo.tv/<id>; tango.me/<handle>), and for a room removed
        from the list the link made of the id in its folder name."""
        room = self._listed(record)
        return room.url if room is not None else link_for(self._folder_id(record))

    def topic_aliases(self, record: FileRecord, display_name: str) -> tuple[str, ...]:
        """Other titles under which the room's topic may already exist. A Bigo room: "Name bigo", if the name is unambiguous (the old
        topic was made by hand when the program knew nothing else), and only another Bigo room with the same name makes it
        ambiguous. A Tango room: its folder name, the title its topic had before it was named `<nick> tango` (a topic like that that
        the journal lost is used again, not made twice); a Tango room removed from the list has no alias."""
        rooms = self.store.snapshot()
        room = self._listed(record)
        if (room.site_name if room is not None else site_of_id(self._folder_id(record))) != SITE_BIGO:
            if room is not None and room.folder_name.strip().casefold() != room.topic_title.strip().casefold():
                return (room.folder_name,)
            return ()
        wanted = display_name.strip().casefold()
        same = [item for item in rooms if item.site_name == SITE_BIGO and (item.name.strip() or item.room_id).casefold() == wanted]
        return (f"{display_name.strip()} bigo",) if len(same) <= 1 and wanted else ()

    async def ensure_topic(self, room_key: str, title: str, aliases: tuple[str, ...] = ()) -> tuple[int, int]:
        journal, userbot, lock = self._journal, self._userbot, self._topic_lock
        assert journal is not None and userbot is not None
        existing = journal.topic_for(room_key)
        if existing and existing[0] == self._get_settings().chat_id:
            return existing
        self._raise_if_blocked(room_key)
        async with lock:
            existing = journal.topic_for(room_key)
            if existing and existing[0] == self._get_settings().chat_id:
                return existing
            self._raise_if_blocked(room_key)  # another file of the room may have found out while this one waited for the lock
            try:
                found = await self._find_or_create(journal, userbot, room_key, title, aliases)
            except (TopicUnavailable, tg_errors.ChatAdminRequiredError, tg_errors.ForbiddenError) as exc:
                self._block(room_key, exc)
                raise
            self._blocked.pop(room_key, None)
            return found

    def unblock(self, room_key: str) -> None:
        """The room's topic was forgotten or set by hand: the next file looks again."""
        self._blocked.pop(room_key, None)

    def _block(self, room_key: str, exc: BaseException) -> None:
        settings = self._get_settings()
        self._blocked[room_key] = _Blocked(
            time.monotonic() + self._get_timing().topic_retry_seconds, str(exc), settings.chat_id, settings.auto_create_topics
        )

    def _raise_if_blocked(self, room_key: str) -> None:
        blocked = self._blocked.get(room_key)
        if blocked is None:
            return
        settings = self._get_settings()
        if (
            time.monotonic() >= blocked.until or blocked.chat_id != settings.chat_id
            or blocked.auto_create != settings.auto_create_topics
        ):
            del self._blocked[room_key]
            return
        raise TopicUnavailable(blocked.reason)

    async def _find_or_create(
        self, journal: UploadJournal, userbot: Userbot, room_key: str, title: str, aliases: tuple[str, ...]
    ) -> tuple[int, int]:
        """Under the topic lock: the title (or an alias) in the group's fresh list of topics, else a new topic."""
        topics = await userbot.list_topics()  # fresh list before creating: never duplicate a topic
        thread_id = topics.get(title.strip().casefold())
        if thread_id is not None and journal.topic_taken(self._get_settings().chat_id, thread_id, room_key):
            # The title is the same, the topic is another room's (two rooms that are called alike): never merge two rooms.
            raise TopicUnavailable(tr("topic “{title}” is already taken by another room", title=title))
        if thread_id is None:
            for alias in aliases:  # a topic someone made by hand, e.g. «alpha bigo»: use it, do not duplicate
                candidate = topics.get(alias.strip().casefold())
                if candidate is not None and not journal.topic_taken(self._get_settings().chat_id, candidate, room_key):
                    thread_id = candidate
                    LOG.info("The topic “%s” fits the room %s", alias, title)
                    break
        if thread_id is None:
            if not self._get_settings().auto_create_topics:
                raise TopicUnavailable(tr("topic “{title}” not found, and creating topics is off", title=title))
            thread_id = await userbot.create_topic(title)
            LOG.info("Telegram topic created: %s -> %s", title, thread_id)
        journal.set_topic(room_key, self._get_settings().chat_id, thread_id)
        return self._get_settings().chat_id, thread_id

    def _renameable(self, journal: UploadJournal) -> list[tuple[Room, int]]:
        """The listed Tango rooms whose topic (for the current group) may be renamed: the room's nick is known (a room imported from a
        folder is renamed when its nick comes, not twice) and the topic is not the General one (id 1)."""
        chat_id = self._get_settings().chat_id
        found: list[tuple[Room, int]] = []
        for room in self.store.snapshot():
            topic = journal.topic_for(room.key) if room.site_name == SITE_TANGO and clean_title_text(room.handle) else None
            if topic is not None and topic[0] == chat_id and topic[1] != GENERAL_TOPIC_ID:
                found.append((room, topic[1]))
        return found

    @staticmethod
    def _plan(wanted: list[tuple[Room, int]], titles: dict[int, str]) -> list[TitleChange]:
        """What `sync_titles` would rename, from the titles the group has now. Only a topic that still has the OLD title of its
        room (the folder name) is taken: whatever else it is called (renamed by hand, a mark added, another nick) is the owner's
        and stays. A title another topic has is not taken either (a warning)."""
        titles = dict(titles)  # what the group would look like after each change: two rooms never take one title
        changes: list[TitleChange] = []
        for room, thread_id in wanted:
            title, current = room.topic_title, titles.get(thread_id)
            if current is None or _same_title(current, title):
                continue  # gone from the group (the upload finds that out itself), or already right
            if not _same_title(current, room.folder_name):  # Telegram keeps one space where the folder name may have two
                LOG.info("The Telegram topic “%s” is not renamed: it is not the former title of the room “%s”", current, room.folder_name)
                continue
            if any(other != thread_id and _same_title(old, title) for other, old in titles.items()):
                LOG.warning("The Telegram topic “%s” is not renamed: the title “%s” is already taken by another topic", current, title)
                continue
            changes.append(TitleChange(thread_id, current, title))
            titles[thread_id] = title
        return changes

    async def plan_titles(self) -> list[TitleChange]:
        """The renames `sync_titles` would make, without making any (one list of the group's topics; nothing when no Tango topic is
        in the journal)."""
        journal, userbot = self._journal, self._userbot
        assert journal is not None and userbot is not None
        wanted = self._renameable(journal)
        return self._plan(wanted, await userbot.topic_titles()) if wanted else []

    async def sync_titles(self) -> int:
        """Give the topics of the Tango rooms the title the rooms have now (`Room.topic_title`): the topics made before the
        title was `<nick> tango` are named after their folder. Only a listed Tango room (with a known nick) whose topic is in the
        journal for the current group is looked at, and only a topic that still has its old title (see `_plan`); Bigo rooms'
        topics are never touched. One list of the group's topics, then one rename per topic, with a pause between them. A rename that
        fails is a warning; the first refusal for lack of rights ends the attempts of this call. The uploads do not depend on any of
        it. Only the failure to list the topics is raised (to the caller, which may try again). Returns how many topics were renamed."""
        journal, userbot = self._journal, self._userbot
        assert journal is not None and userbot is not None
        if not self._renameable(journal):
            return 0
        renamed = attempts = 0
        async with self._topic_lock:  # no topic is made under a title that a rename is about to take
            for change in await self.plan_titles():
                if attempts:
                    await asyncio.sleep(self._get_timing().title_rename_pause_seconds)
                attempts += 1
                try:
                    await userbot.rename_topic(change.thread_id, change.new)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if _no_rights(exc):
                        LOG.warning("No permission to rename Telegram topics (%s): the other topics are not renamed", exc)
                        break
                    LOG.warning("Could not rename the Telegram topic “%s” to “%s”: %s", change.old, change.new, exc)
                    continue
                renamed += 1
                LOG.info("Telegram topic renamed: %s -> %s", change.old, change.new)
        return renamed


def _same_title(first: str, second: str) -> bool:
    """Whether two titles are the same topic title: case and runs of white space do not count (Telegram squeezes and trims spaces)."""
    return " ".join(first.split()).casefold() == " ".join(second.split()).casefold()


def _no_rights(exc: BaseException) -> bool:
    """Telegram refused for lack of rights (not an administrator, no right to manage topics, forbidden): every next rename would be too."""
    return isinstance(exc, (tg_errors.ChatAdminRequiredError, tg_errors.ForbiddenError))
