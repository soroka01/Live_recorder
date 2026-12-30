"""The notification feed: the monitor's events since the last look, turned into one message for the owner."""
from __future__ import annotations

import time
from datetime import datetime

from ..delivery.notices import (
    DISK_PROBLEM_EVENTS,
    DISK_PROBLEM_NOTICES,
    EVENT_DISK_RESTORED,
    NOTICE_DISK_RESTORED,
    PROBLEM_EVENTS,
    PROBLEM_NOTICES,
)
from ..i18n import Msg, process_text, status_key, tr
from ..streaming.monitor import STATUS_ERROR, STATUS_FINISHED, STATUS_RECORDING, Monitor, status_msg
from .screens import esc
from .timing import BotTiming


class NotificationFeed:
    def __init__(self, monitor: Monitor) -> None:
        self._monitor = monitor
        self._last_event = datetime.now()
        self._announced: dict[str, float] = {}

    def next_message(self, notify: bool, timing: BotTiming) -> str | None:
        """The text to send for the events that came in since the last call (they are consumed even when muted), or None."""
        events = self._monitor.events_since(self._last_event)
        if not events:
            return None
        self._last_event = events[-1][0]
        if not notify:
            return None
        now = time.monotonic()
        lines: list[str] = []
        for _stamp, room, text in events:
            line = self._event_line(room, text, now, timing)
            if line:
                lines.append(line)
        if not lines:
            return None
        more = len(lines) - timing.max_notify_lines
        return "\n".join(lines[:timing.max_notify_lines]) + ("\n" + tr("… and {more} more", more=more) if more > 0 else "")

    def _event_line(self, room: str, event: object, now: float, timing: BotTiming) -> str | None:
        """One line for an event. The statuses are told apart by their template (`status_key`), so the answer does not depend on the
        language; the words of the line are in the program's language (the owner's bot has no viewer of its own)."""
        name = esc(room)
        kind = status_key(event)
        if kind == STATUS_RECORDING:
            return f"🔴 <b>{name}</b>: {tr('recording started')}"
        if kind == STATUS_FINISHED:
            return f"⚫ <b>{name}</b>: {tr(STATUS_FINISHED)}"
        text = process_text(event)
        if isinstance(event, Msg):  # what the code said with `tr()`: told by its template, so the answer is the same in every language
            restored = kind == EVENT_DISK_RESTORED
            problem = kind == STATUS_ERROR or kind in PROBLEM_EVENTS or kind in DISK_PROBLEM_EVENTS
        else:  # a plain text has no template: judged by its beginning, in the words of the program's language
            restored = text.startswith(NOTICE_DISK_RESTORED)
            # (a text that begins with the word "error" is trouble too: the delivery said "error uploading (1/5): ..." that way)
            error_word = process_text(status_msg(STATUS_ERROR, reason="")).rstrip(": ")
            problem = kind == STATUS_ERROR or text.startswith(error_word) or text.startswith(PROBLEM_NOTICES + DISK_PROBLEM_NOTICES)
        if restored:
            return f"✅ <b>{name}</b>: {esc(text[:160])}"
        if not problem:
            return None
        key = f"{room}|{text.split(':')[0]}"
        if now - self._announced.get(key, -timing.notify_throttle_seconds) < timing.notify_throttle_seconds:
            return None
        self._announced = {old: at for old, at in self._announced.items() if now - at < timing.notify_throttle_seconds}  # (what has expired is forgotten)
        self._announced[key] = now
        return f"⚠️ <b>{name}</b>: {esc(text[:160])}"