"""The owner's panel: the one message with buttons that the bot keeps up to date, what it shows now and how it is edited.

The bot hands it what it needs to talk to Telegram (a send and a call), so nothing here reaches back into the bot. What
the panel shows is decided by one thread at a time (`lock`): a button press and the periodic refresh take turns, and the
refresh never overwrites a confirmation screen."""
from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..backend import Backend
from .api import BotApiError, BotNetworkError
from .screens import fit, key_hash, render_home, render_room, render_rooms


@dataclass
class Panel:
    chat_id: int
    message_id: int
    screen: str = "h"  # callback data of the screen shown: "h", "l:a:0", "r:<hash>"
    shown: str = ""  # what was last sent: the refresh edits only when something changed


class BotPanel:
    def __init__(
        self,
        backend: Backend,
        send: Callable[[int, str, list | None], dict[str, Any] | None],
        call: Callable[..., Any],
        log_send_failure: Callable[[Exception], None],
        notify: Callable[[], bool],
        is_dead: Callable[[], bool],
    ) -> None:
        self._backend = backend
        self._send = send
        self._call = call
        self._log_send_failure = log_send_failure
        self._notify = notify  # are the notifications on (the home screen shows it)
        self._is_dead = is_dead  # the token was refused: nothing is sent or edited any more
        self.lock = threading.RLock()  # what the panel shows is decided by one thread at a time
        self.current: Panel | None = None

    def current_screen(self) -> str:
        """The screen to go back to after a refused action: the one shown, the home screen when a confirmation is."""
        return self.current.screen if self.current and self.current.screen != "confirm" else "h"

    def row_by_hash(self, digest: str) -> dict[str, Any] | None:
        return next((row for row in self._backend.state()["rooms"] if key_hash(row["key"]) == digest), None)

    def new(self, chat_id: int, screen: str) -> None:
        with self.lock:
            text, keyboard = self._render(screen)
            sent = self._send(chat_id, text, keyboard)
            if sent:
                self.current = Panel(chat_id, int(sent["message_id"]), screen,
                                     json.dumps([text, keyboard], ensure_ascii=False, sort_keys=True))

    def _render(self, screen: str) -> tuple[str, list]:
        state = self._backend.state()
        parts = screen.split(":")
        if parts[0] == "l":
            return render_rooms(state, parts[1] if len(parts) > 1 else "a", int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
        if parts[0] == "r":
            row = self.row_by_hash(parts[1]) if len(parts) > 1 else None
            if row is not None:
                return render_room(row)
        return render_home(state, self._notify())

    def show(self, query: dict[str, Any], screen: str) -> None:
        msg = query["message"]
        panel = Panel(msg["chat"]["id"], int(msg["message_id"]), screen)
        with self.lock:
            if self.current and (self.current.chat_id, self.current.message_id) == (panel.chat_id, panel.message_id):
                panel.shown = self.current.shown
            text, keyboard = self._render(screen)
            self.current = panel
            self._edit(panel, text, keyboard)

    def show_confirm(self, query: dict[str, Any], screen: tuple[str, list]) -> None:
        msg = query["message"]
        panel = Panel(msg["chat"]["id"], int(msg["message_id"]), "confirm")
        with self.lock:
            self.current = panel
            self._edit(panel, *screen)

    def close(self, query: dict[str, Any], text: str) -> None:
        """The panel says its last word (the program is going away) and is forgotten."""
        msg = query["message"]
        panel = Panel(msg["chat"]["id"], int(msg["message_id"]), "confirm")
        with self.lock:
            self.current = None
            self._edit(panel, text, [])

    def refresh(self) -> None:
        with self.lock:
            panel = self.current
            if self._is_dead() or panel is None or panel.screen == "confirm":
                return
            text, keyboard = self._render(panel.screen)
            self._edit(panel, text, keyboard)

    def _edit(self, panel: Panel, text: str, keyboard: list) -> None:
        shown = json.dumps([text, keyboard], ensure_ascii=False, sort_keys=True)
        if shown == panel.shown:
            return
        try:
            self._call("editMessageText", {
                "chat_id": panel.chat_id, "message_id": panel.message_id, "text": fit(text), "parse_mode": "HTML",
                "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": keyboard},
            })
            panel.shown = shown
        except BotApiError as exc:
            if "not modified" in exc.description:
                panel.shown = shown
            elif "not found" in exc.description or "can't be edited" in exc.description:
                if self.current is panel:
                    self.current = None  # the message is gone: the next /panel makes a new one
            else:
                self._log_send_failure(exc)
        except BotNetworkError as exc:
            self._log_send_failure(exc)
