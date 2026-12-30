"""The Telegram bot in two languages: what the owner reads (the panel, the list of rooms, a card, the questions, the answers to the
buttons, the greeting at the start, /help) is English by default and Russian when config.json says so, and the buttons mean the
same in both (callback_data never depends on the language).

The other suites (test_bot first of all) run the bot in Russian and compare its Russian words: that they pass unchanged is the proof
that the Russian output is what it was. This suite looks at English, and at the Russian of a few samples."""
from __future__ import annotations

import contextlib
import importlib
import re
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_bot as tb  # noqa: E402  (it builds the sandbox and imports the program from it)

h = tb.h
from harness import wait_until  # noqa: E402
from live_recorder import i18n  # noqa: E402
from live_recorder.bot import screens  # noqa: E402
from live_recorder.i18n import use_language  # noqa: E402

importlib.import_module("live_recorder.app")  # it binds `set_language` as it is when imported: after the pin, not inside a block
CYRILLIC = re.compile("[А-Яа-яЁё]")


@contextlib.contextmanager
def process_language(code: str):
    """The program's own language for a moment (the suites pin Russian: this is the unpinned switch). The bot runs on its own
    threads, which have no request: they speak the language of the program."""
    pinned = i18n.set_language
    i18n.set_language = i18n.set_language_for_real
    i18n.set_language(code)
    try:
        yield
    finally:
        i18n.set_language = pinned
        i18n.set_language_for_real(h.TEST_LANGUAGE)


def buttons(keyboard: list) -> list[dict]:
    return [button for row in keyboard for button in row]


def everything(text: str, keyboard: list) -> str:
    """All the words of a screen: its text and the labels of its buttons."""
    return text + "\n" + "\n".join(button["text"] for button in buttons(keyboard))


def callbacks(keyboard: list) -> list[str]:
    """What the buttons send; a "yes" carries the minute it was made in, which is not part of what it means."""
    return [data.rsplit(":", 1)[0] if data.startswith("y:") else data for data in (button.get("callback_data", "") for button in buttons(keyboard))]


class ScreenSamples:
    """States of the kinds that the bot shows (the words of the rows are English: they come from the program, not from the bot)."""

    def row(self, index: int, kind: str, **extra) -> dict:
        row = {
            "key": f"room{index}_" + "k" * 60, "id": f"id{index}", "name": f"Room <{index}> & co" if index == 0 else f"Room {index}",
            "folder": f"Room {index}", "url": f"https://www.bigo.tv/id{index}", "enabled": kind != "off", "kind": kind, "status": kind,
            "since": time.time() - 300, "cover": True, "topic": "Topic <i>x</i>", "nick": "",
            "recording": {"started": time.time() - 3700, "part_bytes": 250_000_000, "parts": 2} if kind == "recording" else None,
        }
        row.update(extra)
        return row

    def state(self, **extra) -> dict:
        kinds = ["recording", "closing", "nostream", "error", "checking", "finished", "offline", "stopped", "off", "held"] * 2
        rooms = [self.row(index, kind, status="error: <b>bad</b>" if kind == "error" else kind) for index, kind in enumerate(kinds)]
        state = {
            "summary": {"recording": 2, "online": 6, "total": len(rooms), "off": 2, "errors": 2}, "rooms": rooms,
            "uploads": {"state": "ready", "account": "Tim <b>", "group": "TS | Bigo", "pending": 3, "uploading": 1, "uploaded": 99,
                        "uncertain": 1, "failed": 2, "backlog": 7},
            "disk": {"free": 30e9, "total": 120e9}, "web": {"url": ""},
        }
        state.update(extra)
        return state


class EnglishScreenTests(unittest.TestCase, ScreenSamples):
    def setUp(self) -> None:
        self.language = use_language("en")
        self.language.__enter__()

    def tearDown(self) -> None:
        self.language.__exit__(None, None, None)

    def assertEnglish(self, text: str, keyboard: list | None = None) -> None:
        shown = everything(text, keyboard or [])
        self.assertIsNone(CYRILLIC.search(shown), shown)

    def test_the_home_screen(self) -> None:
        text, keyboard = screens.render_home(self.state(), True)
        self.assertEnglish(text, keyboard)
        self.assertIn("🔴 recording <b>2</b> · online <b>6</b> · rooms <b>20</b> · off <b>2</b>", text)
        self.assertIn("💾 30.0 GB free", text)
        self.assertIn("· part 250 MB", text)
        self.assertIn("· no stream available", text)
        self.assertIn("Room &lt;0&gt; &amp; co", text, "names are escaped")
        self.assertIn("<i>updated ", text)
        self.assertEqual(
            [button["text"] for button in buttons(keyboard)],
            ["Rooms", "Refresh", "📦 Backlog (9)", "🔔 Notifications: on", "▶ Start all", "⏹ Stop all", "⏸ Pause recording", "Restart",
             "Quit program"],
        )
        self.assertEqual(buttons(screens.render_home(self.state(), False)[1])[3]["text"], "🔔 Notifications: off")
        for button in buttons(keyboard):
            self.assertLessEqual(len(button["callback_data"].encode()), 64)

    def test_the_line_about_the_uploads(self) -> None:
        line = screens.telegram_line(self.state()["uploads"])
        self.assertEnglish(line)
        self.assertIn("→ “TS | Bigo”", line)
        self.assertIn("to upload 4 · uploaded 99 · unconfirmed 1 · errors 2", line)
        words = {"disabled": "upload off", "not_configured": "not configured", "starting": "connecting…", "offline": "no connection",
                 "unauthorized": "not signed in", "error": "error", "stopped": "stopped", "something new": "something new"}
        for state, expected in words.items():
            with self.subTest(state):
                self.assertEqual(screens.telegram_line({"state": state}), f"📤 Telegram: {expected}")

    def test_the_disk_and_the_pause_on_the_home_screen(self) -> None:
        state = self.state(hold={"paused": True, "disk_low": True, "reasons": []}, disk={"free": 12e9, "resume": 30e9})
        state["rooms"][0]["kind"] = "held"
        state["rooms"][1]["kind"] = "held"
        text, keyboard = screens.render_home(state, True)
        self.assertEnglish(text, keyboard)
        self.assertIn("⏸ Recording is paused manually (uploading to Telegram continues)", text)
        self.assertIn("⚠️ Low disk space: recording is paused, it will continue when 30.0 GB is free", text)
        self.assertIn("⏸ on air but not recorded: <b>", text)
        self.assertEqual([b["text"] for b in buttons(keyboard) if b["callback_data"] == "m:ps"], ["▶ Resume recording"])

    def test_the_early_stage_of_the_disk_guard_says_that_the_favorites_go_on(self) -> None:
        state = self.state(hold={"paused": False, "disk_low": False, "reasons": []},
                           disk={"free": 40e9, "favorites_only": True, "favorites_only_resume": 60e9})
        text, keyboard = screens.render_home(state, True)
        self.assertEnglish(text, keyboard)
        self.assertIn("⚠️ Low disk space: only favorite rooms are recorded, the others will continue when 60.0 GB is free", text)
        self.assertNotIn("recording is paused", text)
        state["disk"] = {"free": 40e9, "favorites_only": True}
        self.assertIn("only favorite rooms are recorded\n", screens.render_home(state, True)[0] + "\n")

    def test_the_shutdown_note(self) -> None:
        text, _ = screens.render_home({**self.state(), "shutting_down": True}, True)
        self.assertIn("<b>Live Recorder</b> · ⏹ shutting down", text)

    def test_the_list_of_rooms_and_its_filters(self) -> None:
        state = self.state()
        text, keyboard = screens.render_rooms(state, "a", 0)
        self.assertEnglish(text, keyboard)
        self.assertEqual(text, "<b>Rooms</b> · All: 20 · page 1/3")
        self.assertEqual(buttons(keyboard)[-2]["text"], "Filter: All → Recording")
        self.assertEqual(buttons(keyboard)[-1]["text"], "← Home")
        labels = []
        for code in ("a", "r", "o", "f", "e"):
            labels.append(re.match(r"<b>Rooms</b> · (.*?): ", screens.render_rooms(state, code, 0)[0]).group(1))
        self.assertEqual(labels, ["All", "Recording", "Online", "Off", "Errors"])
        self.assertEqual(buttons(screens.render_rooms(state, "e", 0)[1])[-2]["text"], "Filter: Errors → All", "the last goes round to the first")
        empty, keyboard = screens.render_rooms({**state, "rooms": []}, "r", 0)
        self.assertEnglish(empty, keyboard)
        self.assertEqual(empty, "<b>Rooms</b> · Recording: 0\n\nNothing matches this filter.")
        for button in buttons(keyboard):
            self.assertLessEqual(len(button["callback_data"].encode()), 64)

    def test_the_card_of_a_room_in_every_kind(self) -> None:
        words = {"recording": "recording in progress", "closing": "closing recording", "nostream": "online, no stream available",
                 "checking": "checking", "offline": "offline", "finished": "broadcast ended", "stopped": "stopped",
                 "off": "monitoring off", "held": "on air, recording paused"}
        for index, (kind, expected) in enumerate(words.items()):
            with self.subTest(kind):
                text, keyboard = screens.render_room(self.row(index, kind))
                self.assertEnglish(text, keyboard)
                self.assertIn(f"Status: {expected}\n", text + "\n")
                self.assertIn("Broadcast: Topic <i>x</i>", text.replace("&lt;", "<").replace("&gt;", ">"))
                self.assertIn("Monitoring: " + ("off" if kind == "off" else "on"), text)
        text, keyboard = screens.render_room(self.row(0, "recording"))
        self.assertIn("Recording in progress: 1:01:", text)
        self.assertIn("Current part: 250 MB (parts: 2)", text)
        self.assertEqual(
            [button["text"] for button in buttons(keyboard)],
            ["⏹ Stop", "Check", "📷 Thumbnail", "Broadcast ↗", "🗑 Remove", "← Rooms"],
        )
        off, keyboard = screens.render_room(self.row(1, "off"))
        self.assertEqual(buttons(keyboard)[0]["text"], "▶ Start")
        self.assertIn("Since ", off)
        error, _ = screens.render_room(self.row(2, "error", status="error: <b>bad</b>"))
        self.assertIn("Status: error\n", error)
        self.assertIn("Reason: error: &lt;b&gt;bad&lt;/b&gt;", error)
        paid, _ = screens.render_room(self.row(3, "nostream", private=True, status="PRIVATE"))
        self.assertIn("Status: PRIVATE\n", paid)

    def test_the_questions_before_an_action(self) -> None:
        digest = "abcdef1234"
        cases = {
            "stop": (screens.stop_recording_screen("Bravo", digest, "r:" + digest),
                     ["Stop recording?", "Recording is in progress.", "until you press “Start”", "Cancel", "Stop recording"]),
            "remove": (screens.remove_room_screen("Bravo", digest, "r:" + digest),
                       ["Remove the room?", "the recordings on disk will stay", "Remove"]),
            "backlog": (screens.backlog_screen({"backlog_files": 4, "backlog_bytes": 4_000_000_000, "failed_files": 1,
                                                "failed_bytes": 10_000_000, "delete_after_upload": 1}),
                        ["Upload the backlog?", "Recordings closed earlier: 4, 4.0 GB in total.",
                         "Upload failed after all attempts: 1, 10 MB in total.", "permanently deleted from disk", "Upload"]),
            "backlog kept": (screens.backlog_screen({"backlog_files": 0, "backlog_bytes": 0, "failed_files": 2, "failed_bytes": 5_000_000,
                                                     "delete_after_upload": 0}),
                             ["The files stay on disk."]),
            "start all": (screens.start_all_screen(), ["Turn on monitoring for all rooms?", "will start being checked", "Turn on"]),
            "stop all": (screens.stop_all_screen(3), ["Turn off monitoring for all rooms?", "Recording now: 3.", "Turn off"]),
            "pause": (screens.pause_screen(2), ["Pause recording?", "Recording now: 2.", "uploading to Telegram continues", "Pause"]),
            "pause quiet": (screens.pause_screen(0), ["Pause recording?", "No new recordings will start"]),
            "restart": (screens.restart_screen(), ["Restart the program?", "start again in the same window", "Restart now"]),
            "quit": (screens.quit_screen(), ["Quit the program?", "(start.bat)", "Quit now"]),
        }
        for name, ((text, keyboard), expected) in cases.items():
            with self.subTest(name):
                shown = everything(text, keyboard)
                self.assertEnglish(text, keyboard)
                for word in expected:
                    self.assertIn(word, shown)
        self.assertNotIn("Recording now", screens.pause_screen(0)[0])
        self.assertIn("Bravo", screens.stop_recording_screen("Bravo", digest, "r:" + digest)[0])

    def test_help_and_sizes(self) -> None:
        text = screens.help_text()
        self.assertIsNone(CYRILLIC.search(text), text)
        for word in ("/panel", "/rooms", "/add", "/mute", "/unmute", "tango.me", "tango:name", "bigo.tv", "The bot replies to the owner only."):
            self.assertIn(word, text)
        self.assertEqual((screens.fmt_size(2.5e9), screens.fmt_size(250e6)), ("2.5 GB", "250 MB"))

    def test_a_long_list_still_fits_the_limits_of_telegram(self) -> None:
        state = self.state()
        state["rooms"] = [self.row(index, "recording" if index % 2 else "nostream", name="N" * 60) for index in range(60)]
        text, keyboard = screens.render_home(state, True)
        self.assertIn("… and 48 more", text)
        self.assertLessEqual(len(screens.fit(text)), screens.MESSAGE_LIMIT)
        listed, keyboard = screens.render_rooms(state, "a", 7)
        self.assertEqual(len(keyboard[0]), 1)
        for button in buttons(keyboard):
            self.assertLessEqual(len(button["callback_data"].encode()), 64)


class RussianSampleTests(unittest.TestCase, ScreenSamples):
    """The Russian of the same screens: what the owner read before the program was translated."""

    def test_the_screens_in_russian(self) -> None:
        with use_language("ru"):
            text, keyboard = screens.render_home(self.state(hold={"paused": True, "disk_low": True, "reasons": []},
                                                            disk={"free": 12e9, "resume": 30e9}), True)
            self.assertIn("🔴 запись <b>2</b> · онлайн <b>6</b> · комнат <b>20</b> · выкл <b>2</b>", text)
            self.assertIn("💾 свободно 12.0 ГБ", text)
            self.assertIn("⚠️ Мало места на диске: запись приостановлена, продолжится, когда свободно будет 30.0 ГБ", text)
            self.assertIn("отправлено 99", text)
            self.assertIn("· часть 250 МБ", text)
            self.assertEqual(
                [button["text"] for button in buttons(keyboard)],
                ["Комнаты", "Обновить", "📦 Накопленное (9)", "🔔 Уведомления: вкл", "▶ Старт всех", "⏹ Стоп всех", "▶ Возобновить запись",
                 "Перезапуск", "Остановить программу"],
            )
            self.assertEqual(screens.render_rooms(self.state(), "a", 0)[0], "<b>Комнаты</b> · Все: 20 · стр. 1/3")
            card, keyboard = screens.render_room(self.row(0, "recording"))
            self.assertIn("Статус: идёт запись", card)
            self.assertIn("Текущая часть: 250 МБ (частей: 2)", card)
            self.assertEqual(buttons(keyboard)[0]["text"], "⏹ Стоп")
            text, keyboard = screens.quit_screen()
            self.assertIn("<b>Остановить программу?</b>", text)
            self.assertEqual([b["text"] for b in buttons(keyboard)], ["Отмена", "Остановить"])
            self.assertIn("ссылка bigo.tv / tango.me или ID", screens.help_text())
            self.assertEqual(screens.telegram_line({"state": "unauthorized"}), "📤 Telegram: нет входа в аккаунт")

    def test_the_buttons_do_not_depend_on_the_language(self) -> None:
        digest = "abcdef1234"
        state = self.state(hold={"paused": True, "disk_low": True, "reasons": []}, disk={"free": 12e9, "resume": 30e9})
        built = {
            "home": lambda: screens.render_home(state, True)[1],
            "home quiet": lambda: screens.render_home(self.state(), False)[1],
            "rooms": lambda: screens.render_rooms(self.state(), "r", 1)[1],
            "empty": lambda: screens.render_rooms({**self.state(), "rooms": []}, "e", 0)[1],
            "room": lambda: screens.render_room(self.row(0, "recording"))[1],
            "parked": lambda: screens.render_room(self.row(1, "off"))[1],
            "stop": lambda: screens.stop_recording_screen("B", digest, "r:" + digest)[1],
            "remove": lambda: screens.remove_room_screen("B", digest, "r:" + digest)[1],
            "backlog": lambda: screens.backlog_screen({"backlog_files": 1, "backlog_bytes": 1, "failed_files": 0, "failed_bytes": 0,
                                                       "delete_after_upload": 0})[1],
            "start all": lambda: screens.start_all_screen()[1],
            "stop all": lambda: screens.stop_all_screen(1)[1],
            "pause": lambda: screens.pause_screen(1)[1],
            "restart": lambda: screens.restart_screen()[1],
            "quit": lambda: screens.quit_screen()[1],
        }
        for name, build in built.items():
            with self.subTest(name):
                with use_language("en"):
                    english = build()
                with use_language("ru"):
                    russian = build()
                self.assertEqual(callbacks(english), callbacks(russian))
                self.assertEqual([b.get("url") for b in buttons(english)], [b.get("url") for b in buttons(russian)])
                self.assertEqual(len(buttons(english)), len(buttons(russian)))
                self.assertNotEqual([b["text"] for b in buttons(english)], [b["text"] for b in buttons(russian)])

    def test_the_names_of_the_commands_are_not_translated(self) -> None:
        with use_language("en"):
            english = screens.help_text()
        with use_language("ru"):
            russian = screens.help_text()
        for command in ("/panel", "/rooms", "/add", "/mute", "/unmute"):
            self.assertIn(command, english)
            self.assertIn(command, russian)


class EnglishFlowTests(unittest.TestCase):
    """The bot against the fake Telegram, the program speaking English: the bot runs on its own threads, which speak the language of
    the program. (What the program's backend answers to an action is not looked at here: it is the language of the core.)"""

    def setUp(self) -> None:
        tb.BotFlowTests.setUp(self)  # type: ignore[arg-type]  (the application pins the language of the suites while it is built)
        self.language = process_language("en")
        self.language.__enter__()

    def tearDown(self) -> None:
        try:
            tb.BotFlowTests.tearDown(self)  # type: ignore[arg-type]
        finally:
            self.language.__exit__(None, None, None)

    panel = tb.BotFlowTests.panel
    press = tb.BotFlowTests.press
    digest = tb.BotFlowTests.digest

    def start(self):
        self.bot = tb.bot_module.TelegramBot(self.settings, self.backend, lambda t, l: self.statuses.append((t, l)), self.state_file, tb.TIMING)
        self.bot.start()
        self.assertTrue(wait_until(lambda: self.bot.status.startswith("running")), self.bot.status)
        return self.bot

    def announcement(self) -> str:
        self.assertTrue(wait_until(lambda: any("started" in p.get("text", "") for p in self.fake.of("sendMessage"))))
        return next(p["text"] for p in self.fake.of("sendMessage") if "started" in p.get("text", ""))

    def last_answer(self) -> str:
        return self.fake.of("answerCallbackQuery")[-1]["text"]

    def test_the_commands_the_status_and_the_greeting(self) -> None:
        self.start()
        commands = next(params for name, params, _ in self.fake.calls if name == "setMyCommands")["commands"]
        self.assertEqual(
            [(item["command"], item["description"]) for item in commands],
            [("panel", "Control panel"), ("rooms", "List of rooms"), ("add", "Add a room"), ("mute", "Turn notifications off"),
             ("unmute", "Turn notifications on"), ("help", "Help")],
        )
        self.assertEqual(self.bot.status, "running: @fake_bot")
        self.assertEqual(self.backend.bot_status, "@fake_bot")
        self.assertEqual(self.statuses[0], ("running: @fake_bot", "info"))
        text = self.announcement()
        self.assertEqual(text, "▶️ <b>Live Recorder started</b> · rooms 3\nOpen the panel: /panel")

    def test_the_greeting_tells_about_a_pause_left_on_and_a_low_disk(self) -> None:
        self.app.pause.set(True)
        state = dict(self.backend.state())
        state["hold"] = {"paused": True, "disk_low": True, "reasons": []}
        state["disk"] = {"free": 12 * 10**9, "resume": 30 * 10**9}
        self.backend.state = lambda: state  # type: ignore[method-assign]
        self.start()
        text = self.announcement()
        self.assertIsNone(CYRILLIC.search(text), text)
        self.assertIn("⏸ Recording is paused manually (it was left that way): resume it in /panel", text)
        self.assertIn("⚠️ Low disk space: 12.0 GB free, recording is paused until 30.0 GB", text)
        self.assertIn("Open the panel", text.splitlines()[-1])

    def test_the_greeting_tells_that_only_the_favorites_are_recorded(self) -> None:
        state = dict(self.backend.state())
        state["hold"] = {"paused": False, "disk_low": False, "reasons": []}
        state["disk"] = {"free": 40 * 10**9, "favorites_only": True, "favorites_only_resume": 60 * 10**9}
        self.backend.state = lambda: state  # type: ignore[method-assign]
        self.start()
        text = self.announcement()
        self.assertIn("⚠️ Low disk space: 40.0 GB free, only favorite rooms are recorded", text)
        self.assertIsNone(CYRILLIC.search(text), text)

    def test_the_commands_of_the_owner(self) -> None:
        self.start()
        self.fake.push_message("/add")
        self.assertTrue(wait_until(lambda: self.fake.last_text().startswith("Usage: /add")))
        self.assertEqual(self.fake.last_text(), "Usage: /add <i>bigo.tv / tango.me link or ID</i> [name]\nTango: a profile link (tango.me/name) or tango:name")
        self.fake.push_message("/mute")
        self.assertTrue(wait_until(lambda: not self.bot.notify))
        self.assertTrue(wait_until(lambda: self.fake.last_text() == "🔕 Notifications are off. Turn them on: /unmute"))
        self.fake.push_message("/unmute")
        self.assertTrue(wait_until(lambda: self.bot.notify))
        self.assertTrue(wait_until(lambda: self.fake.last_text() == "🔔 Notifications are on."))
        self.fake.push_message("hello?")
        self.assertTrue(wait_until(lambda: self.fake.last_text() == screens.help_text()))
        self.fake.push_message("/help")
        self.assertTrue(wait_until(lambda: self.fake.last_text().startswith("<b>Live Recorder — bot</b>")))
        self.assertIsNone(CYRILLIC.search(self.fake.last_text()))
        self.fake.push_message("/rooms")
        self.assertTrue(wait_until(lambda: self.fake.last_text().startswith("<b>Rooms</b> · All: 3")))
        self.fake.push_message("/panel")
        self.assertTrue(wait_until(lambda: self.fake.last_text().startswith("<b>Live Recorder</b>")))

    def test_the_panel_the_list_and_the_card(self) -> None:
        self.start()
        message_id = self.panel()
        home = self.fake.of("sendMessage")[-1]
        self.assertIsNone(CYRILLIC.search(everything(home["text"], home["reply_markup"]["inline_keyboard"])), home["text"])
        self.assertIn("Refresh", [b["text"] for b in self.fake.buttons(home)])
        self.press("l:a:0", message_id)
        edit = self.fake.of("editMessageText")[-1]
        self.assertTrue(edit["text"].startswith("<b>Rooms</b> · All: 3"), edit["text"])
        self.assertIsNone(CYRILLIC.search(everything(edit["text"], edit["reply_markup"]["inline_keyboard"])))
        self.press(f"r:{self.digest('demo03')}", message_id)
        card = self.fake.of("editMessageText")[-1]
        self.assertIn("Monitoring: on", card["text"])
        self.assertIn("📷 Thumbnail", [b["text"] for b in self.fake.buttons(card)])

    def test_the_questions_and_the_answers_to_the_buttons(self) -> None:
        self.start()
        message_id = self.panel()
        for code, title in (("bx", "Turn off monitoring for all rooms?"), ("bs", "Turn on monitoring for all rooms?"),
                            ("rs", "Restart the program?"), ("qt", "Quit the program?"), ("ps", "Pause recording?")):
            self.press(f"m:{code}", message_id)
            edit = self.fake.of("editMessageText")[-1]
            self.assertIn(title, edit["text"])
            self.assertIsNone(CYRILLIC.search(everything(edit["text"], edit["reply_markup"]["inline_keyboard"])), edit["text"])
        self.press("m:bk", message_id)
        self.assertEqual(self.last_answer(), "No backlogged or failed recordings")
        self.press("y:ps:0", message_id)
        self.assertEqual(self.last_answer(), "The confirmation has expired, press the button again")
        self.press(f"a:s:{'0' * 10}", message_id)
        self.assertEqual(self.last_answer(), "That room no longer exists")
        self.press("m:nt", message_id)
        self.assertEqual(self.last_answer(), "Notifications are off")
        self.press("m:nt", message_id)
        self.assertEqual(self.last_answer(), "Notifications are on")
        self.press(f"a:p:{self.digest('demo03')}", message_id)
        self.assertEqual(self.last_answer(), "There is no thumbnail yet")

    def test_the_pause_screen_and_the_last_word_of_the_panel(self) -> None:
        self.start()
        message_id = self.panel()
        self.press("m:ps", message_id)
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:ps:"))
        self.press(yes, message_id)
        self.assertTrue(self.app.pause.paused)
        self.assertTrue(wait_until(lambda: "Recording is paused manually" in self.fake.of("editMessageText")[-1]["text"]))
        self.assertIn("▶ Resume recording", [b["text"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1])])
        self.press("m:qt", message_id)
        yes = next(b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1]) if b["callback_data"].startswith("y:qt:"))
        self.press(yes, message_id)
        self.assertEqual(self.exits, ["stop"])
        self.assertEqual(self.fake.of("editMessageText")[-1]["text"], "The program is stopping…")

    def test_the_farewell_is_in_the_language_of_the_program_whatever_the_thread(self) -> None:
        self.start()
        with use_language("ru"):  # (a web request that ends the program has its own language: the owner's is the program's)
            self.bot.announce_stopping(False)
            self.assertTrue(wait_until(lambda: "⏹ Live Recorder is stopping…" in self.fake.last_text()))
            self.bot.announce_stopping(True)
            self.assertTrue(wait_until(lambda: "🔄 Live Recorder is restarting…" in self.fake.last_text()))

    def test_the_token_refused(self) -> None:
        self.fake.failures["getMe"] = [(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})]
        self.bot = tb.bot_module.TelegramBot(self.settings, self.backend, lambda t, l: self.statuses.append((t, l)), self.state_file, tb.TIMING)
        self.bot.start()
        self.assertTrue(wait_until(lambda: ("the token is invalid: the bot is off", "error") in self.statuses))

    def test_the_log_of_the_bot_is_english_whatever_the_language(self) -> None:
        self.fake.failures["sendMessage"] = [(403, {"ok": False, "error_code": 403, "description": "Forbidden"})]
        self.start()
        self.assertTrue(wait_until(lambda: any(line.startswith("Telegram bot: ") for line in self.catcher.lines)))
        self.assertFalse([line for line in self.catcher.lines if CYRILLIC.search(line)], self.catcher.lines)
        self.assertTrue(any("Telegram does not allow the bot to message the owner" in line for line in self.catcher.lines), self.catcher.lines)


class RussianFlowTests(unittest.TestCase):
    """The same bot, the program speaking Russian (the pinned language of the suites): the greeting and the commands of the menu."""

    def setUp(self) -> None:
        tb.BotFlowTests.setUp(self)  # type: ignore[arg-type]

    tearDown = tb.BotFlowTests.tearDown
    start = tb.BotFlowTests.start
    panel = tb.BotFlowTests.panel
    press = tb.BotFlowTests.press

    def test_the_menu_the_status_and_the_greeting_in_russian(self) -> None:
        self.start()
        commands = next(params for name, params, _ in self.fake.calls if name == "setMyCommands")["commands"]
        self.assertEqual(
            [item["description"] for item in commands],
            ["Панель управления", "Список комнат", "Добавить комнату", "Выключить уведомления", "Включить уведомления", "Справка"],
        )
        self.assertEqual(self.bot.status, "работает: @fake_bot")
        self.assertTrue(wait_until(lambda: any("Live Recorder запущен" in p.get("text", "") for p in self.fake.of("sendMessage"))))
        self.assertEqual(self.fake.of("sendMessage")[0]["text"], "▶️ <b>Live Recorder запущен</b> · комнат 3\nОткройте панель: /panel")
        message_id = self.panel()
        self.press("l:a:0", message_id)
        self.assertEqual([b["callback_data"] for b in self.fake.buttons(self.fake.of("editMessageText")[-1])][-3:], ["l:a:0", "l:r:0", "h"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
