"""The console (Textual) in two languages: the table of rooms with every kind of status, the summary line, the Telegram panel in every
state, the keys of the footer, the dialogs, the notifications; the width of the console in English and in Russian.

The other suites run the program in Russian (harness.TEST_LANGUAGE) and compare its Russian words: that they pass unchanged is the
proof that the Russian console is what it was. This suite looks at English (the program's language is switched for the length of the
block, `process_language("en")`: the console speaks the language of the program, it has no viewer of its own) and, on samples, at
Russian. The SVG pictures of the console in both languages go to `live_shots_i18n` of the sandbox folder."""
from __future__ import annotations

import asyncio
import contextlib
import io
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as h
from harness import settle

SANDBOX = h.build_sandbox()
OUT = h.WORK / "live_shots_i18n"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.svg"):
    old.unlink()

from rich.cells import cell_len  # noqa: E402
from rich.console import Console  # noqa: E402
from textual.widgets import Static  # noqa: E402

from live_recorder import i18n  # noqa: E402
from live_recorder.core.exit_protocol import SHUTDOWN_TIMEOUT  # noqa: E402
from live_recorder.delivery.views import BacklogSummary, Transfer, UploadView  # noqa: E402
from live_recorder.i18n import joined, tr  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.streaming import monitor as streams  # noqa: E402
from live_recorder.streaming.monitor import RoomRuntime, status_msg  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402
from live_recorder.sizes import size_text  # noqa: E402
from live_recorder.tui.formats import RUSSIAN_KEYS, status_text, telegram_bar  # noqa: E402
from live_recorder.tui.room_table import STATUS_COLUMN_WIDTH, RoomTable  # noqa: E402
from live_recorder.tui.screens import ConfirmScreen, ShutdownScreen  # noqa: E402

CYRILLIC = re.compile("[А-Яа-яЁё]")

# One room for each kind of status (the last one is switched off by hand), and what the status column says of it in each language.
KINDS = (
    "recording", "closing", "nostream", "private", "offline", "checking", "starting", "error", "held", "finished", "stopped",
    "notstarted", "off",
)
CELLS = {
    "en": {
        "recording": "●  RECORDING", "closing": "…  closing recording", "nostream": "●  ONLINE · NO HLS", "private": "●  PRIVATE",
        "offline": "○  offline", "checking": "·  checking…", "starting": "·  starting", "finished": "·  broadcast ended",
        "stopped": "·  stopped", "notstarted": "·  not started", "off": "■  switched off",
        "error": "!  error: the site answered with an error", "held": "·  paused: low disk space, manually",
    },
    "ru": {
        "recording": "●  ЗАПИСЬ", "closing": "…  закрываю запись", "nostream": "●  ОНЛАЙН · HLS НЕДОСТУПЕН", "private": "●  PRIVATE",
        "offline": "○  оффлайн", "checking": "·  проверка…", "starting": "·  запуск", "finished": "·  эфир завершён",
        "stopped": "·  остановлена", "notstarted": "·  не запущена", "off": "■  выключен",
        "error": "!  ошибка: the site answered with an error", "held": "·  пауза: мало места, вручную",
    },
}
FIXED_CELLS = tuple(kind for kind in KINDS if kind not in ("error", "held"))  # (these two are cut with "…" when they are too long)


def status_of(kind: str):
    return {
        "recording": lambda: status_msg(streams.STATUS_RECORDING),
        "closing": lambda: status_msg(streams.STATUS_CLOSING),
        "nostream": lambda: status_msg(streams.STATUS_NO_STREAM),
        "private": lambda: status_msg(streams.STATUS_PRIVATE),
        "offline": lambda: status_msg(streams.STATUS_OFFLINE),
        "off": lambda: status_msg(streams.STATUS_OFFLINE),
        "checking": lambda: status_msg(streams.STATUS_CHECKING),
        "starting": lambda: status_msg(streams.STATUS_STARTING),
        "finished": lambda: status_msg(streams.STATUS_FINISHED),
        "stopped": lambda: status_msg(streams.STATUS_STOPPED),
        "notstarted": lambda: status_msg(streams.STATUS_NOT_STARTED),
        "error": lambda: status_msg(streams.STATUS_ERROR, reason="the site answered with an error"),
        "held": lambda: status_msg(streams.STATUS_HELD, reasons=joined(tr("low disk space"), tr("manually"))),
    }[kind]()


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


def screen_text(app) -> str:
    """The screen as plain text, line by line (what `export_screenshot` draws, without the colours)."""
    width, height = app.size
    console = Console(
        width=width, height=height, file=io.StringIO(), force_terminal=True, color_system=None, record=True, legacy_windows=False, safe_box=False,
    )
    console.print(app.screen._compositor.render_update(full=True, screen_stack=app._background_screens))
    return console.export_text()


def toolbar_text(app, text: str) -> str:
    """The rows of the buttons of the toolbar."""
    return "\n".join(text.splitlines()[app.query_one("#toolbar").region.y:][:3])


def widget_text(app, selector: str) -> str:
    return str(app.screen.query_one(selector, Static).render())


FULL_VIEW = UploadView(
    state="ready", account="Test User (@tester)", premium=True, group="Recordings", pending=3, uploading=1, uploaded=17, uncertain=2,
    failed=1, cut_off=4, backlog=5, delete_mode=True, deleted=9,
    transfers=(Transfer("part001.mp4", 40_000_000, 100_000_000, "up", 2_500_000), Transfer("part002.mp4", 1, 2, "up", 0)),
)


@contextlib.asynccontextmanager
async def console(language: str, width: int = 140, height: int = 40, view: UploadView = FULL_VIEW):
    """The console under test: thirteen rooms with every kind of status, the Telegram panel with a view that is given, no network.
    Yields (app, pilot, application, notes); `notes` are the notifications the console would show."""
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        store = RoomStore(base / "rooms.json")
        statuses: dict[str, object] = {}
        for number, kind in enumerate(KINDS):
            room = Room(f"room{number:02d}", f"Streamer {number}", enabled=kind != "off")
            store.add(room)
            statuses[room.key] = kind
        application = h.application(store, h.paths(base))  # (the application sets the language of its settings: pinned to Russian)
        application.monitor.status_for = lambda room: status_of(statuses[room.key])  # type: ignore[method-assign]
        application.uploads.view = lambda: view  # type: ignore[method-assign]
        if language == "en":
            # That line is the core's (streaming/auth.py), translated with it; this suite is about the console.
            application.cookies.status = lambda: "○ Chrome cookies are off"  # type: ignore[method-assign]
        notes: list[tuple[str, dict]] = []
        try:
            with process_language("en") if language == "en" else contextlib.nullcontext():
                app = LiveRecorderApp(application)
                app.notify = lambda message, **kw: notes.append((str(message), kw))  # type: ignore[method-assign]
                async with app.run_test(size=(width, height)) as pilot:
                    await settle(pilot, 0.8)
                    yield app, pilot, application, notes
        finally:
            h.stop_monitor(application.monitor)


def shot(app, name: str) -> None:
    (OUT / f"{name}.svg").write_text(app.export_screenshot(title=name), encoding="utf-8")


class CellTests(unittest.TestCase):
    """The cells of the status column and the sizes: pure functions."""

    def test_every_status_is_in_english_and_the_fixed_ones_fit_the_column(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            store = RoomStore(base / "rooms.json")
            application = h.application(store, h.paths(base))
            with process_language("en"):
                for kind in KINDS[:-1]:  # (the last kind is a room that is switched off: below)
                    cell = status_text(status_of(kind))
                    self.assertTrue(cell.plain.startswith(CELLS["en"][kind]), (kind, cell.plain))
                    self.assertIsNone(CYRILLIC.search(cell.plain), (kind, cell.plain))
                    if kind in FIXED_CELLS:
                        self.assertEqual(cell.plain, CELLS["en"][kind], kind)
                        self.assertLessEqual(cell_len(cell.plain), STATUS_COLUMN_WIDTH, (kind, cell.plain))
                # the cell of a room that is switched off (a Table method; it needs only the monitor of the table)
                table = types.SimpleNamespace(monitor=application.monitor)
                parked = Room("parked1", "Parked", enabled=False)
                store.add(parked)
                runtime = RoomRuntime()
                runtime.status = status_of("offline")
                application.monitor.runtimes[parked.key] = runtime
                cell = RoomTable._row_cells(table, parked)[0]
                self.assertEqual(cell.plain, CELLS["en"]["off"], "a room that is switched off stays so, even when its last check says something else")
                self.assertLessEqual(cell_len(cell.plain), STATUS_COLUMN_WIDTH)
            h.stop_monitor(application.monitor)

    def test_every_status_in_russian_is_what_it_was(self) -> None:
        for kind in KINDS[:-1]:
            plain = status_text(status_of(kind)).plain
            if kind in ("error", "held"):
                self.assertTrue(plain.startswith(CELLS["ru"][kind]), (kind, plain))
            else:
                self.assertEqual(plain, CELLS["ru"][kind], kind)

    def test_sizes_have_their_units_in_the_language_of_the_program(self) -> None:
        with process_language("en"):
            self.assertEqual((size_text(1_500_000_000), size_text(5_400_000)), ("1.5 GB", "5 MB"))
        self.assertEqual((size_text(1_500_000_000), size_text(5_400_000)), ("1.5 ГБ", "5 МБ"))

    def test_the_russian_keys_are_not_texts(self) -> None:
        self.assertEqual(set(RUSSIAN_KEYS.values()), {
            "add_room", "check_selected", "import_rooms", "open_recordings", "send_backlog", "request_quit", "open_stream",
            "start_room", "stop_room", "open_site", "toggle_pause",
        })
        self.assertEqual(len(RUSSIAN_KEYS), 11)


READY = "ready"
TELEGRAM = (  # (the view, the class, English, Russian)
    (UploadView(state="disabled", note="off in config"), "warn",
     "Telegram: upload is off · off in config. Recordings pile up on disk.",
     "Telegram: отправка выключена · off in config. Записи копятся на диске."),
    (UploadView(state="disabled"), "warn", "Telegram: upload is off. Recordings pile up on disk.",
     "Telegram: отправка выключена. Записи копятся на диске."),
    (UploadView(state="not_configured", note="no api_id"), "bad", "Telegram × not configured: no api_id. Recordings pile up on disk.",
     "Telegram × не настроен: no api_id. Записи копятся на диске."),
    (UploadView(state="not_configured"), "bad", "Telegram × not configured. Recordings pile up on disk.",
     "Telegram × не настроен. Записи копятся на диске."),
    (UploadView(state="unauthorized"), "bad",
     "Telegram × not signed in to the account. Restart the program and sign in with the QR code.",
     "Telegram × нет входа в аккаунт. Перезапустите программу и войдите по QR-коду."),
    (UploadView(state="error", note="boom"), "bad", "Telegram × boom", "Telegram × boom"),
    (UploadView(state="starting"), "warn", "Telegram … connecting", "Telegram … подключаюсь"),
    (UploadView(state="offline", note="timeout"), "warn", "Telegram … no connection, reconnecting… timeout",
     "Telegram … нет связи, переподключаюсь… timeout"),
    (UploadView(state="offline"), "warn", "Telegram … no connection, reconnecting…", "Telegram … нет связи, переподключаюсь…"),
    (UploadView(state="stopped"), "warn", "Telegram: stopped", "Telegram: остановлен"),
    (UploadView(state=READY, account="Acc", pending=1, uploading=1, uploaded=2), "ok",
     "[b]Telegram[/b] ● Acc\nto upload 2   uploaded 2", "[b]Telegram[/b] ● Acc\nк отправке 2   отправлено 2"),
    (FULL_VIEW, "ok",
     "[b]Telegram[/b] ● Test User (@tester) (Premium) → “Recordings”  [#ffb454]· files are deleted from disk after upload[/]\n"
     "to upload 4   uploaded 17   deleted from disk 9   [#ffb454]unconfirmed 2[/]   [#ff6b6b]errors 1[/]   [dim]cut off 4[/dim]   "
     "[#6cc8ff]backlog 5 (U)[/]\n"
     "[b]Uploading[/b] part001.mp4 █████░░░░░░░ 40% 2.5 MB/s  [dim]+ 1 more[/dim]",
     "[b]Telegram[/b] ● Test User (@tester) (Premium) → «Recordings»  [#ffb454]· после отправки файлы удаляются с диска[/]\n"
     "к отправке 4   отправлено 17   удалено с диска 9   [#ffb454]не подтверждено 2[/]   [#ff6b6b]ошибок 1[/]   [dim]оборвано 4[/dim]   "
     "[#6cc8ff]накоплено 5 (U)[/]\n"
     "[b]Отправка[/b] part001.mp4 █████░░░░░░░ 40% 2.5 МБ/с  [dim]+ ещё 1[/dim]"),
    (UploadView(state=READY, account="Acc", uncertain=1, transfers=(Transfer("a.mp4", 1, 4, "up", 3_000_000),)), "ok",
     "[b]Telegram[/b] ● Acc\nto upload 0   uploaded 0   [#ffb454]unconfirmed 1[/]\n[b]Uploading[/b] a.mp4 ███░░░░░░░░░ 25% 3.0 MB/s",
     "[b]Telegram[/b] ● Acc\nк отправке 0   отправлено 0   [#ffb454]не подтверждено 1[/]\n[b]Отправка[/b] a.mp4 ███░░░░░░░░░ 25% 3.0 МБ/с"),
)


class TelegramPanelTests(unittest.TestCase):
    def test_the_panel_in_every_state_in_english(self) -> None:
        with process_language("en"):
            for view, level, english, _russian in TELEGRAM:
                self.assertEqual(telegram_bar(view), (level, english), view.state)
                self.assertIsNone(CYRILLIC.search(english), english)

    def test_the_panel_in_every_state_in_russian_is_what_it_was(self) -> None:
        for view, level, _english, russian in TELEGRAM:
            self.assertEqual(telegram_bar(view), (level, russian), view.state)


class ConsoleScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_main_screen_in_english_at_both_widths(self) -> None:
        for width in (100, 140):
            async with console("en", width) as (app, _pilot, _application, _notes):
                text = screen_text(app)
                self.assertIsNone(CYRILLIC.search(text), (width, CYRILLIC.search(text)))
                self.assertEqual(app.sub_title, "automatic broadcast recording")
                self.assertIn("Broadcasts are found and recorded automatically", text)
                self.assertIn("Recording 2   Online 4   Rooms 13   Off 1", text)
                self.assertEqual([column.label.plain for column in app.table.columns.values()], ["STATUS", "ROOM", "ID", "UPDATED"])
                for header in ("STATUS", "ROOM", "ID", "UPDATED"):
                    self.assertIn(header, text)
                for kind in FIXED_CELLS:  # not cut, in the full words
                    self.assertIn(CELLS["en"][kind], text, (width, kind))
                self.assertIn("!  error: the site answer…", text)  # the long ones end with an ellipsis
                self.assertIn("·  paused: low disk space…", text)
                # no empty columns: every row has its name, its id and a time (or a dash for a room that is off)
                for number in range(len(KINDS)):
                    row = next(line for line in text.splitlines() if f"room{number:02d}" in line)
                    self.assertIn(f"Streamer {number}", row)
                    self.assertRegex(row, r"\d\d:\d\d:\d\d|—")
                bar = widget_text(app, "#telegram-status").replace("\n", " ")
                for words in ("Telegram ● Test User (@tester) (Premium) → “Recordings”", "files are deleted from disk after upload",
                              "to upload 4", "uploaded 17", "deleted from disk 9", "unconfirmed 2", "errors 1", "cut off 4",
                              "backlog 5 (U)", "Uploading part001.mp4", "40%", "2.5 MB/s", "+ 1 more"):
                    self.assertIn(words, bar)
                if width == 140:
                    shot(app, "en_console_140")
                    toolbar = toolbar_text(app, text)
                    for label in ("Add", "Start", "Stop", "Browser", "Check", "Recordings", "Import", "Backlog", "Remove"):
                        self.assertIn(label, toolbar)
                    footer = text.splitlines()[app.size.height - 1]
                    for label in ("Add", "Start", "Stop", "Browser", "Dashboard", "Check", "Remove", "Import", "Recordings", "Backlog",
                                  "Pause rec.", "Quit"):
                        self.assertIn(label, footer)
                    telegram = [line for line in text.splitlines() if "Telegram ●" in line]
                    self.assertEqual(len(telegram), 1)
                    self.assertIn("after upload", telegram[0], "the first line of the panel is not wrapped at 140")
                else:
                    shot(app, "en_console_100")

    async def test_the_main_screen_in_russian_is_what_it_was(self) -> None:
        for width in (100, 140):
            async with console("ru", width) as (app, _pilot, _application, _notes):
                text = screen_text(app)
                self.assertEqual(app.sub_title, "автоматическая запись эфиров")
                self.assertIn("Эфиры находятся и записываются автоматически", text)
                self.assertIn("2  запись   4  онлайн   13  комнат   1  выкл", text)
                self.assertEqual([column.label.plain for column in app.table.columns.values()], ["СТАТУС", "КОМНАТА", "ID", "ОБНОВЛЕНО"])
                for header in ("СТАТУС", "КОМНАТА", "ID", "ОБНОВЛЕНО"):
                    self.assertIn(header, text)
                for kind in FIXED_CELLS:
                    self.assertIn(CELLS["ru"][kind], text, (width, kind))
                self.assertIn("!  ошибка: the site answe…", text)
                bar = widget_text(app, "#telegram-status")
                self.assertIn("накоплено 5 (U)", bar.replace("\n", " "))
                self.assertIn("Отправка part001.mp4", bar)
                if width == 140:
                    shot(app, "ru_console_140")
                    toolbar = toolbar_text(app, text)
                    for label in ("Добавить", "Старт", "Стоп", "Браузер", "Проверить", "Записи", "Импорт", "Накопленное", "Удалить"):
                        self.assertIn(label, toolbar)
                    footer = text.splitlines()[app.size.height - 1]
                    for label in ("Добавить", "Старт", "Стоп", "Браузер", "Сайт", "Проверить", "Удалить", "Импорт", "Записи",
                                  "Накопленное", "Пауза", "Выход"):
                        self.assertIn(label, footer)
                else:
                    shot(app, "ru_console_100")

    async def test_english_is_never_cut_worse_than_russian_was(self) -> None:
        english_toolbar = ("Add", "Start", "Stop", "Browser", "Check", "Recordings", "Import", "Backlog", "Remove")
        russian_toolbar = ("Добавить", "Старт", "Стоп", "Браузер", "Проверить", "Записи", "Импорт", "Накопленное", "Удалить")
        english_footer = ("Add", "Start", "Stop", "Browser", "Dashboard", "Check", "Remove", "Import", "Recordings", "Backlog", "Pause rec.", "Quit")
        russian_footer = ("Добавить", "Старт", "Стоп", "Браузер", "Сайт", "Проверить", "Удалить", "Импорт", "Записи", "Накопленное", "Пауза", "Выход")
        for width in (100, 140):
            seen = {}
            for language, toolbar_labels, footer_labels in (("en", english_toolbar, english_footer), ("ru", russian_toolbar, russian_footer)):
                async with console(language, width) as (app, _pilot, _application, _notes):
                    lines = screen_text(app).splitlines()
                    toolbar, footer = "\n".join(lines[app.query_one("#toolbar").region.y:][:3]), lines[app.size.height - 1]
                    seen[language] = (sum(label in toolbar for label in toolbar_labels), sum(label in footer for label in footer_labels))
            self.assertGreaterEqual(seen["en"][0], seen["ru"][0], (width, "buttons", seen))
            self.assertGreaterEqual(seen["en"][1], seen["ru"][1], (width, "keys of the footer", seen))
            if width == 140:
                self.assertEqual((seen["en"], seen["ru"]), ((9, 12), (9, 12)), "at 140 every button and every key shows in both languages")

    async def test_the_keys_of_the_footer_are_translated_whenever_the_module_was_imported(self) -> None:
        # The class is built when main.py imports it, before the language of config.json is applied; here that was done under Russian
        # (the suites pin it). The class holds English words, and every console translates its own copy of them.
        by_key = {binding.key: binding.description for binding in LiveRecorderApp.BINDINGS}
        self.assertEqual(by_key["a"], "Add")
        self.assertEqual(by_key["q"], "Quit")
        async with console("en") as (app, _pilot, _application, _notes):
            self.assertEqual({key: item.binding.description for key, item in app.active_bindings.items() if item.binding.show}, {
                "a": "Add", "s": "Start", "x": "Stop", "b": "Browser", "w": "Dashboard", "r": "Check", "delete": "Remove", "i": "Import",
                "o": "Recordings", "u": "Backlog", "p": "Pause rec.", "q": "Quit",
            })
            await app.push_screen(ConfirmScreen("t", "m"))
            self.assertEqual(app.screen.confirm_label, "Confirm")
            self.assertEqual({item.binding.description for key, item in app.active_bindings.items() if key == "escape"}, {"Cancel"})
        by_key_after = {binding.key: binding.description for binding in LiveRecorderApp.BINDINGS}
        self.assertEqual(by_key_after, by_key, "translating an instance does not touch the class")
        async with console("ru") as (app, _pilot, _application, _notes):
            self.assertEqual({key: item.binding.description for key, item in app.active_bindings.items() if item.binding.show}, {
                "a": "Добавить", "s": "Старт", "x": "Стоп", "b": "Браузер", "w": "Сайт", "r": "Проверить", "delete": "Удалить",
                "i": "Импорт", "o": "Записи", "u": "Накопленное", "p": "Пауза", "q": "Выход",
            })
            await app.push_screen(ConfirmScreen("т", "с"))
            self.assertEqual(app.screen.confirm_label, "Подтвердить")

    async def test_the_dialogs_in_english(self) -> None:
        async with console("en") as (app, pilot, application, _notes):
            # adding a room
            await pilot.press("a")
            await settle(pilot, 0.4)
            text = screen_text(app)
            self.assertIsNone(CYRILLIC.search(text))
            for words in ("Add room", "bigo.tv / tango.me link or ID", "https://www.bigo.tv/…  or  tango.me/name", "Folder name · optional",
                          "For example, Bravo", "Cancel", "Add"):
                self.assertIn(words, text)
            shot(app, "en_add_room")
            await pilot.press("escape")
            await settle(pilot, 0.3)

            # removing a room
            app.table.move_cursor(row=0)
            await pilot.press("delete")
            await settle(pilot, 0.4)
            text = screen_text(app)
            self.assertIsNone(CYRILLIC.search(text))
            self.assertEqual(app.screen.title_text, "Remove room?")
            self.assertIn("Recorded videos stay on disk.", widget_text(app, "#confirm-message"))
            self.assertEqual((app.screen.confirm_label, "Cancel" in text), ("Remove", True))
            await pilot.press("escape")
            await settle(pilot, 0.3)

            # stopping a recording (the cursor is on the room that records)
            row = app.table.get_row_index("room00")
            app.table.move_cursor(row=row)
            await pilot.press("x")
            await settle(pilot, 0.4)
            text = screen_text(app)
            self.assertIsNone(CYRILLIC.search(text))
            self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Stop recording?", "Stop recording"))
            message = widget_text(app, "#confirm-message").replace("\n", " ")
            self.assertIn("Recording is in progress. The current part will be closed properly and uploaded to Telegram as usual.", message)
            self.assertIn("Until you press “Start”, this room will not be recorded.", message)
            shot(app, "en_stop_recording")
            await pilot.press("escape")
            await settle(pilot, 0.3)

            # pausing
            await pilot.press("p")
            await settle(pilot, 0.4)
            self.assertIsNone(CYRILLIC.search(screen_text(app)))
            self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Pause recording?", "Pause recording"))
            self.assertIn("Recording now: 1.", widget_text(app, "#confirm-message"))
            self.assertIn("uploading to Telegram continues", widget_text(app, "#confirm-message").replace("\n", " "))
            await pilot.press("escape")
            await settle(pilot, 0.3)

            # quitting
            await pilot.press("q")
            await settle(pilot, 0.4)
            self.assertIsNone(CYRILLIC.search(screen_text(app)))
            self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Quit Live Recorder?", "Shut down"))
            message = widget_text(app, "#confirm-message").replace("\n", " ")
            self.assertIn(f"Recording now: 1. The files will be closed properly — usually within a few seconds, at most "
                          f"{SHUTDOWN_TIMEOUT} s", message)
            shot(app, "en_quit")
            await pilot.press("escape")
            await settle(pilot, 0.3)

            # the backlog
            for erase in (False, True):
                summary = BacklogSummary(("a.mp4", "b.mp4"), 2_500_000_000, ("c.mp4",), 40_000_000)
                dialog = type(app.backlog)(app, types.SimpleNamespace(active=True, settings=types.SimpleNamespace(delete_after_upload=erase)))
                dialog._show(summary)
                await settle(pilot, 0.4)
                self.assertIsNone(CYRILLIC.search(screen_text(app)))
                self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Upload the backlog?", "Upload"))
                message = widget_text(app, "#confirm-message").replace("\n", " ")
                self.assertIn("Recordings closed more than an hour before the first upload started: 2, 2.5 GB.", message)
                self.assertIn("Upload failed after all attempts: 1, 40 MB.", message)
                self.assertIn("They will be uploaded to Telegram after the fresh recordings.", message)
                self.assertIn("Each file will be permanently deleted from disk once its upload is confirmed (not to the recycle bin)."
                              if erase else "The files stay on disk.", message)
                if erase:
                    shot(app, "en_backlog")
                await pilot.press("escape")
                await settle(pilot, 0.3)

            # the exit: rooms are being closed, an upload is running
            application.monitor.active = lambda: [  # type: ignore[method-assign]
                ("Streamer 0 room00", status_msg(streams.STATUS_CLOSING)), ("Streamer 1 room01", status_msg(streams.STATUS_RECORDING)),
            ]
            await app.push_screen(ShutdownScreen(application.monitor, application.uploads, application.channel, lambda: None))
            await settle(pilot, 0.6)
            text = screen_text(app)
            self.assertIsNone(CYRILLIC.search(text))
            self.assertIn("Shutting down…", text)
            hint = " ".join(widget_text(app, "#shutdown-hint").split())
            self.assertIn("Waiting for ffmpeg to close the current MP4 files properly. This usually takes a few seconds.", hint)
            self.assertIn("Do not close the window. Pressing Q or Ctrl+C again stops waiting for the upload to Telegram.", hint)
            progress = widget_text(app, "#shutdown-progress")
            self.assertRegex(progress, r"^Rooms closed: 0 of 2 · waiting for the upload: 2 file\(s\)  ·  \d+ s elapsed$")
            rooms = widget_text(app, "#shutdown-rooms")
            self.assertIn("Streamer 0 room00 — closing the recording…", rooms)
            self.assertIn("Streamer 1 room01 — RECORDING", rooms)
            self.assertRegex(rooms, r"part001\.mp4 — 40% \(40 of 100 MB\) · up to \d+ s")
            self.assertEqual(str(app.screen.query_one("#skip-uploads").label), "Stop waiting for uploads")
            shot(app, "en_shutdown")

    async def test_the_dialogs_in_russian_are_what_they_were(self) -> None:
        async with console("ru") as (app, pilot, application, _notes):
            await pilot.press("a")
            await settle(pilot, 0.4)
            text = screen_text(app)
            for words in ("Добавить комнату", "Ссылка bigo.tv / tango.me или ID", "https://www.bigo.tv/…  или  tango.me/имя",
                          "Имя для папки · необязательно", "Например, Bravo", "Отмена", "Добавить"):
                self.assertIn(words, text)
            shot(app, "ru_add_room")
            await pilot.press("escape")
            await settle(pilot, 0.3)

            app.table.move_cursor(row=app.table.get_row_index("room00"))
            await pilot.press("x")
            await settle(pilot, 0.4)
            self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Остановить запись?", "Остановить"))
            message = widget_text(app, "#confirm-message").replace("\n", " ")
            self.assertIn("Идёт запись. Текущая часть будет корректно закрыта и уйдёт в Telegram как обычно.", message)
            self.assertIn("Пока вы не нажмёте «Старт», эта комната записываться не будет.", message)
            await pilot.press("escape")
            await settle(pilot, 0.3)

            await pilot.press("p")
            await settle(pilot, 0.4)
            self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Приостановить запись?", "Приостановить"))
            self.assertIn("Сейчас идёт запись: 1.", widget_text(app, "#confirm-message"))
            await pilot.press("escape")
            await settle(pilot, 0.3)

            await pilot.press("q")
            await settle(pilot, 0.4)
            self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Завершить Live Recorder?", "Завершить"))
            self.assertIn(f"не дольше {SHUTDOWN_TIMEOUT} с; прогресс покажу на экране.", widget_text(app, "#confirm-message").replace("\n", " "))
            await pilot.press("escape")
            await settle(pilot, 0.3)

            summary = BacklogSummary(("a.mp4", "b.mp4"), 2_500_000_000, ("c.mp4",), 40_000_000)
            type(app.backlog)(app, types.SimpleNamespace(active=True, settings=types.SimpleNamespace(delete_after_upload=True)))._show(summary)
            await settle(pilot, 0.4)
            self.assertEqual((app.screen.title_text, app.screen.confirm_label), ("Отправить накопленные записи?", "Отправить"))
            message = widget_text(app, "#confirm-message").replace("\n", " ")
            self.assertIn("Записи, закрытые раньше, чем за час до первого запуска отправки: 2 шт., 2.5 ГБ.", message)
            self.assertIn("Отправка не удалась после всех попыток: 1 шт., 40 МБ.", message)
            self.assertIn("Они уйдут в Telegram после свежих записей. Каждый файл после подтверждённой отправки будет безвозвратно "
                          "удалён с диска (не в корзину).", message)
            await pilot.press("escape")
            await settle(pilot, 0.3)

            application.monitor.active = lambda: [("Streamer 0 room00", status_msg(streams.STATUS_CLOSING))]  # type: ignore[method-assign]
            await app.push_screen(ShutdownScreen(application.monitor, application.uploads, application.channel, lambda: None, restart=True))
            await settle(pilot, 0.6)
            self.assertIn("Перезапуск…", screen_text(app))
            self.assertRegex(widget_text(app, "#shutdown-progress"), r"^Закрыто комнат: 0 из 1 · дожидаюсь отправки: 2 файл\(ов\)  ·  прошло \d+ с$")
            rooms = widget_text(app, "#shutdown-rooms")
            self.assertIn("Streamer 0 room00 — закрываю запись…", rooms)
            self.assertRegex(rooms, r"part001\.mp4 — 40% \(40 из 100 МБ\) · до \d+ с")
            self.assertEqual(str(app.screen.query_one("#skip-uploads").label), "Не ждать отправку")

    async def test_the_notifications_in_english(self) -> None:
        async with console("en") as (app, pilot, application, notes):
            app.table.move_cursor(row=app.table.get_row_index("room12"))  # the room that is switched off
            app.action_check_selected()
            self.assertEqual(notes[-1][0], "Monitoring is off: press “Start” (Streamer 12 room12)")
            self.assertEqual(notes[-1][1].get("severity"), "warning")
            app.action_stop_room()
            self.assertEqual((notes[-1][0], notes[-1][1].get("title")), ("Monitoring is already off: Streamer 12 room12", "Stop"))
            app.action_open_site()
            self.assertEqual(notes[-1][0], "The dashboard is off or not running")
            await asyncio.to_thread(app._report_bot, "@fake_bot is ready", "info")
            await settle(pilot, 0.2)
            self.assertEqual(notes[-1][0], "Telegram bot: @fake_bot is ready")
            app._tango_added("", "It is not found on Tango")
            self.assertEqual((notes[-1][0], notes[-1][1].get("title")), ("It is not found on Tango", "Adding"))
            app.table.move_cursor(row=app.table.get_row_index("room00"))
            opened = []
            import webbrowser

            original = webbrowser.open
            webbrowser.open = lambda url: opened.append(url) or True  # type: ignore[assignment]
            try:
                app.action_open_stream()
            finally:
                webbrowser.open = original
            self.assertEqual((notes[-1][0], notes[-1][1].get("title")), ("Streamer 0 room00 opened in the browser", "Broadcast"))
            webbrowser.open = lambda url: False  # type: ignore[assignment]
            try:
                app.action_open_stream()
            finally:
                webbrowser.open = original
            self.assertTrue(notes[-1][0].startswith("Could not open the browser. Link: "), notes[-1])
            self.assertEqual(opened, [next(room for room in application.store.snapshot() if room.room_id == "room00").url])
            for text, _extra in notes:
                self.assertIsNone(CYRILLIC.search(text), text)

            # the backlog button
            quiet = type(app.backlog)(app, types.SimpleNamespace(active=False))
            quiet.start()
            self.assertEqual(notes[-1][0], "Telegram upload is off or not configured")
            empty = type(app.backlog)(app, types.SimpleNamespace(active=True, settings=None))
            empty._show(BacklogSummary((), 0, (), 0))
            self.assertEqual((notes[-1][0], notes[-1][1].get("title")), ("No backlogged or failed recordings", "Nothing to upload"))

    async def test_the_notifications_in_russian_are_what_they_were(self) -> None:
        async with console("ru") as (app, pilot, _application, notes):
            app.table.move_cursor(row=app.table.get_row_index("room12"))
            app.action_check_selected()
            self.assertEqual(notes[-1][0], "Мониторинг выключен: нажмите «Старт» (Streamer 12 room12)")
            app.action_stop_room()
            self.assertEqual((notes[-1][0], notes[-1][1].get("title")), ("Мониторинг уже выключен: Streamer 12 room12", "Стоп"))
            app.action_open_site()
            self.assertEqual(notes[-1][0], "Сайт управления выключен или не запущен")
            await asyncio.to_thread(app._report_bot, "готов", "info")
            await settle(pilot, 0.2)
            self.assertEqual(notes[-1][0], "Telegram-бот: готов")
            app._tango_added("", "Такого имени в Tango нет")
            self.assertEqual((notes[-1][0], notes[-1][1].get("title")), ("Такого имени в Tango нет", "Добавление"))
            type(app.backlog)(app, types.SimpleNamespace(active=False)).start()
            self.assertEqual(notes[-1][0], "Отправка в Telegram выключена или не настроена")


if __name__ == "__main__":
    unittest.main(verbosity=2)
