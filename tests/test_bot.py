"""Telegram bot: settings, Bot API client, screens, and the whole flow against a fake Telegram server."""
from __future__ import annotations

import dataclasses
import json
import logging
import queue
import re
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OLD = Path(__file__).resolve().parent
sys.path.insert(0, str(OLD))
import harness as h
from harness import wait_until

SANDBOX = h.build_sandbox()
from live_recorder.bot import api as bot_api, bot as bot_module, screens as bot_screens  # noqa: E402
from live_recorder.bot.timing import BotTiming  # noqa: E402
from live_recorder import covers as covers_module  # noqa: E402
from live_recorder.core.logging_setup import LOG  # noqa: E402
from live_recorder.core.settings import AppSettings, BotSettings  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.streaming.monitor import STATUS_FINISHED, STATUS_OFFLINE, STATUS_RECORDING, status_msg  # noqa: E402
from stub_site import StubSite, account, streamer  # noqa: E402

TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklmnop"
OWNER = 123456789
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63fcffff3f0300"
    "0602020189e1f0ff0000000049454e44ae426082"
)
# The pauses that tests would otherwise wait for in real time are short: the background tick, the waits after a failure.
TIMING = BotTiming(poll_seconds=1, notify_tick_seconds=0.2, conflict_wait_seconds=0.3, retry_delay_seconds=0.2)


class FakeTelegram:
    """Just enough of the Bot API: a queue of updates, a record of every call, and switches for failures."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, dict]] = []  # (method, params, extra) in arrival order
        self.updates: "queue.Queue[dict]" = queue.Queue()
        self.next_id = 1000
        self.failures: dict[str, list[tuple[int, dict]]] = {}
        self.lock = threading.Lock()
        self.update_counter = 0
        self.released = threading.Event()  # set at the end of a test: a long poll that is waiting answers at once
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D401
                pass

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                match = re.fullmatch(rf"/bot{re.escape(TOKEN)}/(\w+)", self.path)
                if not match:
                    return self._reply(404, {"ok": False, "error_code": 404, "description": "Not Found"})
                method = match.group(1)
                extra: dict = {}
                if self.headers.get("Content-Type", "").startswith("multipart/form-data"):
                    params = {}
                    extra = {"multipart": raw, "content_type": self.headers["Content-Type"]}
                else:
                    params = json.loads(raw.decode("utf-8")) if raw else {}
                with fake.lock:
                    fake.calls.append((method, params, extra))
                    scripted = fake.failures.get(method)
                    failure = scripted.pop(0) if scripted else None
                if failure:
                    status, body = failure
                    return self._reply(status, body)
                self._reply(200, {"ok": True, "result": fake.handle(method, params)})

            def _reply(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True).start()

    def handle(self, method: str, params: dict):
        if method == "getMe":
            return {"id": 123456789, "username": "fake_bot", "first_name": "Fake"}
        if method == "getUpdates":
            if params.get("offset") == -1:
                pending = []
                while not self.updates.empty():
                    pending.append(self.updates.get())
                return pending[-1:] if pending else []
            deadline = time.monotonic() + float(params.get("timeout", 1))
            out = []
            while time.monotonic() < deadline and not self.released.is_set():
                try:
                    out.append(self.updates.get(timeout=0.1))
                    break
                except queue.Empty:
                    continue
            return out
        if method in ("sendMessage", "sendPhoto"):
            self.next_id += 1
            return {"message_id": self.next_id, "chat": {"id": params.get("chat_id")}}
        return True

    def release_polls(self) -> None:
        self.released.set()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # --- scripting helpers ---------------------------------------------------------------------------
    def push_message(self, text: str, user: int = OWNER, chat: int | None = None, chat_type: str = "private") -> None:
        self.update_counter += 1
        self.updates.put({"update_id": self.update_counter, "message": {
            "message_id": self.update_counter, "from": {"id": user}, "chat": {"id": chat if chat is not None else user, "type": chat_type}, "text": text}})

    def push_callback(self, data: str, message_id: int, user: int = OWNER, chat: int | None = None, chat_type: str = "private") -> None:
        self.update_counter += 1
        self.updates.put({"update_id": self.update_counter, "callback_query": {
            "id": f"cb{self.update_counter}", "from": {"id": user}, "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat if chat is not None else user, "type": chat_type}}}})

    def of(self, method: str) -> list[dict]:
        with self.lock:
            return [params for name, params, _ in self.calls if name == method]

    def last_text(self) -> str:
        for name, params, _ in reversed(self.calls):
            if name in ("sendMessage", "editMessageText"):
                return params.get("text", "")
        return ""

    def buttons(self, params: dict) -> list[dict]:
        return [button for row in params.get("reply_markup", {}).get("inline_keyboard", []) for button in row]


class LogCatcher(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


# ---- settings, client, screens ---------------------------------------------------------------------------


class SettingsTests(unittest.TestCase):
    def load(self, content) -> BotSettings:
        path = Path(tempfile.mkdtemp()) / "c.json"
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return AppSettings.load(path).bot

    def test_settings(self) -> None:
        self.assertFalse(AppSettings.load(Path(tempfile.mkdtemp()) / "none.json").bot.enabled)
        self.assertFalse(self.load({"telegram": {}}).enabled)
        good = self.load({"bot": {"token": TOKEN, "owner_id": OWNER}})
        self.assertEqual((good.enabled, good.owner_id, good.notify), (True, OWNER, True))
        self.assertNotIn("AAFake", repr(good), "the token never shows in repr")
        self.assertFalse(self.load({"bot": {"enabled": False, "token": TOKEN, "owner_id": OWNER}}).enabled)
        self.assertFalse(self.load({"bot": {"token": TOKEN, "owner_id": OWNER, "notify": False}}).notify)
        placeholder = self.load({"bot": {"token": "PUT_BOT_TOKEN_FROM_BOTFATHER_HERE", "owner_id": 0}})
        self.assertFalse(placeholder.enabled)
        for bad in ({"token": "nonsense", "owner_id": OWNER}, {"token": TOKEN, "owner_id": "123"}, {"token": TOKEN, "owner_id": True},
                    {"token": TOKEN, "owner_id": -5}, {"token": TOKEN}, "x"):
            loaded = self.load({"bot": bad})
            self.assertFalse(loaded.enabled, bad)
            self.assertTrue(loaded.note, bad)
            self.assertNotIn("AAFake", loaded.note, "a complaint never repeats the token")
        self.assertFalse(self.load("{broken").enabled)

    def test_the_switches_of_the_bot_must_be_real_booleans(self) -> None:
        for bad in ("false", "no", 0, 1, None, []):
            with self.subTest(key="enabled", bad=bad):
                loaded = self.load({"bot": {"token": TOKEN, "owner_id": OWNER, "enabled": bad}})
                self.assertFalse(loaded.enabled, "a value that is not a boolean never switches the bot on")
                self.assertIn("bot.enabled", loaded.note)
                self.assertNotIn("AAFake", loaded.note)
        self.assertTrue(self.load({"bot": {"token": TOKEN, "owner_id": OWNER, "enabled": True, "notify": True}}).enabled)

    def test_a_notify_that_is_not_a_boolean_silences_the_notifications_and_leaves_the_bot_on(self) -> None:
        for bad in ("false", "no", "yes", "true", 0, 1, None, []):
            with self.subTest(bad=bad):
                loaded = self.load({"bot": {"token": TOKEN, "owner_id": OWNER, "notify": bad}})
                self.assertTrue(loaded.enabled, "the bot is not switched off for it")
                self.assertFalse(loaded.notify, "and the notifications are off, never on")
                self.assertEqual(loaded.note, "", "note stays the reason why the bot is off")
                self.assertIn("bot.notify", loaded.warning)
                self.assertNotIn("AAFake", loaded.warning)
        good = self.load({"bot": {"token": TOKEN, "owner_id": OWNER, "notify": True}})
        self.assertEqual((good.notify, good.warning), (True, ""))


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeTelegram()
        self.api = bot_api.BotApi(TOKEN, self.fake.base)

    def tearDown(self) -> None:
        self.fake.stop()

    def test_success_and_errors(self) -> None:
        self.assertEqual(self.api.call("getMe")["username"], "fake_bot")
        self.fake.failures["sendMessage"] = [(429, {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 7}})]
        with self.assertRaises(bot_api.BotApiError) as caught:
            self.api.call("sendMessage", {"chat_id": 1, "text": "x"})
        self.assertEqual((caught.exception.code, caught.exception.retry_after), (429, 7.0))
        self.fake.failures["sendMessage"] = [(400, {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"})]
        with self.assertRaises(bot_api.BotApiError) as caught:
            self.api.call("sendMessage", {})
        self.assertIn("not modified", caught.exception.description)

    def test_null_parameters_are_left_out_and_photos_go_as_multipart(self) -> None:
        self.api.call("getUpdates", {"offset": None, "timeout": 0})
        self.assertNotIn("offset", self.fake.of("getUpdates")[0])
        self.api.call("sendPhoto", {"chat_id": 5, "caption": "hi"}, files={"photo": ("a.png", PNG, "image/png")})
        _, _, extra = self.fake.calls[-1]
        self.assertIn("multipart/form-data", extra["content_type"])
        self.assertIn(PNG, extra["multipart"])
        self.assertIn(b'name="chat_id"', extra["multipart"])

    def test_null_parameters_are_left_out_of_a_multipart_body_too(self) -> None:
        self.api.call("sendPhoto", {"chat_id": 5, "caption": None, "parse_mode": "HTML"}, files={"photo": ("a.png", PNG, "image/png")})
        _, _, extra = self.fake.calls[-1]
        self.assertIn(b'name="chat_id"', extra["multipart"])
        self.assertNotIn(b'name="caption"', extra["multipart"], "a null is not sent as the text 'null'")
        self.assertNotIn(b"null", extra["multipart"])

    def test_network_errors_never_carry_the_token(self) -> None:
        port = self.fake.port
        self.fake.stop()
        dead = bot_api.BotApi(TOKEN, f"http://127.0.0.1:{port}")
        with self.assertRaises(bot_api.BotNetworkError) as caught:
            dead.call("getMe", timeout=3)
        self.assertNotIn("AAFake", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.fake = FakeTelegram()  # for tearDown


class ConnectionCutTests(unittest.TestCase):
    def test_a_connection_cut_in_the_middle_of_an_answer_is_a_network_error(self) -> None:
        import socket

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)

        def serve() -> None:
            conn, _ = server.accept()
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n{\"ok\": tr")
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        api = bot_api.BotApi(TOKEN, f"http://127.0.0.1:{server.getsockname()[1]}")
        try:
            with self.assertRaises(bot_api.BotNetworkError) as caught:
                api.call("getMe", timeout=5)
            self.assertNotIn("AAFake", str(caught.exception))
        finally:
            server.close()


    def test_an_error_answer_cut_short_is_a_network_error_not_a_raw_exception(self) -> None:
        import socket

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)

        def serve() -> None:
            conn, _ = server.accept()
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n{\"ok\": fal")  # (the body of an ERROR answer)
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        api = bot_api.BotApi(TOKEN, f"http://127.0.0.1:{server.getsockname()[1]}")
        try:
            with self.assertRaises(bot_api.BotNetworkError) as caught:  # (an IncompleteRead used to escape and end the poll loop's round with a traceback)
                api.call("getMe", timeout=5)
            self.assertNotIn("AAFake", str(caught.exception))
            # (a server that closes with part of the request unread resets the connection instead: still a network error)
            self.assertIn(str(caught.exception), ("IncompleteRead", "ConnectionResetError", "ConnectionAbortedError"))
        finally:
            server.close()


class ScreenTests(unittest.TestCase):
    def state(self) -> dict:
        rooms = []
        kinds = ["recording", "closing", "nostream", "error", "checking", "finished", "offline", "stopped", "off"] * 2
        for index, kind in enumerate(kinds):
            rooms.append({
                "key": f"room{index}_" + "k" * 60, "id": f"id{index}", "name": f"Room <{index}> & co" if index == 0 else f"Room {index}",
                "folder": f"Room {index}", "url": f"https://www.bigo.tv/id{index}", "enabled": kind != "off", "kind": kind,
                "status": "ошибка: <b>bad</b>" if kind == "error" else kind, "since": time.time() - 300, "cover": True,
                "topic": "Топик <i>x</i>", "nick": "", "recording": {"started": time.time() - 3700, "part_bytes": 250_000_000, "parts": 2} if kind == "recording" else None,
            })
        return {"summary": {"recording": 2, "online": 6, "total": len(rooms), "off": 2, "errors": 2}, "rooms": rooms,
                "uploads": {"state": "ready", "account": "Tim <b>", "group": "TS | Bigo", "pending": 3, "uploading": 1, "uploaded": 99,
                            "uncertain": 1, "failed": 2, "backlog": 7},
                "disk": {"free": 30e9, "total": 120e9}, "web": {"url": ""}}

    def all_buttons(self, keyboard) -> list[dict]:
        return [b for row in keyboard for b in row]

    def test_home(self) -> None:
        text, keyboard = bot_screens.render_home(self.state(), True)
        self.assertIn("запись <b>2</b>", text)
        self.assertIn("Room &lt;0&gt; &amp; co", text, "names are escaped")
        self.assertNotIn("<b>bad</b>", text)
        self.assertIn("Tim &lt;b&gt;", text)
        self.assertIn("📦 Накопленное (9)", json.dumps(keyboard, ensure_ascii=False))
        for button in self.all_buttons(keyboard):
            self.assertLessEqual(len(button["callback_data"].encode()), 64)

    def test_home_without_a_hold_is_what_it_was_and_has_the_pause_button(self) -> None:
        state = self.state()
        self.assertNotIn("hold", state, "(an older state has none: the home screen reads it with a default)")
        text, keyboard = bot_screens.render_home(state, True)
        self.assertNotIn("приостановлена", text)
        self.assertNotIn("не пишутся", text)
        pause = [b for b in self.all_buttons(keyboard) if b["callback_data"] == "m:ps"]
        self.assertEqual([b["text"] for b in pause], ["⏸ Пауза записи"])

    def test_home_tells_about_a_pause_and_about_low_space_and_offers_to_resume(self) -> None:
        state = self.state()
        state["hold"] = {"paused": True, "disk_low": True, "reasons": ["мало места", "вручную"]}
        state["disk"] = {"free": 12e9, "total": 120e9, "reserve": 20e9, "resume": 30e9}
        state["rooms"][0]["kind"] = "held"
        state["rooms"][1]["kind"] = "held"
        text, keyboard = bot_screens.render_home(state, True)
        self.assertIn("⏸ Запись приостановлена вручную", text)
        self.assertIn("⚠️ Мало места на диске: запись приостановлена, продолжится, когда свободно будет 30.0 ГБ", text)
        self.assertIn("в эфире, но не пишутся: <b>2</b>", text)
        self.assertEqual([b["text"] for b in self.all_buttons(keyboard) if b["callback_data"] == "m:ps"], ["▶ Возобновить запись"])
        for button in self.all_buttons(keyboard):
            self.assertLessEqual(len(button["callback_data"].encode()), 64)
        state["hold"] = {"paused": False, "disk_low": False, "reasons": []}
        self.assertNotIn("приостановлена", bot_screens.render_home(state, True)[0])

    def test_home_tells_that_only_the_favorites_are_recorded_under_the_early_stage_and_not_that_recording_stopped(self) -> None:
        state = self.state()
        state["hold"] = {"paused": False, "disk_low": False, "reasons": ["только избранные"]}
        state["disk"] = {"free": 40e9, "total": 120e9, "reserve": 20e9, "resume": 30e9, "favorites_only": True, "favorites_only_below": 50e9, "favorites_only_resume": 60e9}
        text, _ = bot_screens.render_home(state, True)
        self.assertIn("⚠️ Мало места на диске: пишутся только избранные комнаты, остальные продолжатся, когда свободно будет 60.0 ГБ", text)
        self.assertNotIn("запись приостановлена", text)
        state["hold"] = {"paused": False, "disk_low": True, "reasons": ["мало места", "только избранные"]}
        text, _ = bot_screens.render_home(state, True)
        self.assertIn("Мало места на диске: запись приостановлена", text)
        self.assertNotIn("пишутся только избранные", text, "under the reserve one line says it: nothing is recorded")
        state["disk"] = {"free": 70e9, "total": 120e9, "reserve": 20e9, "resume": 30e9, "favorites_only": False}
        state["hold"] = {"paused": False, "disk_low": False, "reasons": []}
        self.assertNotIn("Мало места", bot_screens.render_home(state, True)[0])

    def test_a_held_room_has_its_own_emoji_and_label(self) -> None:
        row = {**self.state()["rooms"][0], "kind": "held", "status": "пауза: мало места"}
        text, _ = bot_screens.render_room(row)
        self.assertIn("⏸", text)
        self.assertIn("в эфире, запись приостановлена", text)
        self.assertEqual(bot_screens.KIND_EMOJI["held"], "⏸")

    def test_the_card_of_a_tango_room_names_the_site_and_shows_the_handle_and_a_bigo_card_is_what_it_was(self) -> None:
        bigo = self.state()["rooms"][0]
        before, _ = bot_screens.render_room(bigo)
        with_fields, _ = bot_screens.render_room({**bigo, "site": "bigo", "site_label": "Bigo"})
        self.assertEqual(with_fields, before, "a Bigo room shows no site")
        self.assertIn("ID: <code>id0</code>\n", before)
        tango = {**bigo, "id": "@storm_tiger", "site": "tango", "site_label": "Tango", "url": "https://www.tango.me/storm_tiger"}
        text, keyboard = bot_screens.render_room(tango)
        self.assertIn("ID: <code>@storm_tiger</code> · Tango\n", text)
        self.assertIn("https://www.tango.me/storm_tiger", json.dumps(keyboard))

    def test_a_paid_tango_show_is_called_private_not_no_stream(self) -> None:
        rows = self.state()["rooms"]
        plain = next(row for row in rows if row["kind"] == "nostream")
        paid = {**plain, "id": "@storm", "name": "Paid show", "site": "tango", "site_label": "Tango", "status": "PRIVATE", "private": True, "topic": "PRIVATE"}
        card, _ = bot_screens.render_room(paid)
        self.assertIn("Статус: PRIVATE\n", card)
        self.assertNotIn("поток недоступен", card)
        self.assertIn("🟡", card, "still an online room")
        old_card, _ = bot_screens.render_room(plain)
        self.assertIn("Статус: онлайн, поток недоступен", old_card, "a room without the flag is what it was")
        self.assertIn("Статус: онлайн, поток недоступен", bot_screens.render_room({**plain, "private": False})[0])
        home, _ = bot_screens.render_home({**self.state(), "rooms": [paid, plain]}, True)
        self.assertIn("🟡 Paid show · PRIVATE", home)
        self.assertIn(f"🟡 {plain['name']} · поток недоступен".replace("<", "&lt;").replace(">", "&gt;"), home)
        self.assertEqual(bot_screens.PRIVATE_LABEL, "PRIVATE")
        filtered, _ = bot_screens.render_rooms({**self.state(), "rooms": [paid]}, "o", 0)
        self.assertIn("Онлайн: 1", filtered, "the filter 'online' keeps it")

    def test_help_and_usage_mention_tango(self) -> None:
        self.assertIn("tango.me", bot_screens.help_text())
        self.assertIn("tango:имя", bot_screens.help_text())
        self.assertIn("bigo.tv", bot_screens.help_text())

    def test_what_is_a_room_reference_in_an_add_command(self) -> None:
        reference = bot_module._is_room_reference
        account = "DemoAccount01XXXXXXXXX"
        for token in ("123", "https://www.bigo.tv/demo03", "tango:stormtiger", "TANGO:@stormtiger", f"tango-{account}", "tango.me/stormtiger",
                      "https://www.tango.me/stormtiger", "https://m.tango.me/stream/" + account, "tango:", "https://tango.me/live"):
            with self.subTest(token):
                self.assertTrue(reference(token))
        for token in ("Anna", "Nova", "Cele77", "tangoanna", "tango-short", "https://evil.example/x", "Анна", "bigo.tv"):
            with self.subTest(token):
                self.assertFalse(reference(token))

    def test_rooms_pagination_and_filters(self) -> None:
        state = self.state()
        text, keyboard = bot_screens.render_rooms(state, "a", 0)
        self.assertIn("стр. 1/3", text)
        room_buttons = [b for row in keyboard[:-2] for b in row]
        self.assertEqual(len(room_buttons), bot_screens.PAGE_SIZE)
        self.assertTrue(room_buttons[0]["text"].startswith("🔴"), "recording rooms first")
        text, _ = bot_screens.render_rooms(state, "a", 99)
        self.assertIn("стр. 3/3", text, "a page past the end is clamped")
        text, keyboard = bot_screens.render_rooms(state, "f", 0)
        self.assertIn("Выключены: 2", text)
        text, _ = bot_screens.render_rooms({**state, "rooms": []}, "a", 0)
        self.assertIn("ничего не подходит", text)
        for button in self.all_buttons(keyboard):
            self.assertLessEqual(len(button["callback_data"].encode()), 64, button)

    def test_room_and_confirm(self) -> None:
        row = self.state()["rooms"][0]
        text, keyboard = bot_screens.render_room(row)
        self.assertIn("Запись идёт: 1:01:", text)
        self.assertIn("Текущая часть: 250 МБ", text)
        self.assertIn("Топик &lt;i&gt;x&lt;/i&gt;", text)
        callbacks = [b["callback_data"] for b in self.all_buttons(keyboard) if "callback_data" in b]
        self.assertTrue(any(c.startswith("a:x:") for c in callbacks), "an enabled room offers Stop")
        self.assertTrue(any("url" in b for b in self.all_buttons(keyboard)))
        for c in callbacks:
            self.assertLessEqual(len(c.encode()), 64)
        text, keyboard = bot_screens.confirm_screen("Удалить?", "x", "Да", "d:abc", "r:abc")
        self.assertTrue(keyboard[0][1]["callback_data"].startswith("y:d:abc:"))
        stamp = keyboard[0][1]["callback_data"].rsplit(":", 1)[1]
        minutes = BotTiming().confirm_valid_minutes
        self.assertTrue(bot_screens.stamp_fresh(stamp, valid_minutes=minutes))
        self.assertFalse(bot_screens.stamp_fresh(stamp, time.time() + 3600, valid_minutes=minutes))
        self.assertFalse(bot_screens.stamp_fresh("zzzz!!", valid_minutes=minutes))

    def test_the_confirmation_screens_of_the_actions_are_functions_of_the_screens_module(self) -> None:
        def parts(screen):
            text, keyboard = screen
            return text, [keyboard[0][0]["callback_data"], keyboard[0][1]["callback_data"].rsplit(":", 1)[0]], keyboard[0][1]["text"]

        self.assertEqual(
            parts(bot_screens.stop_recording_screen("A <b>", "abc", "r:abc")),
            ("<b>Остановить запись?</b>\n\nA &lt;b&gt;\n\nИдёт запись. Часть будет корректно закрыта и уйдёт в Telegram как обычно. "
             "Пока вы не нажмёте «Старт», комната записываться не будет.", ["n:r:abc", "y:x:abc"], "Остановить"),
        )
        self.assertEqual(
            parts(bot_screens.remove_room_screen("A", "abc", "r:abc")),
            ("<b>Удалить комнату?</b>\n\nA\n\nИз списка комната уйдёт, записи на диске останутся.", ["n:r:abc", "y:d:abc"], "Удалить"),
        )
        info = {"backlog_files": 3, "backlog_bytes": 3_000_000_000, "failed_files": 1, "failed_bytes": 5_000_000, "delete_after_upload": 0}
        self.assertEqual(
            parts(bot_screens.backlog_screen(info)),
            ("<b>Отправить накопленные записи?</b>\n\nЗакрытые раньше записи: 3 шт., 3.0 ГБ.\n"
             "Отправка не удалась после всех попыток: 1 шт., 5 МБ.\n\nОни уйдут в Telegram после свежих записей. Файлы на диске остаются.",
             ["n:-", "y:bk"], "Отправить"),
        )
        erasing = bot_screens.backlog_screen({**info, "delete_after_upload": 1})[0]
        self.assertIn("<b>Каждый файл после подтверждённой отправки будет безвозвратно удалён с диска</b> (не в корзину).", erasing)
        self.assertEqual(parts(bot_screens.start_all_screen())[1:], (["n:-", "y:bs"], "Включить"))
        self.assertEqual(
            parts(bot_screens.stop_all_screen(2))[0],
            "<b>Выключить мониторинг у всех комнат?</b>\n\nСейчас идёт запись: 2. Части будут корректно закрыты и уйдут в Telegram.\n"
            "Пока вы не включите комнаты снова, они записываться не будут.",
        )
        self.assertEqual(
            parts(bot_screens.stop_all_screen(0))[0],
            "<b>Выключить мониторинг у всех комнат?</b>\n\nПока вы не включите комнаты снова, они записываться не будут.",
        )
        self.assertEqual(
            parts(bot_screens.pause_screen(2)),
            ("<b>Приостановить запись?</b>\n\nСейчас идёт запись: 2. Части будут корректно закрыты и уйдут в Telegram.\n"
             "Новые записи не начнутся, пока вы не возобновите запись; отправка в Telegram продолжается.", ["n:-", "y:ps"], "Приостановить"),
        )
        self.assertNotIn("Сейчас идёт запись", bot_screens.pause_screen(0)[0])
        self.assertEqual(parts(bot_screens.restart_screen())[1:], (["n:-", "y:rs"], "Перезапустить"))
        self.assertEqual(parts(bot_screens.quit_screen())[1:], (["n:-", "y:qt"], "Остановить"))


# ---- the whole bot against the fake Telegram --------------------------------------------------------------------


class FitTests(unittest.TestCase):
    def test_a_message_is_cut_at_a_line_and_never_inside_an_entity_or_a_tag(self) -> None:
        fit = bot_screens.fit
        self.assertEqual(fit("short", 100), "short")
        lines = "\n".join(f"<b>room {n}</b> a &amp; b &lt;tag&gt;" for n in range(40))
        cut = fit(lines, 200)
        self.assertLessEqual(len(cut), 200)
        self.assertTrue(cut.endswith("&lt;tag&gt;"), cut[-30:])
        self.assertEqual(cut.count("<b>"), cut.count("</b>"))
        inside_entity = "x" * 45 + "&amp;" + "y" * 20
        self.assertNotRegex(fit(inside_entity, 48), r"&\w*$")
        inside_tag = "x" * 45 + "<b>bold</b>" + "y" * 20
        self.assertNotRegex(fit(inside_tag, 47), r"<[^>]*$")
        long_word = "z" * 500
        self.assertEqual(len(fit(long_word, 100)), 100)
        words = " ".join(["word"] * 100)
        self.assertTrue(fit(words, 101).endswith("word"))

    def test_every_message_goes_through_it(self) -> None:
        sent: list[dict] = []

        class Recorder:
            def call(self, method, params=None, **kw):
                sent.append(params)
                return {"message_id": 1}

        bot = bot_module.TelegramBot(BotSettings(enabled=True, token=TOKEN, owner_id=OWNER), types.SimpleNamespace(monitor=None), lambda t, l: None, Path(tempfile.mkdtemp()) / "b.json")  # type: ignore[arg-type]
        bot.api = Recorder()  # type: ignore[assignment]
        bot._send(OWNER, "&amp; " * 2000)
        self.assertLessEqual(len(sent[0]["text"]), bot_screens.MESSAGE_LIMIT)
        self.assertNotRegex(sent[0]["text"], r"&\w*$")


class NotificationFeedTests(unittest.TestCase):
    """Which events of the delivery are trouble for the owner: the texts are built from the names the emitting code uses."""

    def feed_of(self, *texts: str):
        from datetime import datetime

        from live_recorder.bot.notifications import NotificationFeed

        events = [(datetime.now(), "Room one", text) for text in texts]
        feed = NotificationFeed(types.SimpleNamespace(events_since=lambda moment: events))
        return feed.next_message(True, BotTiming(notify_throttle_seconds=0))

    def test_every_notice_of_the_delivery_that_means_trouble_reaches_the_owner(self) -> None:
        from live_recorder.delivery import notices

        troubles = [
            "ошибка отправки (1/5): сеть", f"{notices.NOTICE_TASK_CRASHED} (pump): x", f"{notices.NOTICE_UNCONFIRMED}, сверяю с темой: x",
            f"{notices.NOTICE_TOPIC} недоступна: x", f"{notices.NOTICE_TOPIC} удалена или закрыта: x", f"{notices.NOTICE_NOT_DELETED} a.mp4: x",
            "ошибка: HLS недоступен",
        ]
        for text in troubles:
            self.assertIsNotNone(self.feed_of(text), text)

    def test_a_private_show_is_not_news_for_the_owner_like_any_online_without_stream_status(self) -> None:
        from live_recorder.streaming.monitor import STATUS_NO_STREAM, STATUS_PRIVATE

        self.assertIsNone(self.feed_of(STATUS_NO_STREAM))
        self.assertIsNone(self.feed_of(STATUS_PRIVATE))
        self.assertIsNone(self.feed_of(STATUS_PRIVATE, STATUS_NO_STREAM))

    def test_the_words_of_the_notices_are_what_they_were_and_other_notices_are_not_trouble(self) -> None:
        from live_recorder.delivery import notices

        self.assertEqual(
            notices.PROBLEM_NOTICES, ("отправка не подтверждена", "тема в Telegram", "сбой внутри отправки", "не удалось удалить"),
        )
        self.assertIsNone(self.feed_of("Telegram просит подождать 30 с"))
        self.assertIsNone(self.feed_of("не установлен cryptg: большие файлы будут отправляться медленно"))


class NotificationMemoryTests(unittest.TestCase):
    def test_the_throttle_memory_forgets_what_has_expired(self) -> None:
        from datetime import datetime

        from live_recorder.bot.notifications import NotificationFeed

        events: list = []
        feed = NotificationFeed(types.SimpleNamespace(events_since=lambda moment: events))
        timing = BotTiming(notify_throttle_seconds=0.05)
        events[:] = [(datetime.now(), f"Room {number}", "ошибка: x") for number in range(30)]
        self.assertIsNotNone(feed.next_message(True, timing))
        self.assertEqual(len(feed._announced), 30)
        time.sleep(0.12)
        events[:] = [(datetime.now(), "Another room", "ошибка: y")]
        self.assertIsNotNone(feed.next_message(True, timing))
        self.assertEqual(list(feed._announced), ["Another room|ошибка"], "the 30 old keys were dropped: the memory does not grow for ever")


class BotFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        import shutil

        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        self.store = RoomStore(base / "rooms.json")
        for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha"), Room("OFF999", "Parked", enabled=False)):
            self.store.add(room)
        self.app = h.application(self.store, self.paths)
        self.uploads = self.app.uploads
        self.monitor = self.app.monitor
        self.monitor.start()
        self.exits: list[str] = []
        self.backend = self.app.make_backend(request_exit=self.exits.append)
        self.fake = FakeTelegram()
        self.statuses: list[tuple[str, str]] = []
        self.settings = BotSettings(enabled=True, token=TOKEN, owner_id=OWNER, notify=True, api_base=self.fake.base)
        self.state_file = base / "bot.json"
        self.catcher = LogCatcher()
        self.catcher.setLevel(logging.DEBUG)
        LOG.addHandler(self.catcher)
        self._old_level = LOG.level
        LOG.setLevel(logging.DEBUG)
        self.bot: bot_module.TelegramBot | None = None

    def tearDown(self) -> None:
        self.fake.release_polls()   # the bot's long poll answers at once, so that stopping does not wait for it
        if self.bot is not None:
            self.bot.stop()
        LOG.removeHandler(self.catcher)
        LOG.setLevel(self._old_level)
        self.fake.stop()
        h.stop_monitor(self.monitor)
        for path in list(self.app.registry.snapshot()):
            self.app.registry.remove(path)
        self.tmp.cleanup()

    def start(self, preload=None) -> bot_module.TelegramBot:
        if preload:
            preload()
        self.bot = bot_module.TelegramBot(self.settings, self.backend, lambda t, l: self.statuses.append((t, l)), self.state_file, TIMING)
        self.bot.start()
        self.assertTrue(wait_until(lambda: self.bot.status.startswith("работает")), self.bot.status)
        return self.bot

    def panel(self) -> int:
        self.fake.push_message("/start")
        self.assertTrue(wait_until(lambda: any("<b>Live Recorder</b>" in p.get("text", "") for p in self.fake.of("sendMessage"))))
        return next(p for p in self.fake.of("sendMessage") if "<b>Live Recorder</b>" in p.get("text", "")) and self.fake.next_id

    def press(self, data: str, message_id: int) -> None:
        before = len(self.fake.of("answerCallbackQuery"))
        self.fake.push_callback(data, message_id)
        self.assertTrue(wait_until(lambda: len(self.fake.of("answerCallbackQuery")) > before), data)
        time.sleep(0.15)

    def room(self, key: str) -> Room:
        return next(r for r in self.store.snapshot() if r.key == key)

    def digest(self, key: str) -> str:
        return bot_screens.key_hash(key)

    # ---- startup ----------------------------------------------------------------------------------------
    def test_startup_sequence_and_the_start_announcement(self) -> None:
        self.start()
        names = [name for name, _, _ in self.fake.calls]
        self.assertEqual(names[:4], ["getMe", "deleteWebhook", "setMyCommands", "getUpdates"])
        self.assertEqual(self.fake.calls[3][1]["offset"], -1)
        self.assertEqual(self.bot.username, "fake_bot")
        self.assertEqual(self.backend.bot_status, "@fake_bot")
        self.assertTrue(wait_until(lambda: any("Live Recorder запущен" in p.get("text", "") for p in self.fake.of("sendMessage"))))
        self.assertEqual(self.fake.of("sendMessage")[0]["chat_id"], OWNER)

    def test_pending_updates_from_before_the_start_are_dropped(self) -> None:
        def preload():
            self.fake.push_callback("y:qt:" + bot_screens._minutes_base36(), 55)   # a stale "yes, stop the program"
            self.fake.push_message("/add somebody")
        self.start(preload)
        time.sleep(0.8)
        self.assertEqual(self.exits, [])
        self.assertNotIn("somebody", [r.key for r in self.store.snapshot()])

    def test_a_dead_token_switches_the_bot_off(self) -> None:
        self.fake.failures["getMe"] = [(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})]
        self.bot = bot_module.TelegramBot(self.settings, self.backend, lambda t, l: self.statuses.append((t, l)), self.state_file, TIMING)
        self.bot.start()
        self.assertTrue(wait_until(lambda: any("недействителен" in t for t, _ in self.statuses)))
        self.assertTrue(wait_until(lambda: not self.bot._threads[0].is_alive()))
        self.assertEqual(self.backend.bot_status, "")

    def test_after_a_dead_token_nothing_is_sent_or_edited_any_more(self) -> None:
        fast = dataclasses.replace(TIMING, notify_tick_seconds=0.1, refresh_seconds=0.2)
        self.bot = bot_module.TelegramBot(self.settings, self.backend, lambda t, l: self.statuses.append((t, l)), self.state_file, fast)
        self.bot.start()
        self.assertTrue(wait_until(lambda: self.bot.status.startswith("работает")), self.bot.status)
        self.panel()
        self.fake.failures["getUpdates"] = [(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})]
        self.assertTrue(wait_until(lambda: any("недействителен" in t for t, _ in self.statuses)))
        self.assertTrue(wait_until(lambda: not self.bot._threads[0].is_alive()))
        time.sleep(0.5)
        sent, edited, calls = len(self.fake.of("sendMessage")), len(self.fake.of("editMessageText")), len(self.fake.calls)
        self.backend.stop_room("demo03")                                      # the open panel would be redrawn
        self.monitor.add_event("Bravo demo03", status_msg(STATUS_RECORDING))                  # and an announcement would be sent
        self.bot.announce_stopping(False)                                     # and so would the farewell
        time.sleep(0.8)
        self.assertEqual(len(self.fake.of("editMessageText")), edited, "the panel is not redrawn")
        self.assertEqual(len(self.fake.of("sendMessage")), sent, "nothing is announced")
        self.assertEqual(len(self.fake.calls), calls, "not a single request after the token was refused")

    # ---- who may talk ---------------------------------------------------------------------------------------
    def test_only_the_owner_is_answered(self) -> None:
        self.start()
        sent_before = len(self.fake.of("sendMessage"))
        self.fake.push_message("/start", user=42)                                   # a stranger
        self.fake.push_message("/start", user=OWNER, chat=-100500, chat_type="supergroup")   # the owner, but in a group
        self.fake.push_callback("m:qt", 77, user=42)
        self.fake.push_callback(f"y:qt:{bot_screens._minutes_base36()}", 77, user=42)
        self.fake.push_message("/add evilroom", user=42)
        time.sleep(1.0)
        self.assertEqual(len(self.fake.of("sendMessage")), sent_before, "strangers get no answer at all")
        self.assertEqual(self.fake.of("answerCallbackQuery"), [])
        self.assertEqual(self.exits, [])
        self.assertNotIn("evilroom", [r.key for r in self.store.snapshot()])

    # ---- panel and navigation -----------------------------------------------------------------------------
    def test_panel_rooms_and_room_screens(self) -> None:
        self.start()
        message_id = self.panel()
        self.press("l:a:0", message_id)
        edit = self.fake.of("editMessageText")[-1]
        self.assertIn("<b>Комнаты</b>", edit["text"])
        self.assertEqual(edit["message_id"], message_id)
        digest = self.digest("demo03")
        self.assertIn(f"r:{digest}", [b.get("callback_data") for b in self.fake.buttons(edit)])
        self.press(f"r:{digest}", message_id)
        self.assertIn("Bravo", self.fake.of("editMessageText")[-1]["text"])
        self.press("h", message_id)
        self.assertIn("<b>Live Recorder</b>", self.fake.of("editMessageText")[-1]["text"])

    def test_start_stop_check_from_the_room_screen(self) -> None:
        self.start()
        message_id = self.panel()
        digest = self.digest("demo03")
        self.press(f"a:x:{digest}", message_id)                           # not recording: stops at once
        self.assertFalse(self.room("demo03").enabled)
        self.assertIn("Мониторинг выключен", self.fake.of("answerCallbackQuery")[-1]["text"])
        wait_until(lambda: not self.monitor.runtimes["demo03"].thread.is_alive(), 10)
        self.press(f"a:s:{digest}", message_id)
        self.assertTrue(self.room("demo03").enabled)
        self.press(f"a:c:{digest}", message_id)
        self.assertIn("Проверяю", self.fake.of("answerCallbackQuery")[-1]["text"])
        parked = self.digest("off999")
        self.press(f"a:c:{parked}", message_id)                           # a parked room cannot be checked: a clear refusal
        self.assertTrue(self.fake.of("answerCallbackQuery")[-1].get("show_alert"))

    def test_stopping_a_recording_asks_first_and_stale_confirmations_are_refused(self) -> None:
        self.start()
        message_id = self.panel()
        self.monitor.runtimes["demo03"].status = STATUS_RECORDING
        self.backend.invalidate()
        digest = self.digest("demo03")
        self.press(f"a:x:{digest}", message_id)
        text = self.fake.of("editMessageText")[-1]["text"]
        self.assertIn("Остановить запись?", text)
        self.assertTrue(self.room("demo03").enabled, "nothing happened yet")
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:"))
        stamp = yes.rsplit(":", 1)[1]
        old = bot_screens._minutes_base36(time.time() - 3600)
        self.press(yes.replace(stamp, old), message_id)
        self.assertIn("устарело", self.fake.of("answerCallbackQuery")[-1]["text"])
        self.assertTrue(self.room("demo03").enabled)
        self.press(yes, message_id)
        self.assertFalse(self.room("demo03").enabled)
        self.press(f"a:x:{digest}", message_id)                           # now disabled and still "recording": offers Start
        self.press(f"n:r:{digest}", message_id)
        self.assertIn("Bravo", self.fake.of("editMessageText")[-1]["text"])

    def test_delete_room_confirmation(self) -> None:
        self.start()
        message_id = self.panel()
        digest = self.digest("demo02")
        self.press(f"a:d:{digest}", message_id)
        self.assertIn("Удалить комнату?", self.fake.of("editMessageText")[-1]["text"])
        self.assertIn("demo02", [r.key for r in self.store.snapshot()])
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:"))
        self.press(yes, message_id)
        self.assertNotIn("demo02", [r.key for r in self.store.snapshot()])
        self.press(f"r:{digest}", message_id)                             # a button of a room that is gone
        self.press(f"a:s:{digest}", message_id)
        self.assertIn("Такой комнаты уже нет", self.fake.of("answerCallbackQuery")[-1]["text"])

    def test_menu_confirmations_for_all_and_the_program(self) -> None:
        self.start()
        message_id = self.panel()
        for code, expect in (("bx", "Выключить мониторинг у всех"), ("bs", "Включить мониторинг у всех"),
                             ("rs", "Перезапустить программу?"), ("qt", "Остановить программу?")):
            self.press(f"m:{code}", message_id)
            edit = self.fake.of("editMessageText")[-1]
            self.assertIn(expect, edit["text"])
            self.assertEqual(self.exits, [] if code != "xx" else None)
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:"))
        self.press(yes, message_id)
        self.assertEqual(self.exits, ["stop"])
        self.assertIn("останавливается", self.fake.of("editMessageText")[-1]["text"])
        self.assertEqual(self.fake.of("editMessageText")[-1]["reply_markup"], {"inline_keyboard": []})

    def test_the_pause_button_asks_first_and_resuming_does_not(self) -> None:
        self.start()
        message_id = self.panel()
        self.press("m:ps", message_id)
        edit = self.fake.of("editMessageText")[-1]
        self.assertIn("Приостановить запись?", edit["text"])
        self.assertFalse(self.app.pause.paused, "a question, not an action")
        self.press("n:-", message_id)  # «Отмена»
        self.assertFalse(self.app.pause.paused)
        self.press("m:ps", message_id)
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:ps:"))
        self.press(yes, message_id)
        self.assertTrue(self.app.pause.paused)
        self.assertIn("приостановлена", self.fake.of("answerCallbackQuery")[-1]["text"])
        self.assertTrue(wait_until(lambda: "Запись приостановлена вручную" in self.fake.of("editMessageText")[-1]["text"]), "the home screen says so")
        buttons = [b["text"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1])]
        self.assertIn("▶ Возобновить запись", buttons)
        before = len(self.fake.of("editMessageText"))
        self.press("m:ps", message_id)
        self.assertFalse(self.app.pause.paused, "one press resumes: no question")
        self.assertIn("возобновляется", self.fake.of("answerCallbackQuery")[-1]["text"])
        self.assertGreater(len(self.fake.of("editMessageText")), before)
        self.assertIn("⏸ Пауза записи", [b["text"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1])])

    def test_a_stale_pause_confirmation_does_nothing(self) -> None:
        self.start()
        message_id = self.panel()
        self.press("y:ps:0", message_id)
        self.assertIn("устарело", self.fake.of("answerCallbackQuery")[-1]["text"])
        self.assertFalse(self.app.pause.paused)

    def test_the_start_announcement_reminds_of_a_pause_that_was_left_on(self) -> None:
        self.app.pause.set(True)
        self.start()
        self.assertTrue(wait_until(lambda: any("Live Recorder запущен" in p.get("text", "") for p in self.fake.of("sendMessage"))))
        text = next(p["text"] for p in self.fake.of("sendMessage") if "Live Recorder запущен" in p.get("text", ""))
        self.assertIn("Запись приостановлена вручную", text)

    def test_the_start_announcement_has_no_such_line_without_a_pause(self) -> None:
        self.start()
        self.assertTrue(wait_until(lambda: any("Live Recorder запущен" in p.get("text", "") for p in self.fake.of("sendMessage"))))
        text = next(p["text"] for p in self.fake.of("sendMessage") if "Live Recorder запущен" in p.get("text", ""))
        self.assertNotIn("приостановлена", text)

    def announcement(self) -> str:
        self.assertTrue(wait_until(lambda: any("Live Recorder запущен" in p.get("text", "") for p in self.fake.of("sendMessage"))))
        return next(p["text"] for p in self.fake.of("sendMessage") if "Live Recorder запущен" in p.get("text", ""))

    def test_the_start_announcement_tells_that_the_disk_was_already_low(self) -> None:
        """The guard measures before the bot exists, so its own event is consumed by the feed's baseline: the owner is told here."""
        from types import SimpleNamespace

        from live_recorder.core.settings import DiskSettings

        guard = self.app.disk_guard
        guard.settings = DiskSettings()  # (the test application has the guard off)
        guard._usage = lambda path: SimpleNamespace(free=12 * 10**9, total=120 * 10**9)
        guard.tick()
        self.assertTrue(guard.low)
        self.backend.projection._disk = (time.monotonic() + 3600, {"free": 12 * 10**9, "total": 120 * 10**9})  # (a cache that stays valid)
        self.start()
        text = self.announcement()
        self.assertIn("⚠️ Мало места на диске: свободно 12.0 ГБ, запись приостановлена до 30.0 ГБ", text)
        self.assertIn("Откройте панель", text.splitlines()[-1], "the line sits before the invitation")

    def test_the_start_announcement_tells_that_only_the_favorites_are_recorded(self) -> None:
        state = dict(self.backend.state())
        state["hold"] = {"paused": False, "disk_low": False, "reasons": ["только избранные"]}
        state["disk"] = {"free": 40 * 10**9, "total": 120 * 10**9, "favorites_only": True, "favorites_only_resume": 60 * 10**9}
        self.backend.state = lambda: state  # type: ignore[method-assign]
        self.start()
        text = self.announcement()
        self.assertIn("⚠️ Мало места на диске: свободно 40.0 ГБ, пишутся только избранные комнаты", text)
        self.assertNotIn("запись приостановлена", text)

    def test_the_start_announcement_has_no_disk_line_when_the_disk_is_not_low(self) -> None:
        state = dict(self.backend.state())
        state["hold"] = {"paused": False, "disk_low": False, "reasons": []}
        self.backend.state = lambda: state  # type: ignore[method-assign]
        self.start()
        self.assertNotIn("Мало места", self.announcement())

    def test_the_start_announcement_has_no_disk_line_when_the_state_has_no_hold(self) -> None:
        state = dict(self.backend.state())
        state.pop("hold", None)
        self.backend.state = lambda: state  # type: ignore[method-assign]
        self.start()
        self.assertNotIn("Мало места", self.announcement())

    def test_a_low_disk_announcement_copes_with_missing_numbers(self) -> None:
        state = dict(self.backend.state())
        state["hold"] = {"paused": False, "disk_low": True, "reasons": []}
        state["disk"] = {}
        self.backend.state = lambda: state  # type: ignore[method-assign]
        self.start()
        text = self.announcement()
        self.assertIn("⚠️ Мало места на диске, запись приостановлена\n", text)
        self.assertNotIn("свободно", text)

    def test_stop_all_start_all_and_notify_toggle(self) -> None:
        self.start()
        message_id = self.panel()
        self.press("m:bx", message_id)
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:"))
        self.press(yes, message_id)
        self.assertTrue(all(not r.enabled for r in self.store.snapshot()))
        self.assertTrue(self.bot.notify)
        self.press("m:nt", message_id)
        self.assertFalse(self.bot.notify)
        self.assertFalse(json.loads(self.state_file.read_text(encoding="utf-8"))["notify"], "the choice is remembered")
        again = bot_module.TelegramBot(self.settings, self.backend, lambda t, l: None, self.state_file, TIMING)
        self.assertFalse(again.notify)

    def test_backlog_confirmation_mentions_deleting_files(self) -> None:
        self.start()
        message_id = self.panel()
        self.press("m:bk", message_id)
        self.assertIn("Накопленных и неудавшихся записей нет", self.fake.of("answerCallbackQuery")[-1]["text"])
        original = self.backend.backlog
        self.backend.backlog = lambda: {"backlog_files": 4, "backlog_bytes": 4_000_000_000, "failed_files": 1, "failed_bytes": 10_000_000, "delete_after_upload": 1}  # type: ignore[method-assign]
        sent: list[int] = []
        self.backend.send_backlog = lambda: sent.append(1) or "В очередь отправки добавлено: 5"  # type: ignore[method-assign]
        self.press("m:bk", message_id)
        text = self.fake.of("editMessageText")[-1]["text"]
        self.assertIn("4 шт., 4.0 ГБ", text)
        self.assertIn("безвозвратно удалён с диска", text)
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:"))
        self.press(yes, message_id)
        self.assertEqual(sent, [1])
        self.backend.backlog = original  # type: ignore[method-assign]

    def test_thumbnail_is_sent_as_a_photo(self) -> None:
        self.start()
        message_id = self.panel()
        digest = self.digest("demo03")
        self.press(f"a:p:{digest}", message_id)
        self.assertIn("Миниатюры пока нет", self.fake.of("answerCallbackQuery")[-1]["text"])
        self.backend.covers.fetch = lambda url, referer="": covers_module._Thumb(url, time.monotonic(), PNG, "image/png")  # type: ignore[method-assign]
        try:
            self.monitor.runtimes["demo03"].cover = "https://esx.bigo.sg/x_2.jpg"
            self.press(f"a:p:{digest}", message_id)
            self.assertTrue(wait_until(lambda: any(name == "sendPhoto" for name, _, _ in self.fake.calls)))
        finally:
            del self.backend.covers.fetch
        _, _, extra = next(c for c in self.fake.calls if c[0] == "sendPhoto")
        self.assertIn(PNG, extra["multipart"])
        self.assertIn("Bravo".encode(), extra["multipart"])

    # ---- commands ------------------------------------------------------------------------------------------------
    def test_commands(self) -> None:
        self.start()
        self.fake.push_message("/add https://www.bigo.tv/NewRoom77 Nova Name")
        self.assertTrue(wait_until(lambda: any(r.key == "newroom77" for r in self.store.snapshot())))
        self.assertEqual(next(r for r in self.store.snapshot() if r.key == "newroom77").name, "Nova Name")
        self.assertTrue(wait_until(lambda: "Добавлено" in self.fake.last_text()))
        self.fake.push_message("/add NewRoom77")
        self.assertTrue(wait_until(lambda: "уже есть" in self.fake.last_text()))
        self.fake.push_message("/add https://evil.example/x")
        self.assertTrue(wait_until(lambda: "bigo.tv" in self.fake.last_text()))
        self.fake.push_message("/add")
        self.assertTrue(wait_until(lambda: "Использование" in self.fake.last_text()))
        self.fake.push_message("/add\nhttps://www.bigo.tv/Line55")  # a new line ends the command as well
        self.assertTrue(wait_until(lambda: any(r.key == "line55" for r in self.store.snapshot())))
        self.fake.push_message("/mute")
        self.assertTrue(wait_until(lambda: not self.bot.notify))
        self.fake.push_message("/unmute")
        self.assertTrue(wait_until(lambda: self.bot.notify))
        self.fake.push_message("hello?")
        self.assertTrue(wait_until(lambda: "/panel" in self.fake.last_text()))
        self.fake.push_message("/rooms")
        self.assertTrue(wait_until(lambda: "<b>Комнаты</b>" in self.fake.last_text()))
        self.fake.push_message("/panel@fake_bot")
        self.assertTrue(wait_until(lambda: self.fake.last_text().startswith("<b>Live Recorder</b>")))

    # ---- notifications ------------------------------------------------------------------------------------------------
    def test_notifications_are_batched_throttled_and_can_be_muted(self) -> None:
        self.start()
        base = len(self.fake.of("sendMessage"))
        self.monitor.add_event("Bravo demo03", status_msg(STATUS_RECORDING))
        self.monitor.add_event("Alpha demo02", status_msg(STATUS_RECORDING))
        self.monitor.add_event("Cele DEMO04", status_msg(STATUS_OFFLINE))                      # not interesting
        self.monitor.add_event("Bravo demo03", "отправлено в Telegram · 113 МБ")   # not interesting
        self.assertTrue(wait_until(lambda: len(self.fake.of("sendMessage")) > base, 8))
        text = self.fake.of("sendMessage")[base]["text"]
        self.assertIn("Bravo demo03</b>: запись началась", text)
        self.assertIn("Alpha", text)
        self.assertNotIn("оффлайн", text)
        self.assertNotIn("отправлено", text)
        self.assertEqual(len(self.fake.of("sendMessage")), base + 1, "one message for the batch")
        base = len(self.fake.of("sendMessage"))
        self.monitor.add_event("Alpha demo02", "ошибка: <HLS> недоступен")
        self.assertTrue(wait_until(lambda: len(self.fake.of("sendMessage")) > base, 8))
        self.assertIn("&lt;HLS&gt;", self.fake.of("sendMessage")[base]["text"], "escaped")
        base = len(self.fake.of("sendMessage"))
        self.monitor.add_event("Alpha demo02", "ошибка: другая причина")
        self.monitor.add_event("Cele DEMO04", "ошибка отправки (1/5): сеть")   # another room: this one is announced
        self.assertTrue(wait_until(lambda: len(self.fake.of("sendMessage")) > base, 8))
        announced = self.fake.of("sendMessage")[base]["text"]
        self.assertIn("Cele DEMO04", announced)
        self.assertNotIn("другая причина", announced, "the same room's errors are announced once per half hour")
        self.assertEqual(len(self.fake.of("sendMessage")), base + 1)
        self.fake.push_message("/mute")
        self.assertTrue(wait_until(lambda: not self.bot.notify))
        self.assertTrue(wait_until(lambda: "выключены" in self.fake.last_text()))
        base = len(self.fake.of("sendMessage"))
        self.monitor.add_event("Bravo demo03", status_msg(STATUS_FINISHED))
        time.sleep(5 * TIMING.notify_tick_seconds)   # the background loop has looked at it more than once
        self.assertEqual(len(self.fake.of("sendMessage")), base, "muted")
        self.fake.push_message("/unmute")
        self.assertTrue(wait_until(lambda: self.bot.notify))
        self.monitor.add_event("Bravo demo03", status_msg(STATUS_FINISHED))
        self.assertTrue(wait_until(lambda: any("эфир завершён" in p["text"] for p in self.fake.of("sendMessage")[base:]), 8), "and announced again")

    def test_events_from_before_the_start_are_not_replayed(self) -> None:
        self.monitor.add_event("Bravo demo03", status_msg(STATUS_RECORDING))
        time.sleep(0.05)
        self.start()
        time.sleep(5 * TIMING.notify_tick_seconds)
        self.assertFalse(any("запись началась" in p.get("text", "") for p in self.fake.of("sendMessage")))

    def test_the_open_panel_refreshes_by_itself(self) -> None:
        bot = self.start()
        bot.timing = dataclasses.replace(TIMING, refresh_seconds=0.5)
        message_id = self.panel()
        before = len(self.fake.of("editMessageText"))
        self.backend.stop_room("demo03")
        self.assertTrue(wait_until(lambda: len(self.fake.of("editMessageText")) > before, 8))
        self.assertIn("выкл <b>2</b>", self.fake.of("editMessageText")[-1]["text"])
        self.assertEqual(self.fake.of("editMessageText")[-1]["message_id"], message_id)
        # The screen shows the time of its last update, so it changes every second whenever it is drawn again: how often it
        # is drawn is what `refresh_seconds` decides. A long one is read at once, and the panel is left alone.
        bot.timing = dataclasses.replace(TIMING, refresh_seconds=60.0)
        time.sleep(0.5)   # a refresh that was already under way is over
        steady = len(self.fake.of("editMessageText"))
        time.sleep(1.5)
        extra = [edit["text"] for edit in self.fake.of("editMessageText")[steady:]]
        self.assertEqual(extra, [], "no edits between two refreshes")

    # ---- trouble ---------------------------------------------------------------------------------------------------
    def test_conflict_flood_wait_and_network_loss_are_survived(self) -> None:
        self.start()
        self.fake.failures["getUpdates"] = [(409, {"ok": False, "error_code": 409, "description": "Conflict: terminated by other getUpdates request"})]
        self.assertTrue(wait_until(lambda: any("уже читает другая программа" in t for t, _ in self.statuses), 8))
        before = len(self.fake.of("sendMessage"))
        self.fake.push_message("/start")   # the poll loop waited the short conflict pause and reads again
        self.assertTrue(wait_until(lambda: len(self.fake.of("sendMessage")) > before, 8), "still answering after the conflict")
        self.fake.failures["sendMessage"] = [(429, {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 1}})]
        base = len(self.fake.of("sendMessage"))
        self.bot._send(OWNER, "after flood wait")
        self.assertEqual(len(self.fake.of("sendMessage")), base + 2, "retried once after the wait")

    def test_a_broken_reply_does_not_kill_the_poll_thread(self) -> None:
        bot = self.start()
        original = bot.api.call
        broken = {"left": 1}

        def flaky(method, *args, **kwargs):
            if method == "getUpdates" and broken["left"]:
                broken["left"] -= 1
                raise RuntimeError("a reply that makes no sense")
            return original(method, *args, **kwargs)

        bot.api.call = flaky  # type: ignore[method-assign]
        self.assertTrue(wait_until(lambda: broken["left"] == 0, 10))
        self.fake.push_message("/start")
        self.assertTrue(
            wait_until(lambda: any("<b>Live Recorder</b>" in p.get("text", "") for p in self.fake.of("sendMessage")), 15),
            "still answering after the failure",
        )
        self.assertTrue(any(thread.is_alive() and thread.name == "bot" for thread in bot._threads))

    def test_the_refresh_and_a_button_press_take_turns(self) -> None:
        bot = self.start()
        message_id = self.panel()
        results: list[str] = []
        bot.panel.lock.acquire()
        try:
            confirm = bot_screens.confirm_screen("Sure?", "text", "Yes", "x:abc", "-")
            query = {"message": {"chat": {"id": OWNER}, "message_id": message_id}}
            presser = threading.Thread(target=lambda: (bot.panel.show_confirm(query, confirm), results.append("confirm")))
            refresher = threading.Thread(target=lambda: (bot.panel.refresh(), results.append("refresh")))
            presser.start()
            refresher.start()
            time.sleep(0.4)
            self.assertEqual(results, [], "both wait while the panel is being decided")
        finally:
            bot.panel.lock.release()
        presser.join(10)
        refresher.join(10)
        self.assertEqual(sorted(results), ["confirm", "refresh"])

    def test_a_refused_button_goes_back_to_the_screen_shown_and_never_to_a_confirmation(self) -> None:
        from live_recorder.bot.panel import Panel

        bot = self.start()
        message_id = self.panel()
        self.press("l:a:0", message_id)
        self.assertEqual(bot.panel.current_screen(), "l:a:0")
        bot.panel.current = Panel(OWNER, message_id, "confirm")
        self.assertEqual(bot.panel.current_screen(), "h")
        bot.panel.current = None
        self.assertEqual(bot.panel.current_screen(), "h")

    def test_the_panel_says_its_last_word_when_the_program_goes_away_and_is_forgotten(self) -> None:
        bot = self.start()
        message_id = self.panel()
        before = len(self.fake.of("editMessageText"))
        bot.panel.close({"message": {"chat": {"id": OWNER}, "message_id": message_id}}, "Программа останавливается…")
        self.assertIsNone(bot.panel.current)
        edits = self.fake.of("editMessageText")
        self.assertEqual(len(edits), before + 1)
        self.assertEqual((edits[-1]["text"], edits[-1]["message_id"]), ("Программа останавливается…", message_id))

    def test_a_button_that_does_not_fit_the_protocol_is_answered(self) -> None:
        self.start()
        message_id = self.panel()
        for data in ("a:x", "a:", "a:s:abc:def", "zz"):
            self.press(data, message_id)
        self.assertFalse([line for line in self.catcher.lines if "Traceback" in line or "TypeError" in line], self.catcher.lines[-3:])

    def test_a_chat_that_was_never_started_is_reported_once(self) -> None:
        self.fake.failures["sendMessage"] = [(403, {"ok": False, "error_code": 403, "description": "Forbidden: bot can't initiate conversation with a user"})] * 3
        self.start()
        self.bot._send(OWNER, "x")
        self.bot._send(OWNER, "x")
        warnings = [t for t, level in self.statuses if "/start" in t]
        self.assertEqual(len(warnings), 1)

    def test_message_not_modified_and_vanished_panels_are_tolerated(self) -> None:
        self.start()
        message_id = self.panel()
        self.fake.failures["editMessageText"] = [(400, {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"})]
        self.press("h", message_id)
        self.fake.failures["editMessageText"] = [(400, {"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"})]
        self.press("l:a:0", message_id)
        self.assertIsNone(self.bot.panel.current, "the vanished message is forgotten")
        self.assertEqual(self.bot.status[:7], "работае", "and the bot carries on")

    def test_add_takes_several_rooms_but_never_makes_a_room_of_a_name(self) -> None:
        self.start()

        def names() -> dict[str, str]:
            return {r.key: r.name for r in self.store.snapshot()}

        self.fake.push_message("/add 111 222")                                     # only IDs: two rooms
        self.assertTrue(wait_until(lambda: {"111", "222"} <= set(names())))
        self.assertEqual((names()["111"], names()["222"]), ("", ""))
        self.assertTrue(wait_until(lambda: "Добавлено комнат: 2" in self.fake.last_text()), self.fake.last_text())
        self.fake.push_message("/add https://www.bigo.tv/333 https://www.bigo.tv/444")     # and links
        self.assertTrue(wait_until(lambda: {"333", "444"} <= set(names())))
        self.fake.push_message("/add 555 Anna")                                    # "Anna" would be a valid ID: it is a name
        self.assertTrue(wait_until(lambda: "555" in names()))
        self.assertEqual(names()["555"], "Anna")
        self.fake.push_message("/add 666 Cele77")
        self.assertTrue(wait_until(lambda: "666" in names()))
        self.assertEqual(names()["666"], "Cele77")
        self.fake.push_message("/add 777 Nova Name")
        self.assertTrue(wait_until(lambda: "777" in names()))
        self.assertEqual(names()["777"], "Nova Name")
        time.sleep(0.3)
        self.assertFalse({"anna", "cele77", "nova", "name"} & set(names()))

    def test_an_add_that_fails_inside_is_answered_on_the_poll_thread_too(self) -> None:
        self.start()

        def broken(text, name, favorite=False):
            raise RuntimeError("the store broke")

        self.backend.add_room = broken  # type: ignore[method-assign]
        self.fake.push_message("/add 123456")
        self.assertTrue(wait_until(lambda: "Не удалось добавить комнату" in self.fake.last_text()), self.fake.last_text())
        self.assertTrue(self.fake.last_text().startswith("⚠️"))
        self.fake.push_message("/mute")  # and the bot goes on
        self.assertTrue(wait_until(lambda: not self.bot.notify))

    def test_a_tango_add_runs_on_its_own_thread_so_the_poll_loop_goes_on_and_the_result_is_told(self) -> None:
        site = StubSite({"stormtiger": streamer("V", "Storm Tiger", "stormtiger")})
        site.gate = threading.Event()
        self.backend.resolver = site.resolver()
        self.addCleanup(site.gate.set)
        self.start()
        self.fake.push_message("/add https://www.tango.me/stormtiger")
        self.assertTrue(wait_until(lambda: site.calls), "the site is being asked")
        self.assertTrue(wait_until(lambda: "Ищу стримера в Tango" in self.fake.last_text()), self.fake.last_text())
        self.fake.push_message("/mute")  # the poll loop is free while the site is slow
        self.assertTrue(wait_until(lambda: not self.bot.notify), "a command after /add is handled without waiting for the site")
        self.assertEqual(self.store.snapshot()[-1].room_id, "OFF999", "nothing is added before the site has answered")
        site.gate.set()
        self.assertTrue(wait_until(lambda: "Добавлено: Storm Tiger tango-" in self.fake.last_text()), self.fake.last_text())
        self.assertEqual(site.threads, ["bot-add"], "the lookup did not run on the poll thread")
        self.assertTrue(wait_until(lambda: site.released == ["bot-add"]), "the lookup thread released what the site kept for it")
        room = next(r for r in self.store.snapshot() if r.site == "tango")
        self.assertEqual((room.room_id, room.handle, room.name), ("tango-" + account("V"), "stormtiger", "Storm Tiger"))
        self.assertTrue(self.fake.last_text().startswith("✅"))

    def test_tango_adds_take_several_streamers_a_name_and_report_what_the_site_refused(self) -> None:
        site = StubSite({"aa": streamer("A", "Alice", "aa"), "bb": streamer("B", "Bob", "bb")})
        self.backend.resolver = site.resolver()
        self.start()

        def names() -> dict[str, str]:
            return {r.key: r.name for r in self.store.snapshot()}

        self.fake.push_message("/add tango:aa tango:bb https://www.tango.me/nobody")  # all of them are references: three lookups
        self.assertTrue(wait_until(lambda: "Добавлено комнат: 2" in self.fake.last_text()), self.fake.last_text())
        self.assertIn("Не добавлены", self.fake.last_text())
        self.assertIn("Такого имени в Tango нет", self.fake.last_text())
        self.assertEqual({names()["tango-" + account("a")], names()["tango-" + account("b")]}, {"Alice", "Bob"})
        self.fake.push_message("/add tango:zzz")
        self.assertTrue(wait_until(lambda: self.fake.last_text().startswith("⚠️") and "Такого имени в Tango нет" in self.fake.last_text()), self.fake.last_text())
        self.fake.push_message("/add tango:aa Anna")  # "Anna" is a name, not a room: and Alice is already there
        self.assertTrue(wait_until(lambda: "уже есть" in self.fake.last_text()), self.fake.last_text())
        self.assertEqual(len([r for r in self.store.snapshot() if r.site == "tango"]), 2)
        self.assertEqual(names()["tango-" + account("a")], "Alice", "the name typed for a room that exists does not rename it")

    def test_a_tango_add_names_the_room_as_typed_and_a_bigo_add_does_not_start_a_thread(self) -> None:
        site = StubSite({"cc": streamer("C", "Original", "cc")})
        self.backend.resolver = site.resolver()
        self.start()
        self.fake.push_message("/add tango:cc Nova Name")
        self.assertTrue(wait_until(lambda: "Добавлено: Nova Name tango-" in self.fake.last_text()), self.fake.last_text())
        self.fake.push_message("/add 999")
        self.assertTrue(wait_until(lambda: "999" in {r.key for r in self.store.snapshot()}))
        self.assertEqual(site.calls, [("handle", "cc")], "a Bigo input never reaches the site")
        self.assertTrue(wait_until(lambda: not [t for t in threading.enumerate() if t.name == "bot-add"]), "the threads of the finished adds end")
        self.assertEqual(site.released, ["bot-add"], "only the Tango add had a thread of its own, and it released it; the Bigo add did not")

    def test_the_usage_text_of_add_names_both_sites(self) -> None:
        self.start()
        self.fake.push_message("/add")
        self.assertTrue(wait_until(lambda: "Использование" in self.fake.last_text()))
        self.assertIn("tango.me", self.fake.last_text())

    def test_the_choice_about_notifications_is_written_whole_and_read_back_only_as_a_real_bool(self) -> None:
        bot = bot_module.TelegramBot(self.settings, self.backend, lambda t, l: None, self.state_file, TIMING)
        bot._set_notify(False)
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8")), {"notify": False})
        self.assertEqual(list(self.state_file.parent.glob("bot.json*")), [self.state_file], "no temporary file is left")
        # a write that cannot be finished leaves the old file as it was (it used to be truncated first)
        original = Path.replace
        Path.replace = lambda self, target: (_ for _ in ()).throw(OSError("disk detached"))  # type: ignore[method-assign]
        try:
            bot._set_notify(True)
        finally:
            Path.replace = original  # type: ignore[method-assign]
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8")), {"notify": False})

        loud = dataclasses.replace(self.settings, notify=True)
        quiet = dataclasses.replace(self.settings, notify=False)

        def loaded(content: str | None, settings: BotSettings) -> bool:
            if content is None:
                self.state_file.unlink(missing_ok=True)
            else:
                self.state_file.write_text(content, encoding="utf-8")
            return bot_module.TelegramBot(settings, self.backend, lambda t, l: None, self.state_file, TIMING).notify

        self.catcher.lines.clear()
        self.assertTrue(loaded(None, loud) and not loaded(None, quiet), "no file: the setting of config.json")
        self.assertEqual(self.catcher.lines, [], "and nothing to complain about")
        self.assertFalse(loaded('{"notify": false}', loud))
        self.assertTrue(loaded('{"notify": true}', quiet))
        self.assertEqual(self.catcher.lines, [])
        for broken in ("", "{", '{"notify": "false"}', '{"notify": 0}', '{"notify": null}', "[]"):
            self.catcher.lines.clear()
            self.assertTrue(loaded(broken, loud), broken)
            self.assertFalse(loaded(broken, quiet), broken)
            self.assertTrue(any("bot.json" in line for line in self.catcher.lines), f"{broken!r} is told in the log")
        self.assertTrue(loaded("{}", loud) and not loaded("{}", quiet), "a file without the key: the setting")

    def test_the_token_never_reaches_the_log_or_a_message(self) -> None:
        self.start()
        message_id = self.panel()
        self.fake.failures["editMessageText"] = [(500, {"ok": False, "error_code": 500, "description": "Internal"})]
        self.press("l:a:0", message_id)
        self.fake.push_callback("garbage", message_id)
        self.fake.push_message("/add !!")
        time.sleep(1.0)
        self.bot.stop()
        everything = "\n".join(self.catcher.lines)
        self.assertNotIn("AAFakeToken", everything)
        self.assertNotIn(TOKEN, everything)
        with self.fake.lock:
            for _, params, _ in self.fake.calls:
                self.assertNotIn("AAFakeToken", json.dumps(params, ensure_ascii=False))

    def test_stop_returns_quickly(self) -> None:
        self.start()
        started = time.monotonic()
        self.bot.stop()
        self.assertLess(time.monotonic() - started, 4.0)


class TuiIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_starts_and_stops_the_bot(self) -> None:
        import asyncio

        from live_recorder.tui.app import LiveRecorderApp

        fake = FakeTelegram()
        tmp = Path(tempfile.mkdtemp())
        paths = h.paths(tmp)
        store = RoomStore(tmp / "rooms.json")
        store.add(Room("demo03", "Bravo"))
        settings = BotSettings(enabled=True, token=TOKEN, owner_id=OWNER, notify=False, api_base=fake.base)
        app = LiveRecorderApp(h.application(store, paths, bot=settings))
        try:
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause()
                for _ in range(100):
                    await asyncio.sleep(0.1)
                    if app.application.bot is not None and app.application.bot.status.startswith("работает"):
                        break
                self.assertIsNotNone(app.application.bot)
                self.assertEqual(app.application.backend.bot_status, "@fake_bot")
                fake.push_message("/start")
                for _ in range(100):
                    await asyncio.sleep(0.1)
                    if any("Live Recorder" in p.get("text", "") for p in fake.of("sendMessage")):
                        break
                self.assertTrue(any("Live Recorder" in p.get("text", "") for p in fake.of("sendMessage")))
                # a restart asked from the phone walks the road of restart.bat
                app.application.backend._request_exit("stop")
                for _ in range(100):
                    await asyncio.sleep(0.1)
                    if app.shutting_down:
                        break
                for _ in range(200):
                    await asyncio.sleep(0.1)
                    if app._exit:
                        break
                self.assertTrue(app._exit)
            self.assertTrue(all(not t.is_alive() or t.daemon for t in app.application.bot._threads))
        finally:
            fake.stop()

    async def test_a_misconfigured_bot_is_reported_not_fatal(self) -> None:
        import asyncio

        from live_recorder.tui.app import LiveRecorderApp

        tmp = Path(tempfile.mkdtemp())
        paths = h.paths(tmp)
        store = RoomStore(tmp / "rooms.json")
        store.add(Room("demo03", "Bravo"))
        app = LiveRecorderApp(h.application(store, paths, bot=BotSettings(note="токен бота выглядит неправильно")))
        async with app.run_test(size=(130, 40)) as pilot:
            await pilot.pause()
            await asyncio.sleep(0.5)
            self.assertIsNone(app.application.bot)


if __name__ == "__main__":
    unittest.main(verbosity=2)
