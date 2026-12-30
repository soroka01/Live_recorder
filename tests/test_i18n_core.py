"""English and Russian of the core area: the answers of the backend, the settings window, the notes on config.json, the state of the
program, the command line and main.py. The suites run in Russian (the old expectations); this one asks for English itself
(`use_language("en")`) and looks that no Russian letter is left in what a viewer reads, and that Russian is still what it was."""
from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

SANDBOX = h.build_sandbox()

from live_recorder import i18n  # noqa: E402
from live_recorder.backend import ActionError  # noqa: E402
from live_recorder.control import ControlChannel, ControlCommands, InstanceLock  # noqa: E402
from live_recorder.core.settings import AppSettings  # noqa: E402
from live_recorder.core.settings_editor import SettingsEditor, SettingsRefused  # noqa: E402
from live_recorder.i18n import localize, use_language  # noqa: E402
from live_recorder.live_view import LiveViewError, LiveViewManager, LiveViewTiming  # noqa: E402
from live_recorder.resolver import DisabledSiteResolver, ResolvedRoom, ResolverTiming, ResolveError, RoomResolver  # noqa: E402
from live_recorder.rooms import Room, RoomStore, parse_input  # noqa: E402
from live_recorder.sites import SITE_TANGO  # noqa: E402
from live_recorder.streaming.monitor import (  # noqa: E402
    HOLD_DISK, HOLD_PAUSE, HOLD_TEXTS, STATUS_CHECKING, STATUS_CLOSING, STATUS_ERROR, STATUS_FINISHED, STATUS_NO_STREAM, STATUS_OFFLINE,
    STATUS_PRIVATE, STATUS_RECORDING, STATUS_STOPPED, RoomRuntime, status_msg,
)
from live_recorder.streaming.probe import TANGO_DISABLED_TEXT  # noqa: E402
from live_recorder.web.routes import Call  # noqa: E402

CYRILLIC = re.compile("[А-Яа-яЁё]")
OF_OTHER_AREAS: tuple[str, ...] = ()  # keys of the state whose texts are made by files that another area translates (none now)


def english(test: unittest.TestCase, text: object, *words: str) -> str:
    """`text` has no Russian letter and has all of `words`."""
    text = str(text)
    test.assertIsNone(CYRILLIC.search(text), f"Russian in English text: {text!r}")
    for word in words:
        test.assertIn(word, text)
    return text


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


class BackendTests(unittest.TestCase):
    """What the site and the bot read after an action, and what they are refused with."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base, base / "rec")
        self.store = RoomStore(base / "rooms.json")
        self.app = h.application(self.store, self.paths)
        self.exits: list[str] = []
        self.backend = self.app.make_backend(request_exit=self.exits.append)
        for room in (Room("core01", "One"), Room("core02", "Two", enabled=False)):
            self.store.add(room)

    def tearDown(self) -> None:
        h.stop_monitor(self.app.monitor)
        self.tmp.cleanup()

    def refused(self, call, *args) -> ActionError:
        with self.assertRaises(ActionError) as caught:
            call(*args)
        return caught.exception

    def test_a_room_is_added_started_stopped_and_removed_in_english(self) -> None:
        with use_language("en"):
            english(self, self.backend.add_room("core03", "Three"), "Added: Three core03")
            error = self.refused(self.backend.add_room, "core03", "")
            english(self, error, "This room is already in the list")
            self.assertEqual(error.status, HTTPStatus.CONFLICT)
            english(self, self.refused(self.backend.add_room, "!!", ""), "Invalid BIGO ID")
            english(self, self.refused(self.backend.add_room, "https://example.com/x", ""), "A bigo.tv link is needed")
            english(self, self.backend.start_room("core02"), "Monitoring on: Two core02")
            english(self, self.backend.stop_room("core02"), "Monitoring off: Two core02")
            english(self, self.backend.start_room("core02"), "Monitoring on")
            english(self, self.backend.check_room("core01"), "Checking One core01")
            self.backend.stop_room("core01")
            english(self, self.refused(self.backend.check_room, "core01"), "Monitoring is off: press “Start” first")
            english(self, self.backend.remove_room("core03"), "Three core03 removed from the list (the recordings on disk are kept)")
            error = self.refused(self.backend.start_room, "nonexistent")
            english(self, error, "There is no such room in the list")
            self.assertEqual(error.status, HTTPStatus.NOT_FOUND)
            english(self, self.refused(self.backend.remove_room, "nonexistent"), "no such room")

    def test_several_rooms_at_once_say_what_was_added_what_was_there_and_what_failed(self) -> None:
        with use_language("en"):
            english(self, self.backend.add_room("alpha1, alpha2", ""), "Rooms added: 2")
            english(self, self.refused(self.backend.add_room, "alpha1 alpha2", ""), "All these rooms are already in the list")
            english(self, self.backend.add_room("alpha1 alpha3", ""), "Rooms added: 1. Already in the list: 1")
            english(self, self.backend.add_room("alpha4 !! ??", ""), "Rooms added: 1. Not added: !!: Invalid BIGO ID; ??: Invalid BIGO ID")
            english(self, self.refused(self.backend.add_room, "!! ?? @@", ""), "Invalid BIGO ID")
            error = self.refused(self.backend.add_room, "!! ?? @@ ## $$ %%", "")
            english(self, error, "… (3 more)")
            english(self, self.refused(self.backend.add_room, " ".join(f"mass{n:03d}" for n in range(101)), ""), "You can add at most 100 rooms at a time")
            english(self, self.backend.import_folders(), "No new rooms in the recordings folder")

    def test_the_bulk_actions_the_favorites_and_the_pause_in_english(self) -> None:
        with use_language("en"):
            english(self, self.backend.bulk("start"), "Monitoring on: 1 room(s)")
            english(self, self.backend.bulk("stop"), "Monitoring off: 2 room(s)")
            english(self, self.refused(self.backend.bulk, "dance"), "Unknown action")
            english(self, self.refused(self.backend.bulk, "start", "core01"), "The list of rooms is invalid")
            english(self, self.refused(self.backend.favorites_monitor, "only"), "No favorites yet: mark rooms with a star")
            english(self, self.refused(self.backend.favorites_monitor, "dance"), "Unknown action")
            english(self, self.backend.set_favorite(["core01"], True), "One core01: in favorites")
            english(self, self.backend.set_favorite(["core01"], False), "One core01: removed from favorites")
            english(self, self.backend.set_favorite(["core01", "core02"], True), "Added to favorites: 2")
            english(self, self.backend.set_favorite(["core01", "core02"], True), "No changes: the stars are already set")
            english(self, self.backend.set_favorite(["core01", "core02"], False), "Removed from favorites: 2")
            english(self, self.refused(self.backend.set_favorite, [], True), "No rooms given")
            english(self, self.refused(self.backend.set_favorite, ["core01"], "yes"), "add to favorites or to remove")
            english(self, self.refused(self.backend.set_favorite, ["nonexistent"], True), "no such room")
            self.backend.set_favorite(["core01"], True)
            english(self, self.backend.favorites_monitor("only"), "Done: favorites turned on: 1")
            english(self, self.backend.favorites_monitor("only"), "Nothing needed changing")
            self.backend.bulk("start")
            english(self, self.backend.favorites_monitor("others_off"), "Done: others turned off: 1")
            english(self, self.refused(self.backend.set_recording_paused, "yes"), "pause or to resume")
            english(self, self.backend.set_recording_paused(True), "Recording paused: recordings in progress are being closed")
            english(self, self.backend.set_recording_paused(True), "Recording is already paused")
            english(self, self.backend.set_recording_paused(False), "Recording is resuming")
            english(self, self.backend.set_recording_paused(False), "Recording was not paused")
            english(self, self.backend.send_backlog(), "Added to the upload queue: 0")

    def test_the_exit_and_the_refusals_during_it_in_english(self) -> None:
        with use_language("en"):
            english(self, self.refused(self.backend.exit_program, "dance"), "Unknown action")
            english(self, self.backend.exit_program("stop"), "The program is stopping…")
            english(self, self.backend.exit_program("restart"), "The program is restarting…")
            self.assertEqual(self.exits, ["stop", "restart"])
            self.backend.begin_shutdown()
            english(self, self.backend.exit_program("stop"), "The program is already shutting down")
            error = self.refused(self.backend.add_room, "core09", "")
            english(self, error, "The program is shutting down: changes are not being accepted")
            self.assertEqual(error.status, HTTPStatus.SERVICE_UNAVAILABLE)
            with self.assertRaises(LiveViewError) as caught:
                self.backend.open_stream(Room("core01", "One"))
            english(self, caught.exception, "The program is shutting down")

    def test_the_same_answers_in_russian_are_what_the_program_said_before(self) -> None:
        self.assertEqual(self.backend.add_room("core03", "Three"), "Добавлено: Three core03")
        self.assertEqual(str(self.refused(self.backend.add_room, "core03", "")), "Эта комната уже есть в списке")
        self.assertEqual(self.backend.add_room("alpha1 alpha2 alpha1", ""), "Добавлено комнат: 2")
        self.assertEqual(self.backend.add_room("alpha3 alpha1 !!", ""), "Добавлено комнат: 1. Уже были в списке: 1. Не добавлены: !!: Некорректный BIGO ID")
        self.assertEqual(self.backend.bulk("stop"), "Мониторинг выключен: комнат 5")
        self.assertEqual(self.backend.set_favorite(["core01", "core02"], True), "В избранное добавлено: 2")
        self.assertEqual(self.backend.favorites_monitor("only"), "Готово: включено избранных: 2")
        self.assertEqual(self.backend.set_recording_paused(True), "Запись приостановлена: идущие записи закрываются, новые не начнутся")
        self.assertEqual(str(self.refused(self.backend.add_room, "https://example.com/x", "")), "Нужна ссылка на bigo.tv")
        self.assertEqual(str(self.refused(self.backend.start_room, "nonexistent")), "Такой комнаты нет в списке")
        self.assertEqual(self.backend.exit_program("restart"), "Программа перезапускается…")

    def test_the_language_of_the_request_not_the_program_decides(self) -> None:
        with process_language("en"):
            self.assertEqual(self.backend.stop_room("core01"), "Monitoring off: One core01")
            with use_language("ru"):
                self.assertEqual(self.backend.start_room("core01"), "Мониторинг включён: One core01")
            english(self, self.refused(self.backend.start_room, "nonexistent"), "no such room")


class StateTests(unittest.TestCase):
    """/api/state: every kind of room, the events, the holds, in each language."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base, base / "rec")
        self.store = RoomStore(base / "rooms.json")
        self.rooms = {
            "recording": Room("st01", "One"), "closing": Room("st02", "Two"), "no_stream": Room("st03", "Three"),
            "private": Room("st04", "Four"), "checking": Room("st05", "Five"), "offline": Room("st06", "Six"),
            "finished": Room("st07", "Seven"), "error": Room("st08", "Eight"), "held": Room("st09", "Nine"),
            "stopped": Room("st10", "Ten"), "off": Room("st11", "Eleven", enabled=False), "tango": Room("tango-AAAAAAAAAAAAAAAAAAAAAA", "Tg"),
        }
        for room in self.rooms.values():
            self.store.add(room)
        self.app = h.application(self.store, self.paths)
        monitor = self.app.monitor
        statuses = {
            "recording": STATUS_RECORDING, "closing": STATUS_CLOSING, "no_stream": STATUS_NO_STREAM, "private": STATUS_PRIVATE,
            "checking": STATUS_CHECKING, "offline": STATUS_OFFLINE, "finished": STATUS_FINISHED, "stopped": STATUS_STOPPED, "off": STATUS_STOPPED,
            "tango": STATUS_OFFLINE,
        }
        for name, room in self.rooms.items():
            runtime = RoomRuntime()
            if name in statuses:
                runtime.status = status_msg(statuses[name])
            elif name == "error":
                runtime.status = status_msg(STATUS_ERROR, reason="network down")
            monitor.runtimes[room.key] = runtime
        monitor.set_hold(HOLD_DISK, HOLD_TEXTS[HOLD_DISK])
        monitor.set_hold(HOLD_PAUSE, HOLD_TEXTS[HOLD_PAUSE])
        monitor.runtimes[self.rooms["held"].key].status = monitor._hold_status(self.rooms["held"].key)
        monitor.add_event("Gold", status_msg(STATUS_RECORDING))
        monitor.add_event("Gold", status_msg(STATUS_ERROR, reason="boom"))
        monitor.add_event("Gold", status_msg(STATUS_STOPPED))
        self.app.backend.invalidate()

    def tearDown(self) -> None:
        h.stop_monitor(self.app.monitor)
        self.tmp.cleanup()

    def test_the_english_state_has_no_russian_letter_anywhere(self) -> None:
        state = self.app.backend.state("en")
        # (the whole state, but for the parts that the texts of another area make: the status of the Chrome cookies is
        # streaming/auth.py's. When that area is translated, take its name out of this list.)
        dumped = json.dumps({key: value for key, value in state.items() if key not in OF_OTHER_AREAS}, ensure_ascii=False)
        found = sorted(set(re.findall(r"[^\"]*[А-Яа-яЁё][^\"]*", dumped)))
        self.assertEqual(found, [], "Russian in the English state")
        self.assertEqual(len(state["rooms"]), len(self.rooms))
        self.assertEqual([event["text"] for event in state["events"]], ["RECORDING", "error: boom", "stopped"])

    def test_the_russian_state_has_no_english_in_the_statuses_the_program_did_not_have(self) -> None:
        rows = {row["key"]: row for row in self.app.backend.state("ru")["rooms"]}
        for row in rows.values():
            self.assertIsNone(re.search("[A-Za-z]{4}", row["status"].replace("PRIVATE", "").replace("HLS", "").replace("network down", "")), row["status"])
        self.assertEqual(rows[self.rooms["recording"].key]["status"], "ЗАПИСЬ")
        self.assertEqual(rows[self.rooms["held"].key]["status"], "пауза: мало места, вручную")


class SettingsWindowTests(unittest.TestCase):
    """The settings window: the table, the blocked fields, the checks of a value and the loader's notes."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"
        self.write({"language": "en", "bot": {"token": "SECRET-1"}, "disk": {"min_free_gb": 20, "favorites_only_free_gb": 40}})
        self.editor = SettingsEditor(self.path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, document: object) -> None:
        self.path.write_text(json.dumps(document), encoding="utf-8")

    def fields(self, described: dict) -> dict[str, dict]:
        return {field["key"]: field for group in described["groups"] for field in group["fields"]}

    def save_refused(self, changes: object, version: str | None = None) -> SettingsRefused:
        version = version if version is not None else self.editor.describe()["version"]
        with self.assertRaises(SettingsRefused) as caught:
            self.editor.save(version, changes)
        return caught.exception

    def test_the_window_in_english_has_no_russian_letter_but_the_language_choice(self) -> None:
        with use_language("en"):
            described = self.editor.describe()
        titles = [group["title"] for group in described["groups"]]
        self.assertEqual(titles, ["Disk", "Uploading to Telegram", "Dashboard and previews", "Other"])
        fields = self.fields(described)
        for key, field in fields.items():
            if key == "language":
                self.assertIn("Язык", field["label"], "the choice of the language is in both languages on purpose")
                continue
            for part in ("label", "hint", "unit", "blocked"):
                self.assertIsNone(CYRILLIC.search(str(field[part])), (key, part, field[part]))
        self.assertEqual(fields["disk.min_free_gb"]["label"], "Free space reserve")
        self.assertEqual((fields["disk.min_free_gb"]["unit"], fields["telegram.min_file_mb"]["unit"]), ("GB", "MB"))
        self.assertEqual((fields["web.preview_clip_seconds"]["unit"], fields["web.preview_refresh_minutes"]["unit"]), ("s", "min"))
        self.assertIn("Early stage", fields["disk.favorites_only_free_gb"]["hint"])
        self.assertIn("uploading to Telegram is not working", fields["telegram.workers"]["blocked"])
        self.assertIn("config.json is missing", self.blocked_without_a_file())

    def blocked_without_a_file(self) -> str:
        missing = SettingsEditor(Path(self.tmp.name) / "none.json")
        with use_language("en"):
            fields = self.fields(missing.describe())
        self.assertEqual(fields["bot.notify"]["blocked"], "the bot is off or not set up in config.json")
        return fields["telegram.workers"]["blocked"]

    def test_the_window_in_russian_is_what_it_was(self) -> None:
        fields = self.fields(self.editor.describe())
        self.assertEqual(fields["disk.min_free_gb"]["label"], "Резерв свободного места")
        self.assertEqual(fields["disk.min_free_gb"]["unit"], "ГБ")
        self.assertEqual(fields["web.preview_refresh_minutes"]["unit"], "мин")
        self.assertEqual(fields["web.max_previews"]["hint"], "Сколько эфиров показывает стена «Все эфиры» (1–10).")
        self.assertEqual(fields["bot.notify"]["blocked"], "Бот выключен или не настроен в config.json")
        self.assertEqual([group["title"] for group in self.editor.describe()["groups"]], ["Диск", "Отправка в Telegram", "Сайт и превью", "Прочее"])

    def test_every_refusal_of_a_save_in_english(self) -> None:
        with use_language("en"):
            english(self, self.save_refused({}), "No changes to save")
            english(self, self.save_refused({"bot.token": "x"}), "The setting bot.token cannot be changed on the dashboard: edit config.json manually")
            english(self, self.save_refused({"nothing.here": 1}), "Unknown setting: nothing.here")
            english(self, self.save_refused({"disk.min_free_gb": "20"}), "“Free space reserve”: must be a number")
            english(self, self.save_refused({"disk.min_free_gb": True}), "must be a number")
            english(self, self.save_refused({"telegram.workers": 1.5}), "“Files at once”: must be a whole number")
            english(self, self.save_refused({"disk.min_free_gb": float("inf")}), "must be an ordinary finite number")
            english(self, self.save_refused({"disk.min_free_gb": -1}), "“Free space reserve”: the value must be from 0 to 100000")
            english(self, self.save_refused({"disk.resume_margin_gb": 0}), "the value must be greater than 0 and at most 100000")
            english(self, self.save_refused({"web.open_browser": "yes"}), "“Open the dashboard at start”: must be true or false")
            self.assertIn("must be one of the values in the list", str(self.save_refused({"language": "de"})))  # (the label of this field has both languages)
            english(self, self.save_refused({"disk.min_free_gb": 30, "disk.favorites_only_free_gb": 25}),
                    "“Threshold for favorites only” (25 GB) must be above the reserve (30 GB) or equal to 0: change both values at once")
            english(self, self.save_refused({"disk.min_free_gb": 0}), "works only while the disk guard is on")
            english(self, self.save_refused({"disk.min_free_gb": 20}), "Nothing to save: the values have not changed")
            english(self, self.save_refused({"telegram.workers": 2}), "“Files at once” cannot be changed now: uploading to Telegram is not working")
            english(self, self.save_refused({"disk.min_free_gb": 30}, version="stale"), "config.json was changed outside the program: refresh the window")
            self.path.write_text("[1, 2]", encoding="utf-8")
            english(self, self.save_refused({"disk.min_free_gb": 30}), "the file must contain an object. Fix the file manually: it cannot be edited on the dashboard")
            self.path.write_text("{nope", encoding="utf-8")
            english(self, self.editor.describe()["problem"], "config.json:")
            self.write({"disk": 5})
            english(self, self.save_refused({"disk.min_free_gb": 30}), "The disk section in config.json must be an object: fix the file manually")

    def test_a_saved_change_answers_in_english_and_logs_in_english(self) -> None:
        self.write({"language": "en", "disk": {"min_free_gb": 20}})
        with use_language("en"), self.assertLogs("live_recorder", level="INFO") as logged:
            answer = self.editor.save(self.editor.describe()["version"], {"disk.min_free_gb": 30})
        english(self, answer["message"], "Settings saved. They take effect after the program restarts.")
        self.assertEqual(logged.records[-1].getMessage(), "Settings saved: disk.min_free_gb 20 → 30")

    def test_the_refusals_in_russian_are_what_they_were(self) -> None:
        self.assertEqual(str(self.save_refused({})), "Нет изменений для сохранения")
        self.assertEqual(str(self.save_refused({"disk.min_free_gb": "20"})), "«Резерв свободного места»: нужно число")
        self.assertEqual(str(self.save_refused({"disk.min_free_gb": -1})), "«Резерв свободного места»: значение должно быть от 0 до 100000")
        self.assertEqual(str(self.save_refused({"disk.resume_margin_gb": 0})), "«Запас для возобновления»: значение должно быть больше 0 и не больше 100000")
        self.assertEqual(str(self.save_refused({"bot.token": "x"})), "Параметр bot.token нельзя менять на сайте: правьте config.json вручную")
        self.assertEqual(str(self.save_refused({"disk.min_free_gb": 30, "disk.favorites_only_free_gb": 25})),
                         "«Порог только для избранных» (25 ГБ) должен быть больше резерва (30 ГБ) или равен 0: измените оба значения сразу")

    def test_the_notes_on_config_json_are_english_in_english_and_for_the_log(self) -> None:
        documents = [
            {"auth": {"chrome_cookies": "yes"}}, {"telegram": 5}, {"telegram": {"enabled": True}}, {"telegram": {"chat_id": 5, "workers": 9}},
            {"telegram": {"chat_id": 5, "upload_limit_bytes": 0}}, {"telegram": {"chat_id": 5, "min_file_mb": -1}},
            {"web": 5}, {"web": {"host": "0.0.0.0", "enabled": "x"}}, {"bot": 5}, {"bot": {"token": "PUT_IT_HERE"}},
            {"bot": {"token": "nope"}}, {"bot": {"token": "123456789:" + "A" * 35, "owner_id": "me"}},
            {"bot": {"token": "123456789:" + "A" * 35, "owner_id": 5, "notify": "no"}},
            {"disk": 5}, {"disk": {"min_free_gb": "x", "resume_margin_gb": 0, "favorites_only_free_gb": True}},
            {"disk": {"min_free_gb": 0, "favorites_only_free_gb": 30}}, {"disk": {"min_free_gb": 30, "favorites_only_free_gb": 20}},
            {"tango": 5}, {"tango": {"enabled": "no"}}, {"language": "fr"},
        ]
        with use_language("en"):
            notes = [note for document in documents for note in AppSettings.from_document(document).notes()]
            notes += AppSettings.from_document({}, problem="config.json: broken", missing=False).notes()
            notes += AppSettings.from_document({}, missing=True).notes()
        self.assertGreaterEqual(len(notes), len(documents))
        for note in notes:
            english(self, note)
        english(self, notes[0], "config.json: auth.chrome_cookies must be true or false (without quotes): this feature is off")
        # in Russian programs the log still gets English
        with process_language("ru"):
            ru_notes = [note for document in documents for note in AppSettings.from_document(document).notes()]
            ru_notes += AppSettings.from_document({}, problem="config.json: broken", missing=False).notes()
            ru_notes += AppSettings.from_document({}, missing=True).notes()
        self.assertEqual(len(ru_notes), len(notes))
        self.assertIsNotNone(CYRILLIC.search(ru_notes[0]))
        for note in ru_notes:
            english(self, localize(note, "en"))
        self.assertEqual(ru_notes[0], "config.json: auth.chrome_cookies должен быть true или false (без кавычек): эта функция выключена")
        self.assertEqual(localize(ru_notes[0], "en"), notes[0])


class CommandLineTests(unittest.TestCase):
    """stop.bat, restart.bat and main.py in a process of their own: the language comes from config.json."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "program"
        shutil.copytree(h.PROJECT / "live_recorder", self.root / "live_recorder", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(h.PROJECT / "main.py", self.root / "main.py")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_python(self, *args: str, config: object = None) -> subprocess.CompletedProcess:
        if config is not None:
            (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        return subprocess.run(
            [sys.executable, *args], cwd=self.root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=h.UTF8_ENV,
        )

    def test_main_says_what_is_wrong_with_the_config_in_the_language_of_the_config(self) -> None:
        for language_, first in (("en", "Error: "), ("ru", "Ошибка: ")):
            started = self.run_python("main.py", config={"language": language_, "output_root": 5})
            self.assertEqual(started.returncode, 1, started.stderr)
            self.assertTrue(started.stderr.startswith(first), started.stderr)
            self.assertIn("output_root", started.stderr)
            self.assertNotIn("Traceback", started.stderr)
            if language_ == "en":
                english(self, started.stderr, 'In config.json the "output_root" setting must be a non-empty string')
                self.assertEqual(started.stdout, "")
        started = self.run_python("main.py", config={"output_root": 5})
        self.assertTrue(started.stderr.startswith("Error: "), "no language: English")

    def test_stop_and_the_usage_line_follow_the_language_of_the_config(self) -> None:
        stopped = self.run_python("-m", "live_recorder.control", "stop", config={"language": "en"})
        self.assertEqual((stopped.returncode, stopped.stdout.strip(), stopped.stderr), (0, "Live Recorder is not running.", ""))
        stopped = self.run_python("-m", "live_recorder.control", "stop", config={"language": "ru"})
        self.assertEqual(stopped.stdout.strip(), "Live Recorder не запущен.")
        usage = self.run_python("-m", "live_recorder.control", "dance", config={"language": "en"})
        self.assertEqual((usage.returncode, usage.stdout.strip()), (2, "Usage: python -m live_recorder.control stop|restart"))
        restarted = self.run_python("-m", "live_recorder.control", "restart", config={"language": "en"})
        self.assertEqual(restarted.stdout.strip(), "Live Recorder is not running: starting it.")

    def test_a_broken_config_file_is_no_trouble_for_the_command_line(self) -> None:
        (self.root / "config.json").write_text("{nope", encoding="utf-8")
        stopped = self.run_python("-m", "live_recorder.control", "stop")
        self.assertEqual(stopped.stdout.strip(), "Live Recorder is not running.")

    def test_the_shutdown_status_line_in_each_language(self) -> None:
        status = {"rooms_left": 2, "rooms_total": 5, "transfers": 1, "name": "a.mp4", "fraction": 0.5, "phase": "closing"}
        with use_language("en"):
            self.assertEqual(
                ControlChannel.describe_status(status),
                "Closing recordings: 2 of 5 left · waiting for uploads: 1 file(s), a.mp4 50% · closing the connection to Telegram",
            )
        self.assertEqual(
            ControlChannel.describe_status(status),
            "Закрываю записи: осталось 2 из 5 · дожидаюсь отправки: 1 файл(ов), a.mp4 50% · закрываю соединение с Telegram",
        )

    def test_the_commands_of_stop_and_restart_say_their_lines_in_english(self) -> None:
        paths = h.paths(Path(self.tmp.name), Path(self.tmp.name) / "rec")
        commands = ControlCommands(InstanceLock(paths), ControlChannel(paths))
        said: list[str] = []
        with use_language("en"):
            commands.stop(said.append)
            commands.restart(said.append)
        self.assertEqual(said, ["Live Recorder is not running.", "Live Recorder is not running: starting it."])


class SmallPartsTests(unittest.TestCase):
    """The inputs of a room, the live views, the routes' own refusals."""

    def test_what_a_wrong_input_answers(self) -> None:
        with use_language("en"):
            for text, words in (
                ("http://example.com/x", "A bigo.tv link is needed"), ("!!", "Invalid BIGO ID"), ("---", "it must contain at least one letter or digit"),
                ("https://tango.me/", "Could not parse the Tango link: use a link like tango.me/stream/… or tango.me/name"),
                ("tango:??", "write the streamer's name after “tango:” (tango:name), or use a tango.me link"),
            ):
                with self.assertRaises(ValueError) as caught:
                    parse_input(text)
                english(self, caught.exception, words)
            with self.assertRaises(ValueError) as caught:
                Room("x1", "n", site="nowhere")
            english(self, caught.exception, "Unknown room site: “nowhere”")
            with self.assertRaises(ValueError) as caught:
                Room("short", "n", site=SITE_TANGO)
            english(self, caught.exception, "Invalid Tango ID: short")
        with self.assertRaises(ValueError) as caught:
            parse_input("tango:??")
        self.assertIn("Не удалось разобрать ввод Tango", str(caught.exception))

    def test_a_broken_rooms_file_is_told_in_the_language_asked_for(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rooms.json"
            path.write_text('[{"id": "!!"}]', encoding="utf-8")
            with use_language("en"), self.assertRaises(RuntimeError) as caught:
                RoomStore(path)
            english(self, caught.exception, "Could not read ", "Invalid BIGO ID")
            with self.assertRaises(RuntimeError) as caught:
                RoomStore(path)
            self.assertIn("Не удалось прочитать", str(caught.exception))
            self.assertTrue(localize(caught.exception.args[0], "en").startswith("Could not read "))

    def test_the_resolver_refuses_in_english(self) -> None:
        with use_language("en"):
            with self.assertRaises(ResolveError) as caught:
                RoomResolver().resolve_one("tango:someone")
            english(self, caught.exception, "Tango is not connected")
            with self.assertRaises(ResolveError) as caught:
                RoomResolver({SITE_TANGO: DisabledSiteResolver(TANGO_DISABLED_TEXT)}).resolve_one("tango:someone")
            english(self, caught.exception, "Tango is off in config.json (tango.enabled)")

            class Slow:
                def resolve(self, candidate, deadline=None):
                    return ResolvedRoom("tango-" + "A" * 21 + candidate.value[-1], candidate.value)

                def release_thread(self):
                    pass

            resolver = RoomResolver({SITE_TANGO: Slow()}, timing=ResolverTiming(tango_at_once=1))
            rooms, problems = resolver.resolve_many(["tango:aa", "tango:bb"])
            self.assertEqual(len(rooms), 1)
            self.assertEqual(problems, ["tango:bb: timed out, try again (at most 1 Tango links at a time)"])
        rooms, problems = resolver.resolve_many(["tango:aa", "tango:bb"])
        self.assertEqual(problems, ["tango:bb: не успели, повторите (за один раз не больше 1 ссылок Tango)"])

    def test_the_live_view_refusals_are_kept_as_said_and_shown_in_the_language_asked_for(self) -> None:
        manager = LiveViewManager(lambda room: (_ for _ in ()).throw(RuntimeError("boom")), LiveViewTiming(max_sessions=0))
        room = Room("view01", "V")
        with use_language("en"):
            with self.assertRaises(LiveViewError) as caught:
                manager.open(room, "dance")
            english(self, caught.exception, "unknown mode")
            with self.assertRaises(LiveViewError) as caught:
                manager.open(room)
            english(self, caught.exception, "Live views already running: 0. Close one of them.")
            self.assertEqual(caught.exception.status, HTTPStatus.TOO_MANY_REQUESTS)
            english(self, manager.last_error(room.key), "Live views already running")
        self.assertEqual(manager.last_error(room.key), "Уже идёт просмотров: 0. Закройте один из них.")
        manager.timing = LiveViewTiming(max_sessions=1)
        with use_language("en"), self.assertLogs("live_recorder", level="ERROR") as logged:
            with self.assertRaises(LiveViewError) as caught:
                manager.open(room)
            english(self, caught.exception, "could not open the stream (RuntimeError)")
        self.assertEqual(logged.records[0].getMessage(), "Live view V view01: could not open the stream")
        self.assertEqual(manager.last_error(room.key), "не удалось открыть поток (RuntimeError)")
        manager.close_all()
        with use_language("en"):
            with self.assertRaises(LiveViewError) as caught:
                manager.open(room)
            english(self, caught.exception, "The program is shutting down")

    def test_the_routes_refuse_a_wrong_field_in_the_language_of_the_request(self) -> None:
        call = Call(None, None, {}, {"name": 5, "flag": "yes"})  # type: ignore[arg-type]
        with use_language("en"):
            with self.assertRaises(ActionError) as caught:
                call.text("name")
            english(self, caught.exception, "The field “name” must be a string")
            with self.assertRaises(ActionError) as caught:
                call.flag("flag")
            english(self, caught.exception, "The field “flag” must be true or false")
        with self.assertRaises(ActionError) as caught:
            call.text("name")
        self.assertEqual(str(caught.exception), "Поле «name» должно быть строкой")

    def test_the_log_of_the_program_is_english_whatever_the_language(self) -> None:
        # (a Russian program: the log of the application still tells what config.json got wrong in English)
        store_path = Path(tempfile.mkdtemp()) / "rooms.json"
        try:
            from live_recorder.app import Application
            from live_recorder.delivery.telegram_credentials import UserbotAccess

            settings = AppSettings.from_document({"bot": {"token": "nope"}, "disk": {"min_free_gb": "x"}})
            with self.assertLogs("live_recorder", level="WARNING") as logged:
                app = Application(h.paths(), settings, RoomStore(store_path), UserbotAccess(None), probe=h.offline_probe())
            lines = [record.getMessage() for record in logged.records]
            self.assertTrue(any(line.startswith("Settings: config.json: the bot token looks wrong") for line in lines), lines)
            for line in lines:
                self.assertIsNone(CYRILLIC.search(line), line)
            h.stop_monitor(app.monitor)
        finally:
            shutil.rmtree(store_path.parent, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
