"""What the delivery tells the owner (the dashboard's event list). One object is shared by the service and its parts, so
a complaint that is throttled is throttled for all of them."""
from __future__ import annotations

import time
from collections.abc import Callable

from ..i18n import mark, tr
from .timing import UploadTiming

# The notices that mean trouble, by their TEMPLATES (the key of the Russian catalog): the code that emits them says
# `tr(EVENT_...)`, and the bot's feed of notifications picks the problems out of the events by `status_key`, never by the
# words they are shown in (together with the generic "error" of a room's status).
EVENT_TASK_CRASHED = mark("task crashed inside the upload ({name}): {reason}")
EVENT_UNCONFIRMED = mark("upload unconfirmed, checking against the topic: {reason}")
EVENT_TOPIC_UNAVAILABLE = mark("Telegram topic unavailable: {reason}")
EVENT_TOPIC_GONE = mark("Telegram topic deleted or closed: {reason}")
EVENT_NOT_DELETED = mark("could not delete {name}: {reason}")
EVENT_UPLOAD_ERROR = mark("error uploading ({attempt}/{limit}): {reason}{retry}")  # {retry}: "; retrying in 30 s", or nothing
PROBLEM_EVENTS = frozenset(
    (EVENT_UNCONFIRMED, EVENT_TOPIC_UNAVAILABLE, EVENT_TOPIC_GONE, EVENT_TASK_CRASHED, EVENT_NOT_DELETED, EVENT_UPLOAD_ERROR)
)
# The disk guard (streaming/disk_guard.py) speaks through the same feed: the low-space lines are trouble (throttled like the
# others, each kind on its own; the first one after the start always goes through), the line that the space is back is good
# news (never throttled). The early stage has its own lines: its line must not share a throttle with the reserve's.
EVENT_DISK_LOW = mark("disk space is low: {free} free, recordings paused (closed: {closed})")
EVENT_DISK_FAVORITES = mark("disk space is low, only favorites are recorded: {free} free, the other rooms wait (closed: {closed})")
EVENT_DISK_NO_FAVORITES = mark("disk space is low, but there are no favorite rooms: {free} free, the favorites-only stage is not on")
EVENT_DISK_RESTORED = mark("disk space freed up: {free} free, {tail}")  # {tail}: what happens to the recordings now
DISK_PROBLEM_EVENTS = frozenset((EVENT_DISK_LOW, EVENT_DISK_FAVORITES, EVENT_DISK_NO_FAVORITES))

# The beginnings of the same notices as plain words: for an event that is a plain text (not a `tr()` result), which has no template to be
# told by (the bot's feed judges it by its beginning). They are made when the module is imported, in the language the program has by then;
# the program's own events are all `tr()` results and never depend on these.
NOTICE_TASK_CRASHED = tr("task crashed inside the upload")
NOTICE_UNCONFIRMED = tr("upload unconfirmed")
NOTICE_TOPIC = tr("Telegram topic")
NOTICE_NOT_DELETED = tr("could not delete")
PROBLEM_NOTICES = (NOTICE_UNCONFIRMED, NOTICE_TOPIC, NOTICE_TASK_CRASHED, NOTICE_NOT_DELETED)
NOTICE_DISK_LOW = tr("disk space is low")
NOTICE_DISK_FAVORITES = tr("disk space is low, only favorites are recorded")
NOTICE_DISK_NO_FAVORITES = tr("disk space is low, but there are no favorite rooms")
NOTICE_DISK_RESTORED = tr("disk space freed up")
DISK_PROBLEM_NOTICES = (NOTICE_DISK_LOW, NOTICE_DISK_FAVORITES, NOTICE_DISK_NO_FAVORITES)


class Notices:
    def __init__(self, get_timing: Callable[[], UploadTiming], emit: Callable[[str, str], None] | None = None) -> None:
        self._get_timing = get_timing  # the service's current timing, read when a complaint is made
        self._emit = emit or (lambda room, text: None)
        self._warned: dict[str, float] = {}

    def emit(self, room: str, text: str) -> None:
        self._emit(room, text)

    def throttled(self, key: str, room: str, text: str, seconds: float | None = None) -> None:
        if seconds is None:
            seconds = self._get_timing().throttle_seconds
        now = time.monotonic()
        if now - self._warned.get(key, -seconds) >= seconds:
            self._warned[key] = now
            self._emit(room, text)
