"""Telegram bot for watching and controlling the recorder from the owner's phone (Bot API, nothing to install).

Only the owner's account is ever answered; everybody else is ignored without a word. The bot token is a secret: it is
read from config.json, used only to build request addresses, and never written to the log or to a message.
"""
from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..backend import ActionError, Backend
from ..core.logging_setup import LOG
from ..core.settings import BotSettings
from ..core.vocabulary import KIND_RECORDING
from ..i18n import localize, process_text, tr
from ..rooms import parse_input, room_id_from
from ..sites import SITE_TANGO
from ..sizes import size_text as fmt_size
from .api import BotApi, BotApiError, BotNetworkError
from .notifications import NotificationFeed
from .panel import BotPanel
from .screens import (
    CAPTION_LIMIT, backlog_screen, esc, fit, help_text, pause_screen, quit_screen, remove_room_screen, restart_screen,
    start_all_screen, stamp_fresh, stop_all_screen, stop_recording_screen,
)
from .timing import BotTiming


def _is_tango_reference(token: str) -> bool:
    """A word that is meant as Tango: a tango.me link, `tango:…` or a `tango-<22 characters>` id. Whether it can be understood
    is the add's business (it says so); a name of a folder is never written like this."""
    try:
        return parse_input(token).site == SITE_TANGO
    except ValueError:
        return token[:6].lower() == "tango:" or "tango.me" in token.lower()  # a Tango address that cannot be read


def _is_room_reference(token: str) -> bool:
    """A link to a room, a purely numeric BIGO ID or a Tango link / `tango:name` / `tango-<account>`: something that can never be
    the name of a folder by mistake."""
    if _is_tango_reference(token):
        return True
    if not ((token.isascii() and token.isdigit()) or "://" in token):
        return False
    try:
        room_id_from(token)
    except ValueError:
        return False
    return True


class TelegramBot:
    def __init__(
        self,
        settings: BotSettings,
        backend: Backend,
        report: Callable[[str, str], None],
        state_path: Path,
        timing: BotTiming = BotTiming(),
    ) -> None:
        self.settings = settings
        self.backend = backend
        self.api = BotApi(settings.token, settings.api_base)
        self._report = report
        self._state_path = state_path
        self.timing = timing
        self.notify = self._load_notify()
        self.username = ""
        self.status = "starting"
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._api_lock = threading.Lock()
        self._feed = NotificationFeed(backend.monitor)
        self._warned_chat = False
        self._dead = False  # the poll loop has ended for good (the token was refused): nothing is sent or edited any more
        self.panel = BotPanel(
            backend,
            send=lambda chat_id, text, keyboard=None: self._send(chat_id, text, keyboard),
            call=lambda *args, **kwargs: self._call(*args, **kwargs),
            log_send_failure=lambda exc: self._log_send_failure(exc),
            notify=lambda: self.notify,
            is_dead=lambda: self._dead,
        )

    # --- lifecycle ---------------------------------------------------------------------------------------------
    def start(self) -> None:
        for name, target in (("bot", self._poll_loop), ("bot-tick", self._tick_loop)):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=1.0)  # a long poll may still be waiting: the threads are daemons

    def _status(self, text: str, level: str = "info") -> None:
        """The bot changed state (running, switched off): remembered in `status` and shown to the user."""
        self.status = text
        self._tell(text, level)

    def _tell(self, text: str, level: str = "warning") -> None:
        """A message for the user about something that does not change the bot's state."""
        LOG.info("Telegram bot: %s", localize(text, "en"))
        with contextlib.suppress(Exception):
            self._report(text, level)

    def announce_stopping(self, restart: bool) -> None:
        """One short message to the owner that the program is stopping; it never holds the exit back."""
        if not self.notify or self.status == "starting" or self._dead:
            return
        # (this may run on a request thread of the site: the owner reads the language of the program, not the viewer's)
        text = process_text(tr("🔄 Live Recorder is restarting…") if restart else tr("⏹ Live Recorder is stopping…"))
        threading.Thread(target=self._send, args=(self.settings.owner_id, text), name="bot-stopping", daemon=True).start()

    # --- persisted flag --------------------------------------------------------------------------------------------
    def _load_notify(self) -> bool:
        try:
            value = json.loads(self._state_path.read_text(encoding="utf-8")).get("notify", self.settings.notify)
        except FileNotFoundError:
            return self.settings.notify
        except (OSError, ValueError, AttributeError) as exc:
            LOG.warning("%s could not be read (%s): notifications follow config.json", self._state_path.name, exc)
            return self.settings.notify
        if not isinstance(value, bool):  # "false" is a string, and a string is true: only a real bool counts
            LOG.warning("%s: notify must be true or false: notifications follow config.json", self._state_path.name)
            return self.settings.notify
        return value

    def _set_notify(self, value: bool) -> None:
        self.notify = value
        with contextlib.suppress(OSError):
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._state_path.with_suffix(".json.tmp")  # written whole, then put in place: a crash never leaves a half file
            temp.write_text(json.dumps({"notify": value}), encoding="utf-8")
            temp.replace(self._state_path)

    # --- API wrappers --------------------------------------------------------------------------------------------
    def _call(self, method: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        """A request that is not the long poll. One at a time; a flood wait is honoured once, then reported."""
        with self._api_lock:
            try:
                return self.api.call(method, params, **kw)
            except BotApiError as exc:
                if exc.code == 429 and exc.retry_after and exc.retry_after <= 30:
                    time.sleep(exc.retry_after + 0.5)
                    return self.api.call(method, params, **kw)
                raise

    def _send(self, chat_id: int, text: str, keyboard: list | None = None) -> dict[str, Any] | None:
        params: dict[str, Any] = {"chat_id": chat_id, "text": fit(text), "parse_mode": "HTML", "disable_web_page_preview": True}
        if keyboard is not None:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            return self._call("sendMessage", params)
        except (BotApiError, BotNetworkError) as exc:
            self._log_send_failure(exc)
            return None

    def _log_send_failure(self, exc: Exception) -> None:
        if isinstance(exc, BotApiError) and exc.code == 403:
            if not self._warned_chat:
                self._warned_chat = True
                self._tell(tr("Telegram does not allow the bot to message the owner: open the chat with the bot and press /start"), "warning")
        else:
            LOG.warning("Telegram bot: message not sent (%s)", type(exc).__name__ if isinstance(exc, BotNetworkError) else exc)

    def _answer(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        with contextlib.suppress(BotApiError, BotNetworkError):
            self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190], "show_alert": alert}, timeout=10)

    # --- polling -------------------------------------------------------------------------------------------------
    def _poll_loop(self) -> None:
        delay = self.timing.retry_delay_seconds
        offset: int | None = None
        ready = False
        while not self._stop.is_set():
            try:
                if not ready:
                    me = self._call("getMe", timeout=15)
                    self.username = str(me.get("username", ""))
                    self._call("deleteWebhook", {"drop_pending_updates": False}, timeout=15)
                    with contextlib.suppress(BotApiError):
                        self._call("setMyCommands", {"commands": [
                            {"command": "panel", "description": tr("Control panel")},
                            {"command": "rooms", "description": tr("List of rooms")},
                            {"command": "add", "description": tr("Add a room")},
                            {"command": "mute", "description": tr("Turn notifications off")},
                            {"command": "unmute", "description": tr("Turn notifications on")},
                            {"command": "help", "description": tr("Help")},
                        ]}, timeout=15)
                    # Whatever piled up while the program was off is dropped: a stale button must not fire now.
                    backlog = self._call("getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
                    if backlog:
                        offset = int(backlog[-1]["update_id"]) + 1
                    ready = True
                    self.backend.set_bot_status(f"@{self.username}" if self.username else tr("running"))
                    self._status(tr("running: @{username}", username=self.username) if self.username else tr("running"))
                    self._announce_start()
                    delay = self.timing.retry_delay_seconds
                updates = self.api.call(
                    "getUpdates", {"offset": offset, "timeout": self.timing.poll_seconds, "allowed_updates": ["message", "callback_query"]},
                    timeout=self.timing.poll_seconds + 10,
                )
                for update in updates or []:
                    offset = int(update["update_id"]) + 1
                    try:
                        self._handle(update)
                    except Exception:
                        LOG.exception("Telegram bot: error while handling an update")
                delay = self.timing.retry_delay_seconds
            except BotApiError as exc:
                if exc.code == 401:
                    self.backend.set_bot_status("")
                    self._dead = True  # first: the other thread must not find a bot that is "working" and send
                    self._status(tr("the token is invalid: the bot is off"), "error")
                    return
                if exc.code == 409:
                    self._tell(tr("another program is already using this bot (409): waiting"), "warning")
                    self._stop.wait(self.timing.conflict_wait_seconds)
                    continue
                self._stop.wait(exc.retry_after + 1 if exc.retry_after else delay)
                delay = min(self.timing.retry_cap_seconds, delay * 2)
            except BotNetworkError:
                self._stop.wait(delay)
                delay = min(self.timing.retry_cap_seconds, delay * 2)
            except Exception:
                LOG.exception("Telegram bot: failure in the polling loop")
                self._stop.wait(delay)
                delay = min(self.timing.retry_cap_seconds, delay * 2)

    def _announce_start(self) -> None:
        if not self.notify:
            return
        state = self.backend.state()
        hold, disk = state.get("hold") or {}, state.get("disk") or {}
        paused = "\n" + tr("⏸ Recording is paused manually (it was left that way): resume it in /panel") if hold.get("paused") else ""
        low = ""
        if hold.get("disk_low"):  # the guard measured before the feed existed: its own notice was consumed unseen
            free = tr(": {size} free", size=fmt_size(disk["free"])) if disk.get("free") is not None else ""
            until = (tr(", recording is paused until {size} is free", size=fmt_size(disk["resume"])) if disk.get("resume")
                     else tr(", recording is paused"))
            low = "\n" + tr("⚠️ Low disk space{free}{until}", free=free, until=until)
        elif disk.get("favorites_only"):
            free = tr(": {size} free", size=fmt_size(disk["free"])) if disk.get("free") is not None else ""
            low = "\n" + tr("⚠️ Low disk space{free}, only favorite rooms are recorded", free=free)
        self._send(
            self.settings.owner_id,
            tr("▶️ <b>Live Recorder started</b> · rooms {total}{paused}{low}\nOpen the panel: /panel",
               total=state["summary"]["total"], paused=paused, low=low),
        )

    # --- updates ---------------------------------------------------------------------------------------------------
    def _is_owner(self, user: dict[str, Any] | None, chat: dict[str, Any] | None) -> bool:
        return bool(user and chat and user.get("id") == self.settings.owner_id and chat.get("type") == "private"
                    and chat.get("id") == self.settings.owner_id)

    def _handle(self, update: dict[str, Any]) -> None:
        message = update.get("message")
        if message is not None:
            if self._is_owner(message.get("from"), message.get("chat")):
                self._on_message(message)
            return
        query = update.get("callback_query")
        if query is not None:
            msg = query.get("message") or {}
            if self._is_owner(query.get("from"), msg.get("chat")):
                self._on_callback(query)

    def _on_message(self, message: dict[str, Any]) -> None:
        chat_id = message["chat"]["id"]
        text = (message.get("text") or "").strip()
        parts = text.split(None, 1)  # any whitespace ends the command: "/add" and a link on the next line is still /add
        command = parts[0].split("@")[0].lower() if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
        if command in ("/start", "/panel", "/menu"):
            self.panel.new(chat_id, "h")
        elif command in ("/rooms", "/list"):
            self.panel.new(chat_id, "l:a:0")
        elif command == "/add":
            self._cmd_add(chat_id, rest.strip())
        elif command == "/mute":
            self._set_notify(False)
            self._send(chat_id, tr("🔕 Notifications are off. Turn them on: /unmute"))
        elif command == "/unmute":
            self._set_notify(True)
            self._send(chat_id, tr("🔔 Notifications are on."))
        else:
            self._send(chat_id, help_text())

    def _cmd_add(self, chat_id: int, rest: str) -> None:
        if not rest:
            self._send(chat_id, tr("Usage: /add <i>bigo.tv / tango.me link or ID</i> [name]\nTango: a profile link (tango.me/name) or tango:name"))
            return
        tokens = rest.split()
        if len(tokens) > 1 and all(_is_room_reference(token) for token in tokens):
            target, name = "\n".join(tokens), ""  # several rooms at once
        else:
            target, _, name = rest.partition(" ")  # a room and the name of its folder (a name may look like an ID: "Anna")
        if self.backend.needs_network(target):  # a Tango link or name is looked up on the site: up to ~40 s, not on the poll thread
            threading.Thread(target=self._add_room, args=(chat_id, target, name.strip(), True), name="bot-add", daemon=True).start()
        else:
            self._add_room(chat_id, target, name.strip(), False)

    def _add_room(self, chat_id: int, target: str, name: str, slow: bool) -> None:
        """Add the room(s) and tell the owner the result. `slow`: this runs on its own thread (`_send` is safe there: one API call at a time)."""
        if slow:
            self._send(chat_id, tr("⏳ Looking for the streamer on Tango, this may take up to a minute…"))
        try:
            result = self.backend.add_room(target, name)
        except ActionError as exc:
            self._send(chat_id, f"⚠️ {esc(exc)}")
            return
        except Exception:  # (on the poll thread too: the owner must get an answer, and the loop would only log it)
            LOG.exception("Telegram bot: could not add the room")
            self._send(chat_id, tr("⚠️ Could not add the room: details are in the log"))
            return
        finally:
            if slow:
                self.backend.release_lookup_thread()
        self._send(chat_id, f"✅ {esc(result)}")

    # --- screens -------------------------------------------------------------------------------------------------------
    # --- callbacks ---------------------------------------------------------------------------------------------------
    def _on_callback(self, query: dict[str, Any]) -> None:
        data = str(query.get("data", ""))
        callback_id = str(query["id"])
        kind, _, rest = data.partition(":")
        try:
            if kind == "h":
                self._answer(callback_id)
                self.panel.show(query, "h")
            elif kind in ("l", "r"):
                self._answer(callback_id)
                self.panel.show(query, data)
            elif kind == "n":
                self._answer(callback_id)
                self.panel.show(query, rest if rest and rest != "-" else "h")
            elif kind == "a":
                action = rest.split(":")
                if len(action) != 2:
                    self._answer(callback_id)
                    return
                self._room_action(query, callback_id, *action)
            elif kind == "m":
                self._menu_action(query, callback_id, rest)
            elif kind == "y":
                self._confirmed(query, callback_id, rest)
            else:
                self._answer(callback_id)
        except ActionError as exc:
            self._answer(callback_id, f"⚠️ {exc}", alert=True)
            self.panel.show(query, self.panel.current_screen())

    def _room_action(self, query: dict[str, Any], callback_id: str, act: str, digest: str) -> None:
        row = self.panel.row_by_hash(digest)
        if row is None:
            self._answer(callback_id, tr("That room no longer exists"), alert=True)
            self.panel.show(query, "l:a:0")
            return
        key = row["key"]
        back = f"r:{digest}"
        if act == "s":
            self._answer(callback_id, self.backend.start_room(key))
            self.panel.show(query, back)
        elif act == "x":
            if row["kind"] == KIND_RECORDING:
                self._answer(callback_id)
                self.panel.show_confirm(query, stop_recording_screen(row["name"], digest, back))
            else:
                self._answer(callback_id, self.backend.stop_room(key))
                self.panel.show(query, back)
        elif act == "c":
            self._answer(callback_id, self.backend.check_room(key))
            self.panel.show(query, back)
        elif act == "d":
            self._answer(callback_id)
            self.panel.show_confirm(query, remove_room_screen(row["name"], digest, back))
        elif act == "p":
            self._send_photo(query, callback_id, key, row)
        else:
            self._answer(callback_id)

    def _send_photo(self, query: dict[str, Any], callback_id: str, key: str, row: dict[str, Any]) -> None:
        room = self.backend.room_by_key(key)
        found = self.backend.thumbnail(room) if room is not None else None
        if found is None:
            self._answer(callback_id, tr("There is no thumbnail yet"))
            return
        self._answer(callback_id)
        caption = fit(f"<b>{esc(row['name'])}</b>" + (f"\n{esc(row['topic'])}" if row.get("topic") else ""), CAPTION_LIMIT)
        content, content_type = found
        extension = "png" if content_type == "image/png" else "jpg"
        try:
            self._call("sendPhoto", {"chat_id": query["message"]["chat"]["id"], "caption": caption, "parse_mode": "HTML"},
                       files={"photo": (f"{key}.{extension}", content, content_type)}, timeout=30)
        except (BotApiError, BotNetworkError) as exc:
            self._log_send_failure(exc)

    def _menu_action(self, query: dict[str, Any], callback_id: str, code: str) -> None:
        if code == "nt":
            self._set_notify(not self.notify)
            self._answer(callback_id, tr("Notifications are on") if self.notify else tr("Notifications are off"))
            self.panel.show(query, "h")
        elif code == "bk":
            info = self.backend.backlog()
            if not info["backlog_files"] and not info["failed_files"]:
                self._answer(callback_id, tr("No backlogged or failed recordings"))
                self.panel.show(query, "h")
                return
            self._answer(callback_id)
            self.panel.show_confirm(query, backlog_screen(info))
        elif code == "bs":
            self._answer(callback_id)
            self.panel.show_confirm(query, start_all_screen())
        elif code == "bx":
            self._answer(callback_id)
            self.panel.show_confirm(query, stop_all_screen(self.backend.state()["summary"]["recording"]))
        elif code == "ps":
            state = self.backend.state()
            if (state.get("hold") or {}).get("paused"):  # resuming needs no question
                self._answer(callback_id, self.backend.set_recording_paused(False))
                self.panel.show(query, "h")
            else:
                self._answer(callback_id)
                self.panel.show_confirm(query, pause_screen(state["summary"]["recording"]))
        elif code == "rs":
            self._answer(callback_id)
            self.panel.show_confirm(query, restart_screen())
        elif code == "qt":
            self._answer(callback_id)
            self.panel.show_confirm(query, quit_screen())
        else:
            self._answer(callback_id)

    def _confirmed(self, query: dict[str, Any], callback_id: str, rest: str) -> None:
        *action, stamp = rest.split(":")
        if not stamp_fresh(stamp, valid_minutes=self.timing.confirm_valid_minutes):
            self._answer(callback_id, tr("The confirmation has expired, press the button again"), alert=True)
            self.panel.show(query, "h")
            return
        name = action[0]
        digest = action[1] if len(action) > 1 else ""
        if name in ("x", "d"):
            row = self.panel.row_by_hash(digest)
            if row is None:
                self._answer(callback_id, tr("That room no longer exists"), alert=True)
                self.panel.show(query, "l:a:0")
                return
            if name == "x":
                self._answer(callback_id, self.backend.stop_room(row["key"]))
                self.panel.show(query, f"r:{digest}")
            else:
                self._answer(callback_id, self.backend.remove_room(row["key"]))
                self.panel.show(query, "l:a:0")
            return
        results = {
            "bk": self.backend.send_backlog,
            "bs": lambda: self.backend.bulk("start"),
            "bx": lambda: self.backend.bulk("stop"),
            "ps": lambda: self.backend.set_recording_paused(True),
            "rs": lambda: self.backend.exit_program("restart"),
            "qt": lambda: self.backend.exit_program("stop"),
        }
        action_fn = results.get(name)
        if action_fn is None:
            self._answer(callback_id)
            return
        self._answer(callback_id, action_fn())
        if name in ("rs", "qt"):
            self.panel.close(query, tr("The program is restarting…") if name == "rs" else tr("The program is stopping…"))
        else:
            self.panel.show(query, "h")

    # --- refresh and notifications --------------------------------------------------------------------------------------
    def _tick_loop(self) -> None:
        last_refresh = 0.0
        while not self._stop.wait(self.timing.notify_tick_seconds):
            if self._dead:
                return  # the token was refused: every send or edit would only fail again
            if self.status == "starting":
                continue
            try:
                self._notify_tick()
                if time.monotonic() - last_refresh >= self.timing.refresh_seconds:
                    last_refresh = time.monotonic()
                    self.panel.refresh()
            except Exception:
                LOG.exception("Telegram bot: error in the background loop")

    def _notify_tick(self) -> None:
        body = self._feed.next_message(self.notify, self.timing)
        if body:
            self._send(self.settings.owner_id, body)
