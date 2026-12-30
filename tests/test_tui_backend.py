"""The console goes through the Backend (one lock, the state cache, the pictures); the order of its rows is read from
memory only; and the defects of the console that were found on the way (stage F2)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

OLD = Path(__file__).resolve().parent
sys.path.insert(0, str(OLD))
import harness as h
from harness import settle

SANDBOX = h.build_sandbox()
from live_recorder import backend as backend_module  # noqa: E402
from live_recorder.app import Application  # noqa: E402
from live_recorder.core.settings import AppSettings  # noqa: E402
from live_recorder.delivery.telegram_credentials import UserbotAccess  # noqa: E402
from live_recorder.delivery.views import BacklogSummary  # noqa: E402
from live_recorder.live_view import LiveViewError  # noqa: E402
from live_recorder.core import vocabulary  # noqa: E402
from live_recorder.state import classify  # noqa: E402
from live_recorder.tui.room_table import RoomTable  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.streaming.monitor import (  # noqa: E402
    STATUS_CHECKING, STATUS_CLOSING, STATUS_ERROR, STATUS_FINISHED, STATUS_HELD, STATUS_NO_STREAM, STATUS_OFFLINE, STATUS_RECORDING, STATUS_STOPPED,
    RoomRuntime, status_msg,
)
from live_recorder.tui import app as ui_module  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402
from live_recorder.tui.screens import AddRoomScreen, AddTango, ShutdownScreen  # noqa: E402
from stub_site import StubSite, account, streamer  # noqa: E402
from textual.widgets import Input, Label  # noqa: E402


def clean_recordings() -> None:
    for child in list(h.RECORDINGS.iterdir()):
        shutil.rmtree(child, ignore_errors=True)


class CountingLock:
    """Stands in for Backend._ops: counts how many changes of the room list went through it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.entered = 0

    def __enter__(self) -> "CountingLock":
        self._lock.acquire()
        self.entered += 1
        return self

    def __exit__(self, *exc) -> None:
        self._lock.release()


# ---- the order of the rows -----------------------------------------------------------------------------


class RoomOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        clean_recordings()
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        self.store = RoomStore(base / "rooms.json")
        self.application = h.application(self.store, self.paths)
        self.backend = self.application.backend
        self.activity = self.application.activity
        self.sessions: list[Path] = []
        now = time.time()
        # (id, name, enabled, favorite, status, seen on air: (start of the broadcast, last moment) or None)
        rooms = [
            ("rec001", "Rec one", True, True, STATUS_RECORDING, (now - 600, now - 5)),
            ("rec002", "Rec two", True, False, STATUS_RECORDING, None),            # no record of the broadcast: the session's start
            ("clo001", "Closing", True, False, STATUS_CLOSING, (now - 100, now - 5)),
            ("nos001", "Online no stream", True, True, STATUS_NO_STREAM, (now - 300, now - 5)),
            ("chk001", "Checking", True, False, STATUS_CHECKING, (now - 900, now - 5)),
            ("fin001", "Finished", True, False, STATUS_FINISHED, None),
            ("offa01", "Zed off A", True, True, STATUS_OFFLINE, (now - 9000, now - 5000)),
            ("offb01", "Aaa off B", True, False, STATUS_OFFLINE, (now - 400, now - 100)),
            ("nvr001", "Never seen", True, False, STATUS_OFFLINE, None),
            ("noname", "", True, False, STATUS_OFFLINE, None),
            ("par001", "Parked", False, True, STATUS_STOPPED, None),
            ("err001", "Broken", True, False, status_msg(STATUS_ERROR, reason="сеть"), (now - 50000, now - 40000)),
        ]
        for room_id, name, enabled, favorite, status, seen in rooms:
            room = Room(room_id, name, enabled=enabled, favorite=favorite)
            self.store.add(room)
            runtime = RoomRuntime()
            runtime.status = status
            self.application.monitor.runtimes[room.key] = runtime
            if seen is not None:
                self.on_air(room.key, *seen)
        # a running session per recording room: the one of rec002 started the earlier
        for room_id, stamp in (("rec001", "2026.10.19-12.00.00"), ("rec002", "2026.10.19-10.00.00")):
            room = next(item for item in self.store.snapshot() if item.room_id == room_id)
            session = self.paths.room_dir(room) / f"{room.folder_name}-{stamp}"
            session.mkdir(parents=True)
            self.application.registry.add(session)
            self.sessions.append(session)

    def on_air(self, key: str, since: float, last: float) -> None:
        """The activity record of a room that was on air without a break from `since` to `last`."""
        moment = since
        self.activity.note_live(key, moment)
        while moment < last:
            moment = min(last, moment + 150)  # a pause shorter than the gap is the same broadcast
            self.activity.note_live(key, moment)

    def tearDown(self) -> None:
        for session in self.sessions:
            self.application.registry.remove(session)
        self.tmp.cleanup()

    def test_the_order_is_the_order_of_the_state(self) -> None:
        state = self.backend.state()  # looks the history of the rooms up, as the console's worker does
        expected = [row["key"] for row in state["rooms"]]
        kinds = {row["kind"] for row in state["rooms"]}
        self.assertTrue({"recording", "closing", "nostream", "checking", "finished", "offline", "off", "error"} <= kinds, kinds)
        self.assertTrue(any(room.favorite for room in self.store.snapshot()))
        self.assertNotEqual(expected, [room.key for room in self.store.snapshot()], "the test would prove nothing")
        self.assertEqual(self.backend.room_order(), expected)
        self.backend.invalidate()
        self.assertEqual(self.backend.room_order(), [row["key"] for row in self.backend.state()["rooms"]])

    def test_the_order_follows_the_rooms_as_they_change(self) -> None:
        self.backend.state()
        self.application.monitor.runtimes["nvr001"].status = STATUS_RECORDING
        self.on_air("nvr001", time.time() - 1000, time.time() - 5)
        self.backend.invalidate()
        order = self.backend.room_order()
        self.assertEqual(order, [row["key"] for row in self.backend.state()["rooms"]])
        self.assertLess(order.index("nvr001"), order.index("offb01"), "a room that is recorded now goes before the offline ones")

    def test_the_order_touches_neither_the_disk_nor_the_state_lock(self) -> None:
        self.backend.state()

        def forbidden(*args, **kwargs):
            raise AssertionError("the disk was touched")

        def guarded(call):
            with (
                mock.patch.object(Path, "glob", forbidden), mock.patch.object(Path, "rglob", forbidden),
                mock.patch.object(Path, "stat", forbidden), mock.patch.object(Path, "exists", forbidden),
                mock.patch.object(Path, "iterdir", forbidden), mock.patch.object(os, "stat", forbidden),
                mock.patch.object(os, "scandir", forbidden), mock.patch.object(shutil, "disk_usage", forbidden),
            ):
                return call()

        with self.assertRaises(AssertionError):  # the guard does catch what the state does
            self.backend.invalidate()
            guarded(self.backend.state)
        self.assertEqual(guarded(self.backend.room_order), [row["key"] for row in self.backend.state()["rooms"]])

        # and it does not wait for a state that is being built by another thread
        done = threading.Event()
        with self.backend._state_lock:
            threading.Thread(target=lambda: (self.backend.room_order(), done.set()), daemon=True).start()
            self.assertTrue(done.wait(3), "room_order waited for the state lock")


class StateIsBuiltOutsideTheLockTests(unittest.TestCase):
    """A slow part of building the state (the free-space measurement, the folder globs, the history of new rooms) must not freeze
    everything else: `invalidate()` and a second `state()` go on while the first is stuck, and a state that was being built when the
    rooms changed is never kept as the current one."""

    def setUp(self) -> None:
        clean_recordings()
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.store = RoomStore(base / "rooms.json")
        for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha")):
            self.store.add(room)
        self.application = h.application(self.store, h.paths(base))
        self.backend = self.application.backend
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.addCleanup(self.tmp.cleanup)

    def stick_once(self, owner: object, name: str) -> threading.Event:
        """The first call of `owner.name` waits for `self.release`; the later ones are as they were. Set when the first one is stuck."""
        entered, original, first = threading.Event(), getattr(owner, name), []

        def wrapper(*args, **kwargs):
            if not first:
                first.append(True)
                entered.set()
                self.release.wait(10)
            return original(*args, **kwargs)

        setattr(owner, name, wrapper)
        self.addCleanup(lambda: setattr(owner, name, original) if name in vars(owner) else None)
        return entered

    def test_a_stuck_measurement_folder_scan_or_history_lookup_blocks_neither_invalidate_nor_another_state(self) -> None:
        for label, owner, name in (
            ("free space", self.backend.projection, "_disk_usage"),
            ("folders of the running sessions", self.backend.projection, "_recording_info"),
            ("history of the rooms", self.backend.activity, "seed"),
        ):
            with self.subTest(label):
                self.release.clear()
                self.backend.invalidate()
                entered = self.stick_once(owner, name)
                first: list[dict] = []
                stuck = threading.Thread(target=lambda: first.append(self.backend.state("en")), daemon=True)
                stuck.start()
                self.assertTrue(entered.wait(5), "the first state is building")
                finished: list[object] = []
                helper = threading.Thread(
                    target=lambda: (self.backend.invalidate(), finished.append(self.backend.state("en")), finished.append("done")), daemon=True,
                )
                helper.start()
                helper.join(5)
                self.assertFalse(helper.is_alive(), f"invalidate() or a second state() waited for the stuck {label}")
                second = finished[0]
                self.assertEqual([row["key"] for row in second["rooms"]], [row["key"] for row in self.backend.state("en")["rooms"]])
                self.release.set()
                stuck.join(5)
                self.assertFalse(stuck.is_alive())
                # the state that was being built when invalidate() came is not the cached one: the answer is the later build
                self.assertIsNot(self.backend._states["en"][1], first[0], "a state built across an invalidate() was cached")

    def test_the_cache_is_per_language_and_kept_for_the_cache_time(self) -> None:
        english, russian = self.backend.state("en"), self.backend.state("ru")
        self.assertIs(self.backend.state("en"), english)
        self.assertIs(self.backend.state("ru"), russian)
        self.assertIsNot(english, russian)
        self.assertEqual(sorted(self.backend._states), ["en", "ru"])
        self.backend.invalidate()
        self.assertEqual(self.backend._states, {})
        self.assertIsNot(self.backend.state("en"), english)

    def test_free_space_comes_from_the_guards_measurement_and_the_drive_is_asked_only_without_one(self) -> None:
        from live_recorder.streaming.disk_guard import DiskReading

        guard = self.application.disk_guard
        asked: list[object] = []

        def drive(path):
            asked.append(path)
            return types.SimpleNamespace(free=7 * 10**9, total=70 * 10**9)

        with mock.patch.object(shutil, "disk_usage", drive):
            guard.reading = DiskReading(12 * 10**9, 120 * 10**9, time.time())
            self.backend.invalidate()
            self.assertEqual({key: self.backend.state("en")["disk"][key] for key in ("free", "total")}, {"free": 12 * 10**9, "total": 120 * 10**9})
            self.assertEqual(asked, [], "the guard has measured: the drive is not asked again")
            guard.stale = True  # its last measurement failed: the figures are not fresh
            self.backend.invalidate()
            self.backend.projection._disk = (0.0, {})
            self.assertEqual(self.backend.state("en")["disk"]["free"], 7 * 10**9)
            self.assertEqual(len(asked), 1)
            guard.stale, guard.reading = False, None  # the guard is off or has not measured yet: the drive, at most every 5 seconds
            self.backend.invalidate()
            self.backend.projection._disk = (0.0, {})
            self.assertEqual(self.backend.state("en")["disk"]["free"], 7 * 10**9)
            self.backend.invalidate()
            self.backend.state("en")
            self.assertEqual(len(asked), 2, "the cached measurement of the drive was used")


# ---- the console ---------------------------------------------------------------------------------------


class HeldRoomInTheTableTests(unittest.TestCase):
    def test_a_paid_tango_show_says_private_in_the_table_and_the_old_label_is_unchanged(self) -> None:
        from live_recorder.streaming.monitor import STATUS_NO_STREAM, STATUS_PRIVATE
        from live_recorder.tui.formats import status_text

        cell = status_text(STATUS_PRIVATE)
        self.assertEqual((cell.plain, str(cell.style)), ("●  PRIVATE", "bold #ffb454"))
        self.assertEqual(status_text(STATUS_NO_STREAM).plain, "●  ОНЛАЙН · HLS НЕДОСТУПЕН")
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            store = RoomStore(base / "rooms.json")
            application = h.application(store, h.paths(base))
            table = types.SimpleNamespace(monitor=application.monitor)
            room = Room("tango-" + "V" * 22, "Paid")
            store.add(room)
            runtime = RoomRuntime()
            runtime.status = STATUS_PRIVATE
            application.monitor.runtimes[room.key] = runtime
            self.assertEqual(RoomTable._row_cells(table, room)[0].plain, "●  PRIVATE")
            parked = Room("tango-" + "W" * 22, "Parked", enabled=False)
            store.add(parked)
            runtime = RoomRuntime()
            runtime.status = STATUS_PRIVATE
            application.monitor.runtimes[parked.key] = runtime
            self.assertEqual(RoomTable._row_cells(table, parked)[0].plain, "■  выключен", "a room that is switched off stays so")

    def test_a_held_room_shows_why_in_its_own_colour_and_a_switched_off_one_stays_switched_off(self) -> None:
        from live_recorder.tui.formats import status_text

        cell = status_text(status_msg(STATUS_HELD, reasons="мало места, вручную"))
        self.assertEqual(cell.plain, "·  пауза: мало места, вручную")
        self.assertEqual(str(cell.style), "#ffb454")
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            store = RoomStore(base / "rooms.json")
            application = h.application(store, h.paths(base))
            table = types.SimpleNamespace(monitor=application.monitor)
            parked = Room("parked1", "Parked", enabled=False)
            live = Room("live1", "Live")
            for room in (parked, live):
                store.add(room)
                runtime = RoomRuntime()
                runtime.status = status_msg(STATUS_HELD, reasons="вручную")
                application.monitor.runtimes[room.key] = runtime
            self.assertEqual(RoomTable._row_cells(table, live)[0].plain, "·  пауза: вручную")
            self.assertEqual(RoomTable._row_cells(table, parked)[0].plain, "■  выключен")


class SharedVocabularyTests(unittest.TestCase):
    def test_the_words_that_reach_the_site_and_the_bot_are_what_they_were(self) -> None:
        self.assertEqual(
            [vocabulary.KIND_RECORDING, vocabulary.KIND_CLOSING, vocabulary.KIND_NO_STREAM, vocabulary.KIND_CHECKING,
             vocabulary.KIND_OFFLINE, vocabulary.KIND_FINISHED, vocabulary.KIND_ERROR, vocabulary.KIND_STOPPED, vocabulary.KIND_OFF],
            ["recording", "closing", "nostream", "checking", "offline", "finished", "error", "stopped", "off"],
        )
        self.assertEqual(
            [vocabulary.STATE_DISABLED, vocabulary.STATE_NOT_CONFIGURED, vocabulary.STATE_STARTING, vocabulary.STATE_READY,
             vocabulary.STATE_OFFLINE, vocabulary.STATE_UNAUTHORIZED, vocabulary.STATE_ERROR, vocabulary.STATE_STOPPED],
            ["disabled", "not_configured", "starting", "ready", "offline", "unauthorized", "error", "stopped"],
        )
        self.assertEqual((vocabulary.KINDS_RECORDED, vocabulary.KINDS_ONLINE), (("recording", "closing"), ("recording", "closing", "nostream")))

    def test_the_table_and_the_state_apply_the_same_rule_for_a_room_that_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            store = RoomStore(base / "rooms.json")
            application = h.application(store, h.paths(base))
            table = types.SimpleNamespace(monitor=application.monitor)  # _row_cells needs nothing else of the widget
            parked = Room("parked1", "Parked", enabled=False)
            for room, status in ((parked, STATUS_OFFLINE), (parked, STATUS_RECORDING), (parked, STATUS_CLOSING), (Room("live1", "Live"), STATUS_OFFLINE)):
                store.add(room) if room.key not in {item.key for item in store.snapshot()} else None
                runtime = RoomRuntime()
                runtime.status = status
                application.monitor.runtimes[room.key] = runtime
                switched_off = RoomTable._row_cells(table, room)[0].plain == "■  выключен"
                self.assertEqual(switched_off, classify(room, status) == vocabulary.KIND_OFF, (room.key, status))
            self.assertEqual(RoomTable._row_cells(table, parked)[0].plain, "…  закрываю запись", "a recording that is closing is shown as such")


class FrontEndsTellTheBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.application = h.application(RoomStore(base / "rooms.json"), h.paths(base))
        self.backend = self.application.backend

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_site_and_the_bot_report_through_methods_and_the_state_shows_it(self) -> None:
        self.assertEqual((self.backend.web_url, self.backend.bot_status), ("", ""))
        self.backend.set_web_url("http://127.0.0.1:8765/")
        self.backend.set_bot_status("@fake_bot")
        state = self.backend.state()
        self.assertEqual((state["web"], state["bot"]), ({"url": "http://127.0.0.1:8765/"}, "@fake_bot"))
        self.assertEqual((self.backend.web_url, self.backend.bot_status), ("http://127.0.0.1:8765/", "@fake_bot"))

    def test_the_state_is_projected_by_its_own_object_and_the_backend_only_caches_it(self) -> None:
        projection = self.backend.projection
        built = projection.build(False, "http://127.0.0.1:1/", "@bot")
        self.assertEqual((built["web"], built["bot"], built["shutting_down"]), ({"url": "http://127.0.0.1:1/"}, "@bot", False))
        self.assertEqual(projection.build(True, "", "")["shutting_down"], True)
        self.assertEqual(built["previews"]["limit"], self.application.live_views.max_sessions)
        calls: list[tuple] = []
        original = projection.build
        projection.build = lambda *args: (calls.append(args), original(*args))[1]  # type: ignore[method-assign]
        self.backend.set_web_url("http://x/")
        self.backend.invalidate()
        self.backend.state()
        self.backend.state()  # from the cache of half a second
        self.assertEqual(calls, [(False, "http://x/", "")])
        self.assertEqual(self.backend.room_order(), projection.room_order())

    def test_the_preview_limit_and_the_opening_of_a_preview_belong_to_the_backend(self) -> None:
        self.assertEqual(self.backend.preview_limit, self.application.live_views.timing.max_sessions)
        self.backend.begin_shutdown()
        with self.assertRaises(LiveViewError):
            self.backend.open_preview(Room("demo03", "A"), "copy")
        self.assertEqual(self.backend.preview_status("demo03")["limit"], self.backend.preview_limit)


class ConsoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clean_recordings()
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.paths = h.paths(self.base)
        self.store = RoomStore(self.base / "rooms.json")
        for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha"), Room("noname1", "")):
            self.store.add(room)
        self.application = h.application(self.store, self.paths)
        self.backend = self.application.backend
        self.notes: list[tuple[str, dict]] = []

    def tearDown(self) -> None:
        h.stop_monitor(self.application.monitor)
        self.tmp.cleanup()

    def watch(self, app: LiveRecorderApp) -> None:
        app.notify = lambda message, **kw: self.notes.append((str(message), kw))  # type: ignore[method-assign]

    def texts(self) -> list[str]:
        return [text for text, _ in self.notes]

    def room_of(self, key: str) -> Room:
        return next(room for room in self.store.snapshot() if room.key == key)

    async def test_the_changes_of_the_room_list_go_through_the_backend(self) -> None:
        lock = CountingLock()
        self.backend._ops = lock  # type: ignore[assignment]
        order: list[str] = []
        original_remove, original_stop = self.store.remove, self.application.monitor.stop_room
        self.store.remove = lambda room: (order.append("store.remove"), original_remove(room))[1]  # type: ignore[method-assign]
        self.application.monitor.stop_room = lambda room: (order.append("monitor.stop_room"), original_stop(room))[1]  # type: ignore[method-assign]
        forgotten: list[str] = []
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.watch(app)
            self.backend.snapshots = types.SimpleNamespace(forget=forgotten.append)  # type: ignore[assignment]
            table = app.table
            self.assertEqual(table.row_count, 3)

            # add: the same words as before, and one change under the lock
            lock.entered = 0
            app._room_added(Room("NewRoom77", "Nova"))
            await settle(pilot, 0.5)
            self.assertEqual(lock.entered, 1)
            self.assertEqual(self.notes[-1][0], "Добавлено: Nova NewRoom77")
            self.assertEqual(self.notes[-1][1].get("title"), "Комната готова")
            self.assertIn("newroom77", self.application.monitor.runtimes)
            self.assertEqual(table.row_count, 4)
            app._room_added(Room("NewRoom77", "Nova"))
            await settle(pilot, 0.5)  # (a Bigo add runs on a worker thread, the result comes back to the loop)
            self.assertEqual(self.notes[-1][0], "Эта комната уже есть в списке")
            self.assertEqual(self.notes[-1][1].get("severity"), "warning")

            # stop and start with the keys, then "start" on a room that already runs
            table.move_cursor(row=table.get_row_index("demo03"))
            lock.entered = 0
            await pilot.press("x")
            await settle(pilot, 0.5)
            self.assertEqual(lock.entered, 1)
            self.assertFalse(self.room_of("demo03").enabled)
            self.assertEqual(self.notes[-1][0], "Мониторинг выключен: Bravo demo03")
            self.assertEqual(self.notes[-1][1].get("title"), "Стоп")
            for _ in range(100):
                if not self.application.monitor.runtimes["demo03"].thread.is_alive():
                    break
                await asyncio.sleep(0.1)
            lock.entered = 0
            await pilot.press("s")
            await settle(pilot, 0.5)
            self.assertEqual(lock.entered, 1)
            self.assertTrue(self.room_of("demo03").enabled)
            self.assertEqual(self.notes[-1][0], "Мониторинг включён: Bravo demo03")
            await pilot.press("s")
            await settle(pilot, 0.5)
            self.assertEqual(self.notes[-1][0], "Мониторинг уже включён: Bravo demo03")
            lock.entered = 0
            await pilot.press("r")
            await settle(pilot, 0.5)
            self.assertEqual(lock.entered, 1)
            self.assertEqual(self.notes[-1][0], "Проверяю Bravo demo03")

            # import
            (h.RECORDINGS / "Lika demo01").mkdir(parents=True)
            lock.entered = 0
            await pilot.press("i")
            await settle(pilot, 0.5)
            self.assertEqual(lock.entered, 1)
            self.assertIn("demo01", [room.key for room in self.store.snapshot()])
            self.assertEqual(self.notes[-1][1].get("title"), "Импорт завершён")
            self.assertTrue(self.notes[-1][0].startswith("Добавлено комнат: "), self.notes[-1])

            # remove: the list first, then the monitor (as the backend documents), the pictures go, the state cache is dropped
            table.move_cursor(row=table.get_row_index("demo02"))
            self.backend._states.update({code: (time.monotonic(), {"marker": True}) for code in ("en", "ru")})  # (a cache that stays valid)
            self.assertIn("ru", self.backend._states)
            order.clear()
            lock.entered = 0
            await pilot.press("delete")
            await settle(pilot, 0.5)
            await pilot.click("#confirm")
            await settle(pilot, 0.5)
            self.assertEqual(lock.entered, 1)
            self.assertEqual(order, ["store.remove", "monitor.stop_room"])
            self.assertEqual(forgotten, ["demo02"])
            self.assertEqual(self.backend._states, {}, "the cache of the state was dropped")
            self.assertNotIn("demo02", [room.key for room in self.store.snapshot()])
            self.assertEqual(self.notes[-1][0], "Alpha demo02 удалена из списка")
            self.assertNotIn("demo02", [row.key.value for row in table.ordered_rows])

            # what the backend refuses is told in its own words: a room removed meanwhile, the exit that has begun
            gone = Room("demo02", "Alpha")
            app._remove_confirmed(gone, True)
            self.assertEqual(self.notes[-1][0], "Такой комнаты нет в списке")
            self.assertEqual(self.notes[-1][1].get("severity"), "warning")
            app._stop_room(gone)
            self.assertEqual(self.notes[-1][0], "Такой комнаты нет в списке")
            app._selected_room = lambda: gone  # type: ignore[method-assign]
            app.action_start_room()
            self.assertEqual(self.notes[-1][0], "Такой комнаты нет в списке")
            self.assertNotIn("demo02", [room.key for room in self.store.snapshot()], "nothing was started for it")
            self.backend.shutting_down = True
            app._room_added(Room("Late777", "Late"))
            await settle(pilot, 0.5)  # (a Bigo add runs on a worker thread, the result comes back to the loop)
            self.assertIn("завершает работу", self.notes[-1][0])
            self.assertNotIn("late777", [room.key for room in self.store.snapshot()])
            self.backend.shutting_down = False

    # ---- a second site (Tango) ---------------------------------------------------------------------------
    async def submit_dialog(self, app: LiveRecorderApp, pilot, text: str, name: str = "") -> list:
        """Open the add dialog (its answer is collected, not acted on), fill it in and press «Добавить»."""
        answers: list = []
        app.push_screen(AddRoomScreen(), answers.append)
        await settle(pilot, 0.3)
        app.screen.query_one("#room-id", Input).value = text
        app.screen.query_one("#room-name", Input).value = name
        await pilot.click("#submit")
        await settle(pilot, 0.3)
        return answers

    async def test_the_add_dialog_answers_a_room_for_bigo_and_a_request_for_tango_and_names_both_sites(self) -> None:
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.watch(app)
            self.assertEqual(await self.submit_dialog(app, pilot, " https://www.bigo.tv/NewRoom77 ", " Nova "), [Room("NewRoom77", "Nova")])
            self.assertEqual(await self.submit_dialog(app, pilot, "https://www.tango.me/stormtiger", " Nova "),
                             [AddTango("https://www.tango.me/stormtiger", "Nova")])
            self.assertEqual(await self.submit_dialog(app, pilot, "tango:stormtiger"), [AddTango("tango:stormtiger", "")])
            app.push_screen(AddRoomScreen(), lambda answer: None)
            await settle(pilot, 0.3)
            labels = " ".join(str(label.content) for label in app.screen.query(".field-label"))
            self.assertIn("Ссылка bigo.tv / tango.me или ID", labels)
            self.assertIn("tango.me", app.screen.query_one("#room-id", Input).placeholder)
            for text, message in (("https://www.tango.me/live", "Не удалось разобрать ссылку Tango"), ("tango:", "Не удалось разобрать ввод Tango"),
                                  ("https://example.com/x", "Нужна ссылка на bigo.tv"), ("bad!id", "Некорректный BIGO ID")):
                app.screen.query_one("#room-id", Input).value = text
                await pilot.click("#submit")
                await settle(pilot, 0.2)
                self.assertIsInstance(app.screen, AddRoomScreen, f"{text}: the dialog stays open")
                self.assertIn(message, str(app.screen.query_one("#form-error", Label).content), text)

    async def test_a_tango_input_is_resolved_on_a_worker_thread_and_then_shown_in_the_table(self) -> None:
        site = StubSite({"stormtiger": streamer("V", "Storm Tiger", "stormtiger")})
        site.gate = threading.Event()
        self.addCleanup(site.gate.set)
        self.backend.resolver = site.resolver()
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.watch(app)
            loop_thread = threading.current_thread().name
            app._room_added(AddTango("https://www.tango.me/stormtiger", ""))
            await settle(pilot, 0.5)  # the loop goes on while the site is slow
            self.assertEqual(self.notes[-1][0], "Ищу стримера в Tango…")
            self.assertEqual(len(site.threads), 1)
            self.assertNotEqual(site.threads[0], loop_thread, "the lookup did not run on the loop thread")
            self.assertEqual(site.daemons, [True], "the lookup thread is a daemon: quitting does not wait for it")
            self.assertEqual(app.table.row_count, 3)
            site.gate.set()
            await settle(pilot, 1.0)
            key = "tango-" + account("v")
            self.assertEqual(self.notes[-1][0], f"Добавлено: Storm Tiger tango-{account('V')}")
            self.assertEqual(self.notes[-1][1].get("title"), "Комната готова")
            self.assertEqual(app.table.row_count, 4)
            self.assertEqual(str(app.table.get_cell(key, "name")), "T Storm Tiger", "a Tango room is marked in the name column")
            self.assertEqual(str(app.table.get_cell(key, "id")), "@stormtiger")
            self.assertIn(key, self.application.monitor.runtimes)
            # the dialog's answer for a Bigo room is handled by a worker thread (no site is asked): its result comes back to the loop
            app._room_added(Room("NewRoom77", "Nova"))
            await settle(pilot, 0.5)  # (a Bigo add runs on a worker thread, the result comes back to the loop)
            self.assertEqual(self.notes[-1][0], "Добавлено: Nova NewRoom77")
            self.assertEqual(site.threads, [site.threads[0]], "a Bigo room never reaches the site")

    async def test_adding_and_importing_rooms_write_the_disk_on_a_worker_thread_and_the_result_comes_back_to_the_loop(self) -> None:
        threads: dict[str, str] = {}
        original_add, original_import = self.backend.add_room, self.backend.import_folders

        def add(*args, **kwargs):
            threads["add"] = threading.current_thread().name
            return original_add(*args, **kwargs)

        def import_folders(*args, **kwargs):
            threads["import"] = threading.current_thread().name
            return original_import(*args, **kwargs)

        self.backend.add_room, self.backend.import_folders = add, import_folders  # type: ignore[method-assign]
        (h.RECORDINGS / "Lika demo01").mkdir(parents=True)
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.watch(app)
            loop_thread = threading.current_thread().name
            app._room_added(Room("NewRoom77", "Nova"))
            await settle(pilot, 0.6)
            await pilot.press("i")
            await settle(pilot, 0.6)
            self.assertNotEqual(threads.get("add"), loop_thread, "the add (a folder made, rooms.json written) ran on the loop")
            self.assertNotEqual(threads.get("import"), loop_thread, "the import (a folder listing, rooms.json written) ran on the loop")
            self.assertEqual(self.notes[-1][1].get("title"), "Импорт завершён")
            self.assertTrue(self.notes[-1][0].startswith("Добавлено комнат: "), self.notes[-1])
            self.assertIn("Добавлено: Nova NewRoom77", self.texts())
            self.assertEqual({row.key.value for row in app.table.ordered_rows}, {"demo03", "demo02", "noname1", "newroom77", "demo01"})
            # a refusal of the backend and a failure of the worker are told, and the console goes on
            self.backend.import_folders = lambda: 1 / 0  # type: ignore[method-assign]
            await pilot.press("i")
            await settle(pilot, 0.6)
            self.assertEqual(self.notes[-1][0], "Не удалось импортировать папки: ZeroDivisionError")
            self.assertEqual(self.notes[-1][1].get("severity"), "error")
            self.backend.add_room = lambda text, name: 1 / 0  # type: ignore[method-assign]
            app._room_added(Room("Other77", "Other"))
            await settle(pilot, 0.6)
            self.assertEqual(self.notes[-1][0], "Не удалось добавить: ZeroDivisionError")

    async def test_the_backlog_button_works_again_whatever_goes_wrong_on_the_way_to_the_question(self) -> None:
        from live_recorder.tui.backlog import BacklogDialog

        summary = BacklogSummary(("a.mp4",), 5, (), 0)
        refused = types.SimpleNamespace(
            shutting_down=False, notify=lambda *a, **k: None, push_screen=lambda *a, **k: None,
            call_from_thread=lambda fn, *a, **k: (_ for _ in ()).throw(RuntimeError("the loop is gone")),
        )
        dialog = BacklogDialog(refused, types.SimpleNamespace(active=True, backlog_summary=lambda: summary, settings=types.SimpleNamespace(delete_after_upload=False)))  # type: ignore[arg-type]
        dialog.busy = True
        with self.assertRaises(RuntimeError):
            dialog._load()
        self.assertFalse(dialog.busy, "the loop never took the summary: nothing else will reset the flag")
        broken = types.SimpleNamespace(
            shutting_down=False, notify=lambda *a, **k: None, push_screen=lambda *a, **k: 1 / 0,
            call_from_thread=lambda fn, *a, **k: fn(*a, **k),
        )
        dialog = BacklogDialog(broken, types.SimpleNamespace(active=True, backlog_summary=lambda: summary, settings=types.SimpleNamespace(delete_after_upload=False)))  # type: ignore[arg-type]
        dialog.busy = True
        with self.assertRaises(ZeroDivisionError):
            dialog._load()
        self.assertFalse(dialog.busy, "the question could not be put on the screen")

    async def test_a_lookup_that_ends_after_the_app_has_closed_drops_its_result_silently(self) -> None:
        site = StubSite({"stormtiger": streamer("V", "Storm Tiger", "stormtiger")})
        site.gate = threading.Event()
        self.addCleanup(site.gate.set)
        self.backend.resolver = site.resolver()
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.watch(app)
            app._room_added(AddTango("https://www.tango.me/stormtiger", ""))
            await settle(pilot, 0.3)
        # the app has closed (its loop is gone); the site answers only now
        errors: list[BaseException] = []
        original_hook = threading.excepthook
        threading.excepthook = lambda args: errors.append(args.exc_value)
        try:
            site.gate.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and any(thread.name == "tango-add" and thread.is_alive() for thread in threading.enumerate()):
                await asyncio.sleep(0.05)
        finally:
            threading.excepthook = original_hook
        self.assertFalse(any(thread.name == "tango-add" and thread.is_alive() for thread in threading.enumerate()), "the thread ended")
        self.assertEqual(errors, [])
        self.assertFalse([note for note in self.notes if note[0].startswith("Добавлено")], "nothing is shown")

    async def test_a_tango_input_the_site_refuses_is_told_as_a_warning_and_adds_nothing(self) -> None:
        self.backend.resolver = StubSite().resolver()
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.watch(app)
            app._room_added(AddTango("tango:nobody77", ""))
            await settle(pilot, 0.8)
            self.assertIn("Такого имени в Tango нет", self.notes[-1][0])
            self.assertEqual(self.notes[-1][1].get("severity"), "warning")
            self.assertEqual(app.table.row_count, 3)
            released: list[str] = []
            self.backend.resolver = types.SimpleNamespace(  # type: ignore[assignment]
                resolve_one=lambda text, name: 1 / 0, needs_network=lambda text: True,
                release_thread=lambda: released.append(threading.current_thread().name),
            )
            app._room_added(AddTango("tango:boom", ""))
            await settle(pilot, 0.8)
            self.assertEqual(self.notes[-1][0], "Не удалось добавить: ZeroDivisionError", "a failure of the worker is told, not swallowed")
            self.assertEqual(released, ["tango-add"], "the thread lets go of its site resources even when the add failed")

    async def test_the_lookup_thread_releases_what_the_site_kept_for_it_and_a_bigo_add_does_not(self) -> None:
        site = StubSite({"stormtiger": streamer("V", "Storm Tiger", "stormtiger")})
        self.backend.resolver = site.resolver()
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.watch(app)
            app._room_added(Room("NewRoom77", "Nova"))
            await settle(pilot, 0.5)  # (a Bigo add runs on a worker thread, the result comes back to the loop)
            self.assertEqual(site.released, [], "a Bigo add runs on the loop and has no lookup thread to release")
            app._room_added(AddTango("https://www.tango.me/stormtiger", ""))
            await settle(pilot, 1.0)
            self.assertEqual(site.released, ["tango-add"])
            app._room_added(AddTango("tango:nobody77", ""))  # a refusal of the site: released as well
            await settle(pilot, 1.0)
            self.assertEqual(site.released, ["tango-add", "tango-add"])

    async def test_the_id_column_shows_the_display_id_and_follows_a_handle_that_is_found_out_later(self) -> None:
        self.store.add(Room("tango-" + account("W"), "Imported", site="tango"))
        self.store.add(Room("tango-" + account("X"), "Known", site="tango", handle="known_one"))
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.8)
            table = app.table
            self.assertEqual(str(table.columns["id"].label), "ID")
            self.assertEqual(str(table.get_cell("demo03", "id")), "demo03")
            self.assertEqual(str(table.get_cell("demo03", "name")), "Bravo", "a Bigo row has no mark")
            self.assertEqual(str(table.get_cell("tango-" + account("x"), "id")), "@known_one")
            self.assertEqual(str(table.get_cell("tango-" + account("w"), "id")), account("W"), "no handle yet: the account id")
            self.assertTrue(self.store.set_handle("tango-" + account("w"), "found_later"))
            await settle(pilot, 0.9)  # a tick of the dashboard
            self.assertEqual(str(table.get_cell("tango-" + account("w"), "id")), "@found_later")
            table.move_cursor(row=table.get_row_index("tango-" + account("w")))
            with mock.patch.object(ui_module.webbrowser, "open", return_value=True) as opened:
                app.action_open_stream()
            opened.assert_called_once_with("https://www.tango.me/found_later")

    async def test_the_table_is_ordered_from_memory_and_the_history_is_looked_up_off_the_ui_thread(self) -> None:
        self.store.remove(Room("demo03", ""))
        self.store.remove(Room("demo02", ""))
        self.store.remove(Room("noname1", ""))
        newer = Room("hist001", "Bbb newer")
        older = Room("hist002", "Aaa older")
        for room, age in ((newer, 3600), (older, 3 * 24 * 3600)):
            self.store.add(room)
            video = self.paths.room_dir(room) / "S-2026.10.01-00.00.00" / "part001.mp4"
            video.parent.mkdir(parents=True)
            video.write_bytes(b"x")
            h.age(video, age)

        def boom():
            raise AssertionError("the console must not build the whole state")

        self.backend.state = boom  # type: ignore[method-assign]
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 1.2)
            # by name it would be Aaa first; by history (looked up by a worker) the room that was on air last is first
            self.assertEqual([row.key.value for row in app.table.ordered_rows], ["hist001", "hist002"])
            app._room_added(Room("NewRoom77", "Nova"))
            await settle(pilot, 0.5)
            self.assertEqual(app.table.row_count, 3)

    async def test_a_room_without_a_name_is_shown_by_its_id(self) -> None:
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.assertEqual(str(app.table.get_cell("noname1", "name")), "noname1")

    async def test_the_folder_of_the_recordings_is_opened_by_the_backend_and_without_a_notice_about_the_list(self) -> None:
        opened: list = []
        original = backend_module.subprocess.Popen
        backend_module.subprocess.Popen = lambda cmd, *a, **k: opened.append(cmd)  # type: ignore[assignment]
        app = LiveRecorderApp(self.application)
        try:
            async with app.run_test(size=(130, 40)) as pilot:
                await settle(pilot, 0.5)
                self.watch(app)
                table = app.table
                table.move_cursor(row=table.get_row_index("demo03"))
                app.action_open_recordings()
                room = self.room_of("demo03")
                self.assertEqual(os.path.basename(opened[-1][0]).lower(), "explorer.exe")
                self.assertTrue(os.path.isabs(opened[-1][0]))
                self.assertEqual(opened[-1][1], str(self.paths.room_dir(room)))
                # the row is stale (the room was removed elsewhere): the folder of all the recordings, and no notice
                self.store.remove(room)
                app.action_open_recordings()
                self.assertEqual(opened[-1][1], str(self.paths.output_root))
                self.assertEqual(self.notes, [])
                # an empty list: the same
                for item in self.store.snapshot():
                    self.store.remove(item)
                await settle(pilot, 1.0)
                self.assertEqual(table.row_count, 0)
                opened.clear()
                app.action_open_recordings()
                self.assertEqual(opened[-1][1], str(self.paths.output_root))
                self.assertEqual(self.notes, [])

                # the explorer cannot be started: the fixed words of the backend, not the text of the system
                def broken(cmd, *a, **k):
                    raise OSError(2, "secret operating system text")

                backend_module.subprocess.Popen = broken  # type: ignore[assignment]
                app.action_open_recordings()
                text, extra = self.notes[-1]
                self.assertEqual(text, "Не удалось открыть папку в проводнике")
                self.assertEqual((extra.get("title"), extra.get("severity")), ("Не удалось открыть папку", "error"))
        finally:
            backend_module.subprocess.Popen = original  # type: ignore[assignment]

    async def test_a_failing_backlog_does_not_lock_the_button(self) -> None:
        uploads = self.application.uploads
        calls: list[int] = []

        def broken_summary():
            calls.append(1)
            raise RuntimeError("database disk image is malformed")

        uploads.backlog_summary = broken_summary  # type: ignore[method-assign]
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            with mock.patch.object(type(uploads), "active", new_callable=mock.PropertyMock, return_value=True):  # after the start-up
                self.watch(app)
                app.backlog.start()
                for _ in range(50):
                    if self.notes:
                        break
                    await asyncio.sleep(0.1)
                self.assertTrue(self.texts() and "Не удалось прочитать накопленные записи" in self.texts()[-1], self.notes)
                self.assertEqual(self.notes[-1][1].get("severity"), "error")
                self.assertFalse(app.backlog.busy, "the button works again")
                app.backlog.start()
                for _ in range(50):
                    if len(calls) == 2:
                        break
                    await asyncio.sleep(0.1)
                self.assertEqual(len(calls), 2, "the second press asks again")

                # and a queue that cannot be written says so
                def broken_requeue(summary):
                    raise RuntimeError("disk is full")

                uploads.requeue = broken_requeue  # type: ignore[method-assign]
                self.notes.clear()
                await asyncio.to_thread(app.backlog._requeue, BacklogSummary(("a.mp4",), 1, (), 0))
                await settle(pilot, 0.2)
                self.assertTrue(self.texts() and "Не удалось добавить записи в очередь" in self.texts()[-1], self.notes)

    async def test_the_pause_key_pauses_and_resumes_in_both_layouts_and_the_summary_says_so(self) -> None:
        app = LiveRecorderApp(self.application)
        self.watch(app)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            summary = lambda: str(app.query_one("#summary", __import__("textual.widgets", fromlist=["Static"]).Static).render())  # noqa: E731
            self.assertNotIn("пауза", summary())
            await pilot.press("p")  # nothing is being recorded: no question
            await settle(pilot, 0.5)
            self.assertTrue(self.application.pause.paused)
            self.assertIn("пауза записи", summary())
            self.assertTrue(any("приостановлена" in text for text in self.texts()), self.notes)
            self.assertTrue(self.backend.state()["hold"]["paused"])
            await pilot.press("з")  # the same key on the Russian layout resumes, without a question
            await settle(pilot, 0.5)
            self.assertFalse(self.application.pause.paused)
            self.assertNotIn("пауза", summary())
            await pilot.press("P")  # Caps Lock
            await settle(pilot, 0.4)
            self.assertTrue(self.application.pause.paused)
            await pilot.press("З")
            await settle(pilot, 0.4)
            self.assertFalse(self.application.pause.paused)

    async def test_pausing_while_something_records_asks_first(self) -> None:
        from live_recorder.tui.screens import ConfirmScreen

        app = LiveRecorderApp(self.application)
        self.watch(app)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.application.monitor.runtimes["demo03"].status = STATUS_RECORDING  # (the monitor has started its threads by now)
            await pilot.press("p")
            await settle(pilot, 0.4)
            self.assertIsInstance(app.screen, ConfirmScreen)
            self.assertIn("Сейчас идёт запись: 1", app.screen.message)
            self.assertFalse(self.application.pause.paused, "a question, not an action")
            await pilot.press("escape")
            await settle(pilot, 0.3)
            self.assertFalse(self.application.pause.paused)
            await pilot.press("p")
            await settle(pilot, 0.4)
            await pilot.click("#confirm")
            await settle(pilot, 0.5)
            self.assertTrue(self.application.pause.paused)
            # nothing happens while a dialog is open (the key, and the action itself)
            app.push_screen(ConfirmScreen("x", "y"))
            await settle(pilot, 0.3)
            await pilot.press("p")
            await pilot.press("з")
            await settle(pilot, 0.3)
            app.action_toggle_pause()
            await settle(pilot, 0.3)
            self.assertTrue(self.application.pause.paused)

    async def test_a_refused_pause_is_told_not_raised(self) -> None:
        app = LiveRecorderApp(self.application)
        self.watch(app)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.backend.shutting_down = True
            app._set_pause(True)
            self.assertFalse(self.application.pause.paused)
            self.assertIn("завершает работу", self.texts()[-1])

    async def test_the_summary_line_names_low_space(self) -> None:
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            self.application.disk_guard.low = True
            await settle(pilot, 0.8)
            self.assertIn("мало места", str(app.query_one("#summary").render()))

    async def test_capital_q_and_the_russian_capital_hurry_the_shutdown_too(self) -> None:
        app = LiveRecorderApp(self.application)
        hurried: list[int] = []
        self.application.uploads.abandon = lambda: hurried.append(1)  # type: ignore[method-assign]
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            app.push_screen(ShutdownScreen(
                self.application.monitor, self.application.uploads, self.application.channel, lambda: None,
            ))
            await settle(pilot, 0.4)
            for key in ("q", "й", "Q", "Й"):
                before = len(hurried)
                await pilot.press(key)
                await settle(pilot, 0.1)
                self.assertEqual(len(hurried), before + 1, f"{key!r} does not hurry the shutdown")

    async def test_a_tick_of_the_dashboard_in_the_gap_of_the_teardown_is_not_an_error(self) -> None:
        """Textual clears `is_running`, removes the widgets and only then stops the timers; a tick in that gap used to raise
        NoMatches (an exception in a timer ends the app with return code 1; it flaked test_tui_backend about 1 run in 4)."""
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            original_close_all = app._close_all

            async def close_all_slowly() -> None:
                await original_close_all()  # the widgets are gone ...
                await asyncio.sleep(0.8)  # ... and the 0.5 s timer of the dashboard ticks before it is stopped

            app._close_all = close_all_slowly  # type: ignore[method-assign]
        # leaving run_test raises the exception of the timer, if there was one

    async def test_the_dashboard_tick_does_nothing_once_the_app_is_not_running(self) -> None:
        app = LiveRecorderApp(self.application)
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
            app._running = False  # what the teardown does first; then its widgets go
            try:
                await app.screen.query("*").remove()
                app._refresh_dashboard()  # no widget is left to be found
            finally:
                app._running = True

    BOT_TOKEN = "123456789:" + "AAFakeToken" * 4

    async def test_what_config_json_got_wrong_is_logged_and_shown_on_the_screen(self) -> None:
        config = self.base / "config.json"
        config.write_text(
            json.dumps({"auth": {"chrome_cookies": 1}, "web": {"enabled": "no"}, "bot": {"token": self.BOT_TOKEN, "owner_id": 5, "notify": "yes"},
                        "disk": {"min_free_gb": 0}}),  # (the disk guard is off: this test does not depend on the machine's disk)
            encoding="utf-8",
        )
        settings = AppSettings.load(config)
        self.assertTrue(settings.bot.enabled, "a slip in bot.notify does not switch the whole bot off")
        self.assertFalse(settings.bot.notify)
        self.assertEqual(settings.bot.note, "")
        started: list[str] = []

        class StubBot:
            def __init__(inner, *arguments) -> None:
                started.append("made")

            def start(inner) -> None:
                started.append("started")

            def stop(inner) -> None:
                pass

            def announce_stopping(inner, restart: bool) -> None:
                pass

        with self.assertLogs("live_recorder", "WARNING") as logged:
            application = Application(
                self.paths, settings, self.store, UserbotAccess(None), probe=h.offline_probe(), userbot_factory=h.FakeUserbot, bot_factory=StubBot,
            )
        try:
            for key in ("auth.chrome_cookies", "web.enabled", "bot.notify"):
                self.assertEqual(sum(key in line for line in logged.output), 1, (key, logged.output))
            self.assertNotIn(self.BOT_TOKEN, " ".join(logged.output))
            app = LiveRecorderApp(application)
            app.notify = lambda message, **kw: self.notes.append((str(message), kw))  # type: ignore[method-assign]  # (before it is mounted)
            async with app.run_test(size=(130, 40)) as pilot:
                await settle(pilot, 0.5)
            for key in ("auth.chrome_cookies", "web.enabled", "bot.notify"):
                shown = [(text, kw) for text, kw in self.notes if key in text]
                self.assertEqual(len(shown), 1, (key, self.texts()))
                self.assertEqual((shown[0][1].get("severity"), shown[0][1].get("markup")), ("warning", False))
            self.assertNotIn(self.BOT_TOKEN, " ".join(self.texts()))
            self.assertEqual(started, ["made", "started"], "and the bot works")
        finally:
            h.stop_monitor(application.monitor)

    async def test_a_bad_disk_value_is_logged_once_shown_on_the_screen_and_keeps_the_guard_on(self) -> None:
        config = self.base / "config.json"
        config.write_text(json.dumps({"auth": {"chrome_cookies": False}, "disk": {"min_free_gb": "20", "resume_margin_gb": 5}}), encoding="utf-8")
        settings = AppSettings.load(config)
        asked: list = []

        def plenty(path):
            asked.append(path)
            return types.SimpleNamespace(free=900 * 10**9, total=1000 * 10**9)

        with self.assertLogs("live_recorder", "WARNING") as logged:
            application = Application(
                self.paths, settings, self.store, UserbotAccess(None), probe=h.offline_probe(), userbot_factory=h.FakeUserbot, disk_usage=plenty,
            )
        try:
            self.assertEqual(sum("disk.min_free_gb" in line for line in logged.output), 1, logged.output)
            self.assertTrue(application.disk_guard.enabled, "the typo did not remove the protection")
            app = LiveRecorderApp(application)
            self.watch(app)
            async with app.run_test(size=(130, 40)) as pilot:
                await settle(pilot, 0.6)
            shown = [text for text in self.texts() if "disk.min_free_gb" in text]
            self.assertEqual(len(shown), 1, self.texts())
            self.assertTrue(asked, "and the guard measured")
        finally:
            application.disk_guard.stop()
            h.stop_monitor(application.monitor)

    async def test_a_clean_config_shows_no_note_about_the_settings(self) -> None:
        self.assertEqual(self.application.settings.notes(), [])
        app = LiveRecorderApp(self.application)
        app.notify = lambda message, **kw: self.notes.append((str(message), kw))  # type: ignore[method-assign]
        async with app.run_test(size=(130, 40)) as pilot:
            await settle(pilot, 0.5)
        self.assertEqual(self.notes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
