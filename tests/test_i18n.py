"""The language of the program: the i18n package, the statuses and events in two languages, the language of a web request, the
setting in config.json, the page's side of it, and the check of the coverage (`python -m live_recorder.i18n`).

The other suites run the program in Russian (harness.TEST_LANGUAGE) and compare its Russian words: that they pass unchanged is the
proof that the Russian output is what it was. This suite is the one that looks at English, and says so (`use_language("en")`)."""
from __future__ import annotations

import ast
import contextlib
import http.client
import io
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as h

SANDBOX = h.build_sandbox()
shutil.copy2(h.PROJECT / "main.py", SANDBOX / "main.py")  # (the check reads it too; the sandbox has the package only)
from live_recorder import i18n  # noqa: E402
from live_recorder.backend import ActionError  # noqa: E402
from live_recorder.bot.notifications import NotificationFeed  # noqa: E402
from live_recorder.bot.timing import BotTiming  # noqa: E402
from live_recorder.core.settings import AppSettings, WebSettings  # noqa: E402
from live_recorder.core.settings_editor import SettingsEditor  # noqa: E402
from live_recorder.i18n import (  # noqa: E402
    Msg, catalog, default_language, joined, language, localize, normalize_language, plural, process_text, same_text,
    set_request_language, status_key, tr, use_language,
)
from live_recorder.i18n import __main__ as checker  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.state import classify, event_kind  # noqa: E402
from live_recorder.streaming.monitor import (  # noqa: E402
    HOLD_DISK, HOLD_FAVORITES, HOLD_PAUSE, HOLD_TEXTS, STATUS_CHECKING, STATUS_CLOSING, STATUS_ERROR, STATUS_FINISHED, STATUS_HELD,
    STATUS_NO_STREAM, STATUS_NOT_STARTED, STATUS_OFFLINE, STATUS_PRIVATE, STATUS_RECORDING, STATUS_STARTING, STATUS_STOPPED, RoomRuntime,
    status_msg,
)
from live_recorder.streaming.probe import TANGO_DISABLED_TEXT  # noqa: E402
from live_recorder.web.console import WebConsole, WebTiming  # noqa: E402

CYRILLIC = re.compile("[А-Яа-яЁё]")
# a page's localStorage for node (a newer node has a global of its own that cannot just be assigned)
LOCAL_STORAGE = (
    "Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: (k) => (k in store ? store[k] : null),"
    " setItem: (k, v) => { store[k] = v; } } });"
)
STATIC = SANDBOX / "live_recorder" / "web" / "static"

# What the program said before it was translated, word for word (the statuses of streaming/monitor.py of the untranslated program).
RUSSIAN_STATUSES = {
    STATUS_STARTING: "запуск",
    STATUS_CHECKING: "проверка",
    STATUS_OFFLINE: "оффлайн",
    STATUS_NO_STREAM: "ОНЛАЙН — поток недоступен",
    STATUS_PRIVATE: "PRIVATE",
    STATUS_RECORDING: "ЗАПИСЬ",
    STATUS_FINISHED: "эфир завершён",
    STATUS_CLOSING: "закрываю запись…",
    STATUS_STOPPED: "остановлена",
    STATUS_NOT_STARTED: "не запущена",
    TANGO_DISABLED_TEXT: "Tango выключен в config.json (tango.enabled)",
}
RUSSIAN_HOLDS = {HOLD_DISK: "мало места", HOLD_PAUSE: "вручную", HOLD_FAVORITES: "только избранные"}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def process_language(code: str):
    """The program's own language for a moment (the suites pin Russian: this is the unpinned switch)."""
    pinned = i18n.set_language
    i18n.set_language = i18n.set_language_for_real
    i18n.set_language(code)
    try:
        yield
    finally:
        i18n.set_language = pinned
        i18n.set_language_for_real(h.TEST_LANGUAGE)


@contextlib.contextmanager
def temporary_texts(**texts: str):
    """Entries in the Russian catalog for the length of the block."""
    russian = catalog("ru")
    russian.update(texts)  # type: ignore[attr-defined]
    try:
        yield
    finally:
        for key in texts:
            russian.pop(key, None)  # type: ignore[attr-defined]


class MechanismTests(unittest.TestCase):
    """tr / Msg / localize / plural / joined / status_key / catalog."""

    def test_the_suites_run_in_russian_and_a_test_asks_for_english_itself(self) -> None:
        self.assertEqual(default_language(), "ru")
        self.assertEqual(language(), "ru")
        with use_language("en"):
            self.assertEqual(language(), "en")
            self.assertEqual(default_language(), "ru", "the program's language is not the request's")
            with use_language("ru"):
                self.assertEqual(language(), "ru")
            self.assertEqual(language(), "en")
        self.assertEqual(language(), "ru")
        with use_language("klingon"), use_language(None):
            self.assertEqual(language(), "ru", "an unknown language changes nothing")

    def test_tr_is_the_text_in_the_current_language_and_remembers_how_to_say_it_in_another(self) -> None:
        with use_language("en"):
            message = tr("Added: {name}", name="Bravo")
        self.assertIsInstance(message, Msg)
        self.assertEqual(message, "Added: Bravo")
        self.assertEqual(message.template, "Added: {name}")
        self.assertEqual(message.params, {"name": "Bravo"})
        self.assertEqual(message.render("ru"), "Добавлено: Bravo")
        self.assertEqual(localize(message, "ru"), "Добавлено: Bravo")
        self.assertEqual(localize(message), "Добавлено: Bravo", "localize(..) without a language is the CURRENT one: outside a request, the program's")
        with use_language("en"):
            self.assertEqual(localize(message), "Added: Bravo")
        self.assertEqual(tr("Added: {name}", name="X"), "Добавлено: X", "the program's language outside a request")
        self.assertEqual(process_text(message), "Добавлено: Bravo")
        self.assertEqual(localize(12), "12")
        self.assertEqual(localize("plain"), "plain")

    def test_a_text_without_a_translation_or_parameters_is_itself(self) -> None:
        self.assertEqual(tr("A text nobody has translated"), "A text nobody has translated")
        self.assertEqual(tr("Braces {stay} when nothing is passed"), "Braces {stay} when nothing is passed")
        self.assertEqual(tr("Value {x} here", x=5), "Value 5 here")
        self.assertEqual(tr("Needs {a} and {b}", a=1), "Needs {a} and {b}", "a missing parameter does not take the screen down")

    def test_a_message_inside_a_message_is_shown_in_the_language_of_the_whole(self) -> None:
        with use_language("en"):
            inner = tr("Unknown action")
            outer = tr("error: {reason}", reason=inner)
        self.assertEqual(outer, "error: Unknown action")
        self.assertEqual(outer.render("ru"), "ошибка: Неизвестное действие")
        self.assertEqual(outer.render("en"), "error: Unknown action")
        self.assertEqual(tr("error: {reason}", reason=ValueError("boom")).render("ru"), "ошибка: boom", "an exception is its text")

    def test_a_wrong_translation_never_breaks_the_output(self) -> None:
        with temporary_texts(**{"Hello {name}": "Привет {name} {extra}", "Plain {a}": "{0} {a"}):
            self.assertEqual(tr("Hello {name}", name="Bob"), "Hello Bob", "an extra {name} in the translation: the English text is used")
            self.assertEqual(tr("Plain {a}", a=1), "Plain 1", "a broken template too")

    def test_plural_for_english_and_the_three_russian_forms(self) -> None:
        forms = "file|files"
        with temporary_texts(**{forms: "файл|файла|файлов"}):
            russian = {n: plural(n, forms) for n in (0, 1, 2, 4, 5, 11, 12, 14, 21, 22, 25, 100, 101, 111)}
            self.assertEqual(russian, {0: "файлов", 1: "файл", 2: "файла", 4: "файла", 5: "файлов", 11: "файлов", 12: "файлов", 14: "файлов",
                                       21: "файл", 22: "файла", 25: "файлов", 100: "файлов", 101: "файл", 111: "файлов"})
            with use_language("en"):
                self.assertEqual([plural(n, forms) for n in (0, 1, 2, 21)], ["files", "file", "files", "files"])
        self.assertEqual(plural(5, "thing|things"), "things", "no translation: English forms")

    def test_joined_makes_one_message_of_several(self) -> None:
        with use_language("en"):
            joint = joined(tr(HOLD_TEXTS[HOLD_DISK]), tr(HOLD_TEXTS[HOLD_PAUSE]))
            plain = joined("a {braces}", tr("manually"), sep=" / ")
            single = joined(tr("manually"))
        self.assertEqual(joint, "low disk space, manually")
        self.assertEqual(joint.render("ru"), "мало места, вручную")
        self.assertEqual(plain, "a {braces} / manually")
        self.assertEqual(plain.render("ru"), "a {braces} / вручную")
        self.assertEqual(single.render("ru"), "вручную")
        self.assertEqual(joined().render("ru"), "")

    def test_status_key_and_same_text_look_at_the_template_not_the_words(self) -> None:
        recording = Msg(STATUS_RECORDING, {}, "en")
        self.assertEqual(recording, "RECORDING")
        self.assertEqual(status_key(recording), STATUS_RECORDING)
        self.assertEqual(status_key(Msg(STATUS_RECORDING, {}, "ru")), STATUS_RECORDING, "the same in the other language")
        self.assertEqual(status_key("RECORDING"), "RECORDING", "a plain string is its own key")
        self.assertTrue(same_text(Msg(STATUS_RECORDING, {}, "en"), Msg(STATUS_RECORDING, {}, "ru")))
        first, other = Msg(STATUS_ERROR, {"reason": "a"}, "en"), Msg(STATUS_ERROR, {"reason": "b"}, "ru")
        self.assertEqual(status_key(first), status_key(other))
        self.assertFalse(same_text(first, other), "two errors with different reasons are two statuses")
        self.assertTrue(same_text(first, Msg(STATUS_ERROR, {"reason": "a"}, "ru")))
        self.assertFalse(same_text(first, ""))

    def test_the_catalog_is_the_merge_of_the_ru_modules_and_english_has_none(self) -> None:
        self.assertEqual(dict(catalog("en")), {})
        russian = catalog("ru")
        self.assertEqual(russian["RECORDING"], "ЗАПИСЬ")
        import importlib
        import pkgutil

        modules = [m.name for m in pkgutil.iter_modules(i18n.__path__) if m.name.startswith("ru_")]
        self.assertTrue({"ru_status", "ru_core", "ru_tui", "ru_bot", "ru_web"} <= set(modules), modules)
        merged: dict[str, str] = {}
        for name in modules:
            merged.update(importlib.import_module(f"live_recorder.i18n.{name}").TEXTS)
        self.assertEqual(merged, dict(russian))

    def test_the_language_of_one_thread_is_not_the_language_of_another(self) -> None:
        seen: dict[str, str] = {}
        ready, go = threading.Event(), threading.Event()

        def serve() -> None:
            set_request_language("en")
            seen["inside"] = language()
            ready.set()
            go.wait(5)
            seen["after"] = language()
            set_request_language(None)
            seen["cleared"] = language()

        thread = threading.Thread(target=serve)
        thread.start()
        self.assertTrue(ready.wait(5))
        self.assertEqual(language(), "ru", "the request of another thread does not leak here")
        with use_language("en"):
            go.set()
            thread.join(5)
        self.assertEqual(seen, {"inside": "en", "after": "en", "cleared": "ru"})

    def test_normalize_and_the_language_of_the_config_file(self) -> None:
        self.assertEqual([normalize_language(v) for v in ("ru", " RU ", "ru-RU", "en_US", "de", "", None, 5)], ["ru", "ru", "ru", "en", None, None, None, None])
        with tempfile.TemporaryDirectory() as tmp, process_language("en"):
            path = Path(tmp) / "config.json"

            def read(content: bytes | None) -> str:
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(content)
                return i18n.language_from_config_file(path)

            self.assertEqual(read(b'{"language": "ru"}'), "ru")
            self.assertEqual(read(b'\xef\xbb\xbf{"language": "ru"}'), "ru", "a BOM is no trouble")
            self.assertEqual(read(b'{"language": "RU", "telegram": 5}'), "ru", "the rest of the file is not looked at")
            self.assertEqual(read(b'{"language": "fr"}'), "en")
            self.assertEqual(read(b"{broken"), "en")
            self.assertEqual(read(b"[1, 2]"), "en")
            self.assertEqual(read(b"{}"), "en")
            self.assertEqual(read(None), "en")
            path.write_bytes(b'{"language": "ru"}')
            self.assertEqual(i18n.init_from_config_file(path), "ru")
            self.assertEqual(default_language(), "ru")
            path.write_bytes(b'{"language": "en"}')
            self.assertEqual(i18n.init_from_config_file(path), "en")
            self.assertEqual(default_language(), "en")


class StatusTests(unittest.TestCase):
    """The statuses of a room: the same logic in either language, and the Russian words as they were."""

    ROOM = Room("gold01", "Gold")

    def statuses(self, code: str) -> dict[str, object]:
        """Every kind of status, made in the language `code` (the Msg keeps its words in it)."""
        held_disk = Msg(STATUS_HELD, {"reasons": joined(Msg(HOLD_TEXTS[HOLD_DISK], {}, code), Msg(HOLD_TEXTS[HOLD_PAUSE], {}, code))}, code)
        return {
            "starting": Msg(STATUS_STARTING, {}, code), "checking": Msg(STATUS_CHECKING, {}, code), "offline": Msg(STATUS_OFFLINE, {}, code),
            "no_stream": Msg(STATUS_NO_STREAM, {}, code), "private": Msg(STATUS_PRIVATE, {}, code), "recording": Msg(STATUS_RECORDING, {}, code),
            "finished": Msg(STATUS_FINISHED, {}, code), "closing": Msg(STATUS_CLOSING, {}, code), "stopped": Msg(STATUS_STOPPED, {}, code),
            "error": Msg(STATUS_ERROR, {"reason": "network down"}, code), "held_disk": held_disk,
            "held_pause": Msg(STATUS_HELD, {"reasons": joined(Msg(HOLD_TEXTS[HOLD_PAUSE], {}, code))}, code),
            "held_favorites": Msg(STATUS_HELD, {"reasons": joined(Msg(HOLD_TEXTS[HOLD_FAVORITES], {}, code))}, code),
            "tango_off": Msg(TANGO_DISABLED_TEXT, {}, code), "not_started": Msg(STATUS_NOT_STARTED, {}, code),
        }

    EXPECTED_KINDS = {
        "starting": "checking", "checking": "checking", "offline": "offline", "no_stream": "nostream", "private": "nostream", "recording": "recording",
        "finished": "finished", "closing": "closing", "stopped": "stopped", "error": "error", "held_disk": "held", "held_pause": "held",
        "held_favorites": "held", "tango_off": "off", "not_started": "checking",
    }

    def test_every_status_and_every_hold_has_the_same_kind_in_english_and_in_russian(self) -> None:
        english, russian = self.statuses("en"), self.statuses("ru")
        self.assertEqual(set(english), set(self.EXPECTED_KINDS))
        for name, expected in self.EXPECTED_KINDS.items():
            self.assertEqual(classify(self.ROOM, english[name]), expected, f"{name} in English")
            self.assertEqual(classify(self.ROOM, russian[name]), expected, f"{name} in Russian")
        off = Room("gold02", "Off", enabled=False)
        for name in ("held_disk", "error", "offline"):
            self.assertEqual((classify(off, english[name]), classify(off, russian[name])), ("off", "off"), name)
        self.assertEqual(classify(off, english["recording"]), "recording", "a room that is switched off but still recording keeps its kind")
        self.assertEqual(classify(off, english["closing"]), "closing")

    def test_the_russian_texts_are_word_for_word_what_the_program_said_before(self) -> None:
        for template, original in RUSSIAN_STATUSES.items():
            self.assertEqual(Msg(template, {}, "ru"), original, template)
            self.assertEqual(tr(template), original, "the program's language")
        for name, original in RUSSIAN_HOLDS.items():
            self.assertEqual(Msg(HOLD_TEXTS[name], {}, "ru"), original, name)
        statuses = self.statuses("ru")
        self.assertEqual(statuses["error"], "ошибка: network down")
        self.assertEqual(statuses["held_disk"], "пауза: мало места, вручную")
        self.assertEqual(statuses["held_pause"], "пауза: вручную")
        self.assertEqual(statuses["held_favorites"], "пауза: только избранные")

    def test_the_english_texts_are_short_enough_for_the_column_of_the_console(self) -> None:
        from live_recorder.tui.formats import status_text
        from live_recorder.tui.room_table import STATUS_COLUMN_WIDTH

        with process_language("en"):
            for name, status in self.statuses("en").items():
                cell = status_text(status).plain
                if name not in ("error", "held_disk", "held_pause", "held_favorites", "tango_off", "not_started"):
                    self.assertLessEqual(len(cell), STATUS_COLUMN_WIDTH, f"{name}: {cell!r}")
            self.assertEqual(status_text(self.statuses("en")["recording"]).plain, "●  RECORDING")
            self.assertEqual(status_text(self.statuses("en")["no_stream"]).plain, "●  ONLINE · NO HLS")
            self.assertEqual(status_text(self.statuses("en")["error"]).plain, "!  error: network down")
        self.assertEqual(status_text(self.statuses("en")["recording"]).plain, "●  ЗАПИСЬ", "the cell follows the program's language, whatever the status was made in")
        self.assertEqual(status_text(self.statuses("en")["no_stream"]).plain, "●  ОНЛАЙН · HLS НЕДОСТУПЕН")
        self.assertEqual(status_text(self.statuses("ru")["held_pause"]).plain, "·  пауза: вручную")

    def test_events_get_the_kind_the_page_always_painted_them_with(self) -> None:
        def old_class(text: str) -> str:  # the rule of the old feed.js
            lower = text.lower()
            if "ошибк" in lower:
                return "error"
            if "запись" in lower and "остановлен" not in lower:
                return "recording"
            return "sent" if "отправлено" in lower else "info"

        statuses = self.statuses("ru")
        samples: list[object] = [value for value in statuses.values()]
        samples += [
            "запись приостановлена вручную", "запись возобновлена", "запись приостановлена вручную (с прошлого запуска)",
            "мало места на диске: свободно 12.3 ГБ, записи приостановлены (закрыто: 3)", "место освободилось: свободно 31.0 ГБ, записи возобновляются",
            "отправлено: Alpha_2026.mp4", "ошибка отправки (1/5): сеть", "тема в Telegram недоступна: нет прав", "файл пока не проверить: x",
            "Telegram просит подождать 5 с", "sent", "Привет", "",
        ]
        expected = {"error": "error", "recording": "recording", "sent": "sent", "info": "info"}
        for sample in samples:
            self.assertEqual(event_kind(sample), expected[old_class(str(sample))], repr(sample))
            with use_language("en"):
                self.assertEqual(event_kind(sample), expected[old_class(str(sample))], f"{sample!r} judged in English")
        # the same Msg, made in English: the same kind (the Russian words are the judge, whatever language it was made in)
        for name, value in self.statuses("en").items():
            self.assertEqual(event_kind(value), event_kind(statuses[name]), name)
        self.assertEqual(event_kind(Msg(STATUS_ERROR, {"reason": "x"}, "en")), "error")
        self.assertEqual(event_kind(Msg(STATUS_RECORDING, {}, "en")), "recording")
        self.assertEqual(event_kind(Msg(STATUS_CLOSING, {}, "en")), "recording", "as 'закрываю запись…' always was")
        self.assertEqual(event_kind(Msg(STATUS_STOPPED, {}, "en")), "info")


class StateAndRequestTests(unittest.TestCase):
    """The state of the program for a viewer: its texts in the language of the request, the cache per language, the server."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        self.store = RoomStore(base / "rooms.json")
        self.rooms = {
            "recording": Room("lang01", "One"), "closing": Room("lang02", "Two"), "no_stream": Room("lang03", "Three"),
            "private": Room("lang04", "Four"), "checking": Room("lang05", "Five"), "offline": Room("lang06", "Six"),
            "finished": Room("lang07", "Seven"), "error": Room("lang08", "Eight"), "held": Room("lang09", "Nine"),
            "stopped": Room("lang10", "Ten"), "off": Room("lang11", "Eleven", enabled=False),
        }
        for room in self.rooms.values():
            self.store.add(room)
        self.app = h.application(self.store, self.paths)
        self.monitor = self.app.monitor
        self.backend = self.app.backend
        statuses = {
            "recording": STATUS_RECORDING, "closing": STATUS_CLOSING, "no_stream": STATUS_NO_STREAM, "private": STATUS_PRIVATE,
            "checking": STATUS_CHECKING, "offline": STATUS_OFFLINE, "finished": STATUS_FINISHED, "stopped": STATUS_STOPPED, "off": STATUS_STOPPED,
        }
        for name, room in self.rooms.items():
            runtime = RoomRuntime()
            if name in statuses:
                runtime.status = status_msg(statuses[name])
            elif name == "error":
                runtime.status = status_msg(STATUS_ERROR, reason="network down")
            self.monitor.runtimes[room.key] = runtime
        self.monitor.set_hold(HOLD_DISK, HOLD_TEXTS[HOLD_DISK])
        self.monitor.set_hold(HOLD_PAUSE, HOLD_TEXTS[HOLD_PAUSE])
        self.monitor.runtimes[self.rooms["held"].key].status = self.monitor._hold_status(self.rooms["held"].key)
        self.monitor.add_event("Gold", status_msg(STATUS_RECORDING))
        self.monitor.add_event("Gold", status_msg(STATUS_ERROR, reason="boom"))
        self.monitor.add_event("Gold", status_msg(STATUS_STOPPED))
        self.monitor.add_event("Plain", "отправлено: a.mp4")
        self.backend.invalidate()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def rows(self, state: dict) -> dict[str, dict]:
        return {row["key"]: row for row in state["rooms"]}

    def test_the_state_has_the_same_kinds_and_its_texts_in_the_language_asked_for(self) -> None:
        english, russian = self.backend.state("en"), self.backend.state("ru")
        rows_en, rows_ru = self.rows(english), self.rows(russian)
        self.assertEqual({key: row["kind"] for key, row in rows_en.items()}, {key: row["kind"] for key, row in rows_ru.items()})
        kinds = {name: rows_en[room.key]["kind"] for name, room in self.rooms.items()}
        self.assertEqual(kinds, {"recording": "recording", "closing": "closing", "no_stream": "nostream", "private": "nostream", "checking": "checking",
                                 "offline": "offline", "finished": "finished", "error": "error", "held": "held", "stopped": "stopped", "off": "off"})
        for key, row in rows_en.items():
            self.assertIsNone(CYRILLIC.search(row["status"]), f"English state, Russian status: {row['status']!r}")
        for key, row in rows_ru.items():
            self.assertNotRegex(row["status"], r"^(RECORDING|checking|offline|stopped|starting|broadcast ended)$", row["status"])
            self.assertIsNone(re.search("[A-Za-z]{4}", row["status"].replace("PRIVATE", "").replace("HLS", "").replace("network down", "")),
                              f"Russian state, English status: {row['status']!r}")
        self.assertEqual(rows_en[self.rooms["recording"].key]["status"], "RECORDING")
        self.assertEqual(rows_ru[self.rooms["recording"].key]["status"], "ЗАПИСЬ")
        self.assertEqual(rows_en[self.rooms["error"].key]["status"], "error: network down")
        self.assertEqual(rows_ru[self.rooms["error"].key]["status"], "ошибка: network down")
        self.assertEqual(rows_en[self.rooms["held"].key]["status"], "paused: low disk space, manually")
        self.assertEqual(rows_ru[self.rooms["held"].key]["status"], "пауза: мало места, вручную")
        self.assertEqual(rows_en[self.rooms["private"].key]["private"], True)
        self.assertEqual(rows_ru[self.rooms["private"].key]["private"], True)
        self.assertEqual(english["hold"]["reasons"], ["low disk space", "manually"])
        self.assertEqual(russian["hold"]["reasons"], ["мало места", "вручную"])

    def test_the_events_of_the_state_come_in_the_language_asked_for_with_their_kind(self) -> None:
        english, russian = self.backend.state("en")["events"], self.backend.state("ru")["events"]
        self.assertEqual([e["room"] for e in english], ["Gold", "Gold", "Gold", "Plain"])
        self.assertEqual([e["text"] for e in english], ["RECORDING", "error: boom", "stopped", "отправлено: a.mp4"])
        self.assertEqual([e["text"] for e in russian], ["ЗАПИСЬ", "ошибка: boom", "остановлена", "отправлено: a.mp4"])
        self.assertEqual([e["kind"] for e in english], ["recording", "error", "info", "sent"])
        self.assertEqual([e["kind"] for e in russian], [e["kind"] for e in english])

    def test_the_snapshot_is_kept_per_language_and_never_shown_to_the_other(self) -> None:
        first_ru = self.backend.state("ru")
        first_en = self.backend.state("en")
        self.assertIsNot(first_ru, first_en)
        self.assertIs(self.backend.state("ru"), first_ru, "the same language is served from the cache")
        self.assertIs(self.backend.state("en"), first_en)
        row = lambda state: self.rows(state)[self.rooms["recording"].key]["status"]  # noqa: E731
        self.assertEqual((row(first_ru), row(first_en)), ("ЗАПИСЬ", "RECORDING"))
        with use_language("en"):
            self.assertIs(self.backend.state(), first_en, "without an argument: the language of the request")
        self.assertIs(self.backend.state(), first_ru, "outside a request: the program's")
        self.backend.invalidate()
        self.assertIsNot(self.backend.state("ru"), first_ru, "invalidate clears every language")
        self.assertIsNot(self.backend.state("en"), first_en)

    def test_a_refusal_of_an_action_is_in_the_language_of_the_request(self) -> None:
        with use_language("en"):
            with self.assertRaises(ActionError) as caught:
                self.backend.start_room("nonexistent")
            self.assertEqual(str(caught.exception), "There is no such room in the list")
            self.assertEqual(self.backend.stop_room(self.rooms["recording"].key), f"Monitoring off: {self.rooms['recording'].folder_name}")
        with self.assertRaises(ActionError) as caught:
            self.backend.start_room("nonexistent")
        self.assertEqual(str(caught.exception), "Такой комнаты нет в списке")

    def test_a_status_set_again_from_the_thread_of_another_language_is_no_news(self) -> None:
        room = Room("dedupe1", "Dedupe")
        runtime = RoomRuntime()
        monitor = self.monitor
        monitor.events.clear()
        with use_language("en"):
            monitor._set_status(room, runtime, Msg(STATUS_RECORDING, {}, "en"))
        with use_language("ru"):
            monitor._set_status(room, runtime, Msg(STATUS_RECORDING, {}, "ru"))
            monitor._set_status(room, runtime, STATUS_RECORDING)
        self.assertEqual(len(monitor.events), 1, [e[2] for e in monitor.events])
        monitor._set_status(room, runtime, Msg(STATUS_ERROR, {"reason": "a"}, "en"))
        monitor._set_status(room, runtime, Msg(STATUS_ERROR, {"reason": "a"}, "ru"))
        self.assertEqual(len(monitor.events), 2, "the same error in another language: no new event")
        monitor._set_status(room, runtime, Msg(STATUS_ERROR, {"reason": "b"}, "ru"))
        self.assertEqual(len(monitor.events), 3, "another reason is another status")
        monitor._set_status(room, runtime, Msg(STATUS_CHECKING, {}, "en"))
        monitor._set_status(room, runtime, Msg(STATUS_OFFLINE, {}, "en"))
        monitor._set_status(room, runtime, Msg(STATUS_CHECKING, {}, "ru"))
        monitor._set_status(room, runtime, Msg(STATUS_OFFLINE, {}, "ru"))
        self.assertEqual(localize(monitor.events[-1][2], "ru"), "оффлайн", "'offline' again right after 'offline' is not told twice")
        self.assertEqual(len(monitor.events), 4)

    def test_the_notifications_of_the_bot_do_not_repeat_a_status_and_follow_the_program_language(self) -> None:
        room = Room("notify1", "Notify")
        runtime = RoomRuntime()
        monitor = self.monitor
        feed = NotificationFeed(monitor)
        feed._last_event = datetime.now()
        while datetime.now() <= feed._last_event:  # (Python 3.12 on Windows: the clock of datetime.now() ticks every 15.6 ms, and an event of the same tick is "not newer")
            time.sleep(0.001)
        with use_language("en"):
            monitor._set_status(room, runtime, Msg(STATUS_RECORDING, {}, "en"))
        with use_language("ru"):
            monitor._set_status(room, runtime, Msg(STATUS_RECORDING, {}, "ru"))
        monitor._set_status(room, runtime, Msg(STATUS_ERROR, {"reason": "bad <b>"}, "en"))
        monitor._set_status(room, runtime, Msg(STATUS_FINISHED, {}, "en"))
        text = feed.next_message(True, BotTiming())
        name = room.folder_name
        self.assertEqual(text, f"🔴 <b>{name}</b>: запись началась\n⚠️ <b>{name}</b>: ошибка: bad &lt;b&gt;\n⚫ <b>{name}</b>: эфир завершён")
        time.sleep(0.05)  # (the coarse clock of Python 3.12 on Windows, see above)
        with process_language("en"):
            monitor._set_status(room, runtime, Msg(STATUS_RECORDING, {}, "ru"))
            monitor._set_status(room, runtime, Msg(STATUS_ERROR, {"reason": "bad"}, "ru"))
            self.assertEqual(
                feed.next_message(True, BotTiming()), f"🔴 <b>{name}</b>: recording started\n⚠️ <b>{name}</b>: error: bad",
                "the bot talks in the program's language: the words follow it, the logic does not",
            )

    def test_the_log_gets_the_statuses_in_plain_english(self) -> None:
        import logging

        records: list[str] = []

        class Catch(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        log = logging.getLogger("live_recorder")
        handler = Catch(level=logging.INFO)
        log.addHandler(handler)
        level = log.level
        log.setLevel(logging.INFO)
        try:
            room, runtime = Room("logged1", "Logged"), RoomRuntime()
            self.monitor._set_status(room, runtime, Msg(STATUS_ERROR, {"reason": "refused"}, "ru"))
            self.monitor.add_event("Диск", status_msg(STATUS_STOPPED))
        finally:
            log.removeHandler(handler)
            log.setLevel(level)
        self.assertTrue(any(line == f"Status: {room.folder_name} | starting -> error: refused" for line in records), records)
        self.assertTrue(any(line == "Event: Диск | stopped" for line in records), records)


class WebLanguageTests(unittest.TestCase):
    """The language of a request on a connection that is reused, and what the server puts in the page."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        self.store = RoomStore(base / "rooms.json")
        self.room = Room("web001", "Webby")
        self.store.add(self.room)
        self.app = h.application(self.store, self.paths)
        self.monitor = self.app.monitor
        runtime = RoomRuntime()
        runtime.status = status_msg(STATUS_RECORDING)
        self.monitor.runtimes[self.room.key] = runtime
        self.monitor.add_event("Webby", status_msg(STATUS_RECORDING))
        self.backend = self.app.make_backend(request_exit=lambda kind: None)
        self.console = WebConsole(WebSettings(port=free_port()), self.backend, WebTiming(serve_poll_seconds=0.02), self.app.settings_editor)
        self.assertIsNotNone(self.console.start())

    def tearDown(self) -> None:
        self.console.stop()
        self.tmp.cleanup()

    def connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=10)

    def call(self, conn: http.client.HTTPConnection, method: str, path: str, lang: str | None, body=None) -> tuple[int, dict | bytes]:
        headers = {"Host": f"127.0.0.1:{self.console.port}", "X-Live-Token": self.console.token}
        if lang is not None:
            headers["X-Lang"] = lang
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = conn.getresponse()
        data = response.read()
        return response.status, json.loads(data) if response.getheader("Content-Type", "").startswith("application/json") else data

    def status_of(self, state: dict) -> str:
        return next(row["status"] for row in state["rooms"] if row["key"] == self.room.key)

    def test_each_request_is_answered_in_its_own_language_on_one_connection(self) -> None:
        self.assertTrue(isinstance(self.console._server, __import__("socketserver").ThreadingMixIn), "one thread per connection: the language is per thread")
        conn = self.connection()
        self.addCleanup(conn.close)
        # the sequence: Russian, English, garbage, nothing, English, Russian - and the same connection (one server thread) for all
        order = [("ru", "ЗАПИСЬ"), ("en", "RECORDING"), ("klingon", "ЗАПИСЬ"), (None, "ЗАПИСЬ"), ("en", "RECORDING"), ("ru-RU", "ЗАПИСЬ"), ("EN", "RECORDING"), ("", "ЗАПИСЬ")]
        for lang, expected in order:
            status, state = self.call(conn, "GET", "/api/state", lang)
            self.assertEqual(status, 200)
            self.assertEqual(self.status_of(state), expected, f"X-Lang: {lang!r}")
            self.assertEqual(state["events"][-1]["text"], expected, f"the events too, X-Lang: {lang!r}")
            self.assertEqual(state["events"][-1]["kind"], "recording")
        # an action that is refused: the message in the language of THIS request
        for lang, expected in (("en", "There is no such room in the list"), ("ru", "Такой комнаты нет в списке"), ("en", "There is no such room in the list"), (None, "Такой комнаты нет в списке")):
            status, answer = self.call(conn, "POST", "/api/rooms/zzz999/start", lang, {})
            self.assertEqual((status, answer["ok"], answer["error"]), (404, False, expected), f"X-Lang: {lang!r}")
        # and a state request right after a refusal is not poisoned by it
        self.assertEqual(self.status_of(self.call(conn, "GET", "/api/state", "ru")[1]), "ЗАПИСЬ")

    def test_many_connections_at_once_each_keep_their_language(self) -> None:
        problems: list[str] = []

        def viewer(lang: str, expected: str) -> None:
            conn = self.connection()
            try:
                for _ in range(15):
                    _status, state = self.call(conn, "GET", "/api/state", lang)
                    if self.status_of(state) != expected:
                        problems.append(f"{lang}: {self.status_of(state)}")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{lang}: {exc!r}")
            finally:
                conn.close()

        threads = [threading.Thread(target=viewer, args=pair) for pair in (("en", "RECORDING"), ("ru", "ЗАПИСЬ")) * 3]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(problems, [])

    def test_a_program_in_english_answers_a_request_without_a_language_in_english(self) -> None:
        with process_language("en"):
            conn = self.connection()
            self.addCleanup(conn.close)
            self.backend.invalidate()
            for lang, expected in ((None, "RECORDING"), ("ru", "ЗАПИСЬ"), (None, "RECORDING"), ("de", "RECORDING"), ("en", "RECORDING")):
                self.assertEqual(self.status_of(self.call(conn, "GET", "/api/state", lang)[1]), expected, f"X-Lang: {lang!r}")
            status, answer = self.call(conn, "POST", "/api/rooms/zzz999/start", None, {})
            self.assertEqual(answer["error"], "There is no such room in the list")
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{self.console.port}"})
            page = conn.getresponse().read().decode("utf-8")
            self.assertIn('<meta name="lang" content="en">', page)
        conn2 = self.connection()
        self.addCleanup(conn2.close)
        conn2.request("GET", "/", headers={"Host": f"127.0.0.1:{self.console.port}"})
        page = conn2.getresponse().read().decode("utf-8")
        self.assertIn('<meta name="lang" content="ru">', page, "the page carries the program's language next to the token")
        self.assertNotIn("__LANG__", page)
        self.assertIn(self.console.token, page)


class SettingTests(unittest.TestCase):
    """`language` in config.json and in the settings window."""

    def test_the_loader_takes_en_or_ru_and_complains_about_the_rest(self) -> None:
        for content, language_, note in (
            ({}, "en", ""), ({"language": "en"}, "en", ""), ({"language": "ru"}, "ru", ""), ({"language": "RU"}, "ru", ""),
            ({"language": "ru-RU"}, "ru", ""), ({"language": "fr"}, "en", "x"), ({"language": 5}, "en", "x"), ({"language": None}, "en", "x"),
            ({"language": ""}, "en", "x"),
        ):
            with process_language("en"):
                settings = AppSettings.from_document(content)
            self.assertEqual(settings.language, language_, content)
            self.assertEqual(bool(settings.language_note), bool(note), content)
            if note:
                self.assertEqual(settings.language_note, 'config.json: language must be "en" or "ru": English is used')
                self.assertIn(settings.language_note, settings.notes())
        self.assertEqual(AppSettings().language, "en")
        with process_language("en"):
            self.assertEqual(AppSettings.from_document({"language": "fr"}, "x.json").language_note, 'x.json: language must be "en" or "ru": English is used')
        self.assertEqual(AppSettings.from_document({}, problem="broken", missing=False).language_note, "", "an unreadable file is told by the other sections")
        self.assertEqual(AppSettings.from_document({"language": "fr"}).language_note, 'config.json: language должен быть "en" или "ru": взят английский')

    def test_the_example_config_has_the_key(self) -> None:
        example = json.loads((h.PROJECT / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["language"], "en")
        self.assertEqual(AppSettings.from_document(example).language_note, "")

    def test_the_settings_window_offers_the_language_as_a_choice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"language": "en", "bot": {"token": "SECRET-1"}}, indent=2), encoding="utf-8")
            editor = SettingsEditor(path)
            described = editor.describe()
            fields = {f["key"]: f for group in described["groups"] for f in group["fields"]}
            field = fields["language"]
            self.assertEqual((field["type"], field["value"], field["default"], field["restart"], field["editable"]), ("choice", "en", "en", True, True))
            self.assertEqual(field["options"], [{"value": "en", "label": "English"}, {"value": "ru", "label": "Русский"}])
            self.assertNotIn("options", fields["disk.min_free_gb"], "only a choice has options")
            answer = editor.save(described["version"], {"language": "ru"})
            self.assertEqual(answer["values"], {"language": "ru"})
            self.assertTrue(answer["restart_needed"])
            written = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(written, {"language": "ru", "bot": {"token": "SECRET-1"}})
            self.assertNotIn("SECRET-1", json.dumps(answer))
            with self.assertRaises(Exception) as caught:  # nothing changed: nothing to save
                editor.save(answer["version"], {"language": "ru"})
            self.assertIn("Нечего сохранять", str(caught.exception))
            for bad in ("de", "RU", "", None, 5, ["ru"], True):
                with self.assertRaises(Exception, msg=repr(bad)) as refused:
                    editor.save(answer["version"], {"language": bad})
                self.assertEqual(getattr(refused.exception, "key", ""), "language", repr(bad))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["language"], "ru", "a refused value writes nothing")
            # a key of the top level is added at the end of a file that has none
            path.write_text(json.dumps({"web": {"port": 8765}}), encoding="utf-8")
            fresh = editor.describe()
            editor.save(fresh["version"], {"language": "en", "disk.min_free_gb": 30})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"web": {"port": 8765}, "language": "en", "disk": {"min_free_gb": 30}})


class CoverageTests(unittest.TestCase):
    """`python -m live_recorder.i18n`: the check of the catalogs, and what it is made of."""

    def test_the_whole_program_passes_the_check(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = checker.main([])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("0 problems", out.getvalue())

    def test_the_check_runs_as_a_command(self) -> None:
        done = subprocess.run([sys.executable, "-m", "live_recorder.i18n"], cwd=SANDBOX, capture_output=True, text=True, encoding="utf-8", env=h.UTF8_ENV, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def call_problems(self, source: str) -> list[str]:
        scan = checker.Scan()
        tree = ast.parse(source)
        scan.marked = checker.marked_names([tree])  # (what the whole run learns from every file of the program first)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "plural", "mark"):
                scan.call(node, "x.py:1")
        return scan.problems

    def test_the_check_finds_what_it_is_for(self) -> None:
        self.assertEqual(self.call_problems('tr("Hello {name}", name=1)\ntr("Plain")\nplural(2, "a|b")\nSTATUS_X = mark("X")\nTEXT = mark("T")\ntr(STATUS_X)\ntr(self.TEXT)'), [])
        self.assertTrue(any("needs ['name']" in p for p in self.call_problems('tr("Hello {name}")')))
        self.assertTrue(any("plain string literal" in p for p in self.call_problems('tr(f"Hello {name}")')))
        self.assertTrue(any("plain string literal" in p for p in self.call_problems('tr("a" + "b")')))
        self.assertTrue(any("plain string literal" in p for p in self.call_problems("plural(2, forms)")))
        self.assertTrue(any("must be English" in p for p in self.call_problems('tr("Привет")')))
        self.assertTrue(any("not a valid format template" in p for p in self.call_problems('tr("Broken {")')))
        self.assertEqual(self.call_problems('tr("Spread {name}", **values)'), [], "a call with ** passes whatever it passes")

    def test_a_constant_shown_with_tr_must_be_marked_somewhere(self) -> None:
        unmarked = self.call_problems('STATUS_X = "plain text"\ntr(STATUS_X)')
        self.assertEqual(len(unmarked), 1)
        self.assertIn("STATUS_X is not defined with mark", unmarked[0])
        self.assertTrue(self.call_problems("tr(module.NEVER_MARKED)"), "an attribute is judged by its name")
        self.assertEqual(self.call_problems('A = mark("a")\nB = A\nC = B\ntr(C)\ntr(self.B)'), [], "a name that holds a marked one is marked")
        self.assertEqual(self.call_problems("tr(template)\ntr(self.label)"), [], "a variable holds what a marked constant gave it: not followed")
        self.assertEqual(len(self.call_problems('TEXTS = {1: mark("x")}\ntr(TEXTS)')), 1)

    def test_the_check_reads_the_marks_of_the_page(self) -> None:
        scan = checker.Scan()
        scan.page_markup('<p>skip</p><button data-i-title="Close it" data-i>Close</button>\n<input data-i-placeholder="Search here">\n<!-- <b data-i>Hidden</b> -->', "i.html")
        scan.page_script('const a = t("Hello {name}", {name}); t(\'It\\\'s\'); x.t("no"); plural(n, "room|rooms"); plural(n, forms);\n', "s.js")
        self.assertEqual(set(scan.page_texts), {"Close it", "Close", "Search here", "Hello {name}", "It's", "room|rooms"})
        self.assertEqual(scan.page_texts["Hello {name}"], ["s.js:1"])

    def test_the_check_reports_russian_outside_the_dictionary_unless_the_line_is_kept(self) -> None:
        scan = checker.Scan()
        scan.page_russian("const a = 1;\nconst b = 'Привет';\nconst c = 'Язык'; // i18n: keep\n", "a.js")
        self.assertEqual(len(scan.problems), 1)
        self.assertIn("a.js:2", scan.problems[0])

    def test_the_placeholders_of_a_translation_are_compared(self) -> None:
        self.assertEqual(checker.placeholders("a {x} {y.z} {w[0]}"), {"x", "y", "w"})
        self.assertIsNone(checker.placeholders("{broken"))
        for code in ("ru",):
            for template, translation in catalog(code).items():
                self.assertEqual(checker.placeholders(template), checker.placeholders(translation), template)

    def test_the_page_dictionary_and_the_markup_agree(self) -> None:
        dictionary = checker.page_dictionary(STATIC)["ru"]
        scan = checker.Scan()
        scan.page(STATIC)
        for text in scan.page_texts:
            self.assertIn(text, dictionary, text)


class PageTests(unittest.TestCase):
    """The page's side: the module that translates, run by node when it is installed."""

    def node(self, script: str) -> object:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        done = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def load(self, lang: str, saved: str | None = None) -> str:
        """A script that makes the page's i18n module in a page whose program speaks `lang` (and whose viewer saved `saved`)."""
        url = (STATIC / "js" / "i18n.js").as_uri()
        return (
            "const store = {}; " + (f"store['live.lang'] = {json.dumps(saved)}; " if saved else "")
            + LOCAL_STORAGE
            + f" globalThis.document = {{ querySelector: () => ({{ content: {json.dumps(lang)} }}), documentElement: {{ lang: '' }},"
            + " querySelectorAll: () => [] };"
            + f" const i18n = await import({json.dumps(url)}); "
        )

    def test_t_translates_replaces_names_and_leaves_unknown_texts_alone(self) -> None:
        script = self.load("ru") + (
            "console.log(JSON.stringify([i18n.getLang(), i18n.t('RECORDING'), i18n.t('Loading…'), i18n.t('Nobody translated this'),"
            " i18n.t('Hello {name}, {n} left, {gone}', { name: 'Bob', n: 0 }), i18n.t('toString'), i18n.t('__proto__')]));"
        )
        self.assertEqual(self.node(script), ["ru", "ЗАПИСЬ", "Загружаю…", "Nobody translated this", "Hello Bob, 0 left, {gone}", "toString", "__proto__"])
        script = self.load("en") + "console.log(JSON.stringify([i18n.getLang(), i18n.t('RECORDING'), i18n.t('Hello {name}', { name: 'Bob' })]));"
        self.assertEqual(self.node(script), ["en", "RECORDING", "Hello Bob"])

    def test_the_language_is_the_saved_choice_else_the_programs(self) -> None:
        for program, saved, expected in (("ru", None, "ru"), ("en", None, "en"), ("en", "ru", "ru"), ("ru", "en", "en"), ("ru", "klingon", "ru"), ("de", None, "en")):
            script = self.load(program, saved) + "console.log(JSON.stringify(i18n.getLang()));"
            self.assertEqual(self.node(script), expected, (program, saved))

    def test_plural(self) -> None:
        forms = "a|b|c"  # (three forms: the Russian rule applies in Russian; English takes the first and the last)
        script = self.load("ru") + f"console.log(JSON.stringify([0, 1, 2, 4, 5, 11, 12, 14, 21, 22, 25, 101, 111].map((n) => i18n.plural(n, {json.dumps(forms)}))));"
        self.assertEqual(self.node(script), ["c", "a", "b", "b", "c", "c", "c", "c", "a", "b", "c", "a", "c"])
        script = self.load("en") + "console.log(JSON.stringify([0, 1, 2, 21].map((n) => i18n.plural(n, 'file|files'))));"
        self.assertEqual(self.node(script), ["files", "file", "files", "files"])

    def test_set_lang_saves_rewrites_the_marked_texts_and_tells_the_modules(self) -> None:
        url = (STATIC / "js" / "i18n.js").as_uri()
        script = (
            "const store = {}; " + LOCAL_STORAGE
            + " const el = (attrs, text) => { const a = { ...attrs }; return { dataset: {}, textContent: text, classList: { toggle() {} },"
            " getAttribute: (k) => (k in a ? a[k] : null), setAttribute(k, v) { a[k] = v; }, attrs: a }; };"
            " const label = el({}, ' Loading… '), tipped = el({ 'data-i-title': 'Light or dark theme' }, ''), plain = el({}, 'x');"
            " const pick = (selector) => selector === '[data-i]' ? [label] : selector === '[data-i-title]' ? [tipped] : [];"
            " globalThis.document = { querySelector: () => ({ content: 'en' }), documentElement: { lang: '' }, querySelectorAll: pick };"
            f" const i18n = await import({json.dumps(url)});"
            " const log = []; i18n.onLangChange((code) => log.push(code));"
            " i18n.initI18n(); const before = [label.textContent, tipped.attrs.title, document.documentElement.lang];"
            " i18n.setLang('ru'); const after = [label.textContent, tipped.attrs.title, document.documentElement.lang, store['live.lang']];"
            " i18n.setLang('ru'); i18n.setLang('xx'); i18n.setLang('en');"
            " console.log(JSON.stringify({ before, after, log, back: [label.textContent, tipped.attrs.title, document.documentElement.lang] }));"
        )
        self.assertEqual(self.node(script), {
            "before": ["Loading…", "Light or dark theme", "en"], "after": ["Загружаю…", "Светлая или тёмная тема", "ru", "ru"],
            "log": ["ru", "en"], "back": ["Loading…", "Light or dark theme", "en"],
        })

    def test_the_labels_of_the_kinds_follow_the_language(self) -> None:
        url = (STATIC / "js" / "store.js").as_uri()
        i18n_url = (STATIC / "js" / "i18n.js").as_uri()
        script = (
            "const store = {}; " + LOCAL_STORAGE
            + " globalThis.document = { querySelector: () => ({ content: 'en' }), documentElement: { lang: '' }, querySelectorAll: () => [] };"
            f" const s = await import({json.dumps(url)}); const i18n = await import({json.dumps(i18n_url)});"
            " const kinds = Object.keys(s.KIND_LABEL); const row = (kind) => ({ kind, status: 'raw' });"
            " const en = kinds.map((k) => s.kindLabel(row(k))); i18n.setLang('ru'); const ru = kinds.map((k) => s.kindLabel(row(k)));"
            " console.log(JSON.stringify({ kinds, en, ru, filters: s.FILTERS.map((f) => f[1]()), paid: s.kindLabel({ kind: 'nostream', private: true }) }));"
        )
        result = self.node(script)
        self.assertEqual(result["kinds"], ["recording", "closing", "nostream", "checking", "offline", "finished", "error", "stopped", "off", "held"])
        self.assertEqual(result["ru"], ["ЗАПИСЬ", "ЗАКРЫВАЮ", "ОНЛАЙН · НЕТ HLS", "ПРОВЕРКА", "ОФФЛАЙН", "ЭФИР ЗАВЕРШЁН", "ОШИБКА", "ОСТАНОВЛЕНА", "ВЫКЛЮЧЕНА", "ПАУЗА"])
        self.assertEqual(result["en"][:3], ["RECORDING", "CLOSING", "ONLINE · NO HLS"])
        self.assertFalse(any(CYRILLIC.search(label) for label in result["en"]))
        self.assertEqual(result["filters"], ["Все", "Запись", "Онлайн", "Оффлайн", "Выключены", "Ошибки"])
        self.assertEqual(result["paid"], "PRIVATE")

    def test_every_request_of_the_page_says_its_language(self) -> None:
        api = (STATIC / "js" / "api.js").read_text(encoding="utf-8")
        self.assertIn('"X-Lang": getLang()', api)
        self.assertIn('import { getLang } from "./i18n.js"', api)
        main = (STATIC / "js" / "main.js").read_text(encoding="utf-8")
        self.assertIn("initI18n();", main)
        page = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="lang" content="__LANG__">', page)
        self.assertEqual(len(re.findall(r'data-lang="(en|ru)"', page)), 2, "the switch has an EN and an RU button")

    def test_the_events_are_painted_by_the_kind_the_program_gives(self) -> None:
        feed = (STATIC / "js" / "feed.js").read_text(encoding="utf-8")
        self.assertIn("EVENT_CLASS[e.kind]", feed)
        for word in ("ошибк", "отправлено", "includes("):
            self.assertNotIn(word, feed, "the page no longer guesses the colour from the words")
        self.assertIn('error: "t-err", recording: "t-rec", sent: "t-ok"', feed)


if __name__ == "__main__":
    unittest.main(verbosity=1)
