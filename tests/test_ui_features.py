"""Per-room start/stop of monitoring and "open in browser": storage, monitor and the real dashboard (headless)."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h
from harness import settle, wait_until

SANDBOX = h.build_sandbox()
OUT = h.WORK / "live_shots"
OUT.mkdir(exist_ok=True)

from live_recorder.activity import Activity  # noqa: E402
from live_recorder.tui import app as ui_module  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.streaming.monitor import STATUS_RECORDING, Monitor  # noqa: E402
from live_recorder.streaming.probe import ProbeResult  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402
from textual.widgets import Static  # noqa: E402

NO_RECORDING = h.StubRecorder(lambda room, stream, stop, room_dir: 0)
TMP = Path(tempfile.mkdtemp())
PATHS = h.paths(TMP)


def shot(app, name: str) -> None:
    (OUT / f"{name}.svg").write_text(app.export_screenshot(title=name), encoding="utf-8")


# ---- storage -----------------------------------------------------------------------------------
def test_storage() -> None:
    path = TMP / "rooms_storage.json"
    store = RoomStore(path)
    for room in (Room("aaa", "Alpha"), Room("bbb", "Beta"), Room("ccc", "Gamma")):
        store.add(room)
    assert json.loads(path.read_text(encoding="utf-8")) == [
        {"id": "aaa", "name": "Alpha"}, {"id": "bbb", "name": "Beta"}, {"id": "ccc", "name": "Gamma"}
    ], "the file keeps its old shape while everything is on"
    updated = store.set_enabled(Room("bbb", "Beta"), False)
    assert updated is not None and not updated.enabled
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data[1] == {"id": "bbb", "name": "Beta", "enabled": False} and "enabled" not in data[0]
    reloaded = RoomStore(path)
    assert [room.enabled for room in reloaded.snapshot()] == [True, False, True]
    assert reloaded.set_enabled(Room("bbb", "Beta"), True).enabled
    assert "enabled" not in json.loads(path.read_text(encoding="utf-8"))[1]
    assert store.set_enabled(Room("zzz", "Nobody"), False) is None
    # only a literal false switches a room off
    path.write_text(json.dumps([{"id": "aaa", "name": "A", "enabled": "false"}, {"id": "bbb", "enabled": 0}]), encoding="utf-8")
    assert [room.enabled for room in RoomStore(path).snapshot()] == [True, True]
    print("storage OK")


# ---- monitor -----------------------------------------------------------------------------------
def test_monitor() -> None:
    gate = threading.Event()

    def slow_probe(room):
        gate.wait(5)
        return ProbeResult(False, None)

    store = RoomStore(TMP / "rooms_monitor.json")
    off = Room("off1", "Off", enabled=False)
    on = Room("on1", "On")
    store.add(off)
    store.add(on)
    original = h.offline_probe()
    monitor = Monitor(store, PATHS, original, NO_RECORDING, Activity(PATHS), timing=h.quiet_monitor_timing())
    monitor.start()
    assert "off1" not in monitor.runtimes and "on1" in monitor.runtimes, "a room switched off is not started"
    assert monitor.status_for(off) == "не запущена"
    assert monitor.start_room(on) == "running"
    # stop while a check is running: the room must neither record nor restart until the thread has finished
    monitor.probe = h.StubProbe(slow_probe)
    monitor.stop_room(on)
    wait_until(lambda: not monitor.runtimes["on1"].thread.is_alive(), 10)
    assert monitor.start_room(on) == "started"
    time.sleep(0.3)
    monitor.stop_room(on)
    first = monitor.runtimes["on1"].thread
    assert monitor.start_room(on) == "closing", "its thread is still finishing: no second thread"
    gate.set()
    # the start asked for while it was closing is carried out by itself once the old thread is gone
    assert wait_until(lambda: monitor.runtimes["on1"].thread is not first and monitor.runtimes["on1"].thread.is_alive(), 10)
    assert not first.is_alive()
    monitor.stop_room(on)
    assert wait_until(lambda: not monitor.runtimes["on1"].thread.is_alive(), 10)
    assert monitor.status_for(on) == "остановлена"
    monitor.probe = original
    assert monitor.start_room(on) == "started"
    monitor.stop(10)
    print("monitor OK")


def test_start_while_closing() -> None:
    """A start asked for while the old thread closes is dropped by a later stop, by a switched-off room, by the exit."""
    gate = threading.Event()
    probe = h.StubProbe(lambda room: (gate.wait(5), ProbeResult(False, None))[1])
    try:
        for how in ("stop", "disabled", "exit"):
            gate.clear()
            store = RoomStore(TMP / f"rooms_closing_{how}.json")
            room = Room("cl1", "Closing")
            store.add(room)
            monitor = Monitor(store, PATHS, probe, NO_RECORDING, Activity(PATHS), timing=h.quiet_monitor_timing())
            monitor.start()
            time.sleep(0.3)
            first = monitor.runtimes["cl1"].thread
            monitor.stop_room(room)
            assert monitor.start_room(room) == "closing"
            if how == "stop":
                monitor.stop_room(room)  # changed its mind
            elif how == "disabled":
                store.set_enabled(room, False)  # switched off in the meantime
            else:
                monitor.request_stop()  # the program is leaving
            gate.set()
            assert wait_until(lambda: not first.is_alive(), 10)
            time.sleep(0.5)
            assert monitor.runtimes["cl1"].thread is first, f"{how}: no new thread may appear"
            assert monitor.status_for(room) == "остановлена"
            monitor.stop(5)
        # a monitor that is leaving takes no new rooms
        assert monitor.start_room(Room("late", "Late")) == "closing"
        assert "late" not in monitor.runtimes
    finally:
        pass
    print("start-while-closing OK")


def test_feed_and_backoff() -> None:
    """The activity feed carries what happened, not every poll; failures back off and keep the thread alive."""
    seen: list[float] = []

    def failing(room):
        seen.append(time.monotonic())
        raise RuntimeError("network down")

    try:
        store = RoomStore(TMP / "rooms_backoff.json")
        room = Room("bo1", "Backoff")
        store.add(room)
        monitor = Monitor(store, PATHS, h.StubProbe(failing), NO_RECORDING, Activity(PATHS), timing=h.quiet_monitor_timing())
        monitor.timing = dataclasses.replace(monitor.timing, poll_seconds=0.2, error_backoff_max_seconds=0.8)
        monitor.start()
        assert wait_until(lambda: len(seen) >= 5, 10)
        monitor.stop(5)
        gaps = [round(b - a, 1) for a, b in zip(seen, seen[1:])]
        assert gaps[0] < gaps[1] < gaps[2] + 0.05 and max(gaps) < 1.3, gaps
        texts = [text for _stamp, _name, text in monitor.events]
        assert "проверка" not in texts, texts
        assert sum(text.startswith("ошибка") for text in texts) == 1, "the same error is told once"
    finally:
        pass
    print("feed-and-backoff OK")


def test_stop_during_probe_never_records() -> None:
    started: list[str] = []
    recorder = h.StubRecorder(lambda room, stream, stop, room_dir: started.append(room.room_id) or 0)
    gate = threading.Event()

    def live_probe(room):
        gate.wait(5)
        return ProbeResult(True, object())

    try:
        store = RoomStore(TMP / "rooms_probe.json")
        room = Room("live1", "Live")
        store.add(room)
        monitor = Monitor(store, PATHS, h.StubProbe(live_probe), recorder, Activity(PATHS), timing=h.quiet_monitor_timing())
        monitor.start()
        time.sleep(0.3)
        monitor.stop_room(room)
        gate.set()
        assert wait_until(lambda: not monitor.runtimes["live1"].thread.is_alive(), 10)
        assert started == [], "stopped during the check: no recording may start"
    finally:
        pass
    print("stop-during-probe OK")


# ---- dashboard ---------------------------------------------------------------------------------
opened: list[str] = []  # what the dashboard asked the browser to open


async def test_dashboard() -> None:
    path = TMP / "rooms_ui.json"
    store = RoomStore(path)
    for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha"), Room("DEMO04", "Cele"), Room("OFF999", "Parked", enabled=False)):
        store.add(room)
    app = LiveRecorderApp(h.application(store, PATHS))

    def room_of(key: str) -> Room:
        return next(room for room in store.snapshot() if room.key == key)

    for size in ((130, 40), (110, 30)):
        async with app.run_test(size=size) as pilot:
            await settle(pilot, 0.6)
            table = app.table
            monitor = app.application.monitor
            assert "off999" not in monitor.runtimes, "parked at start-up"
            cells = {room.key: str(table.get_cell(room.key, "status")) for room in store.snapshot()}
            assert "выключен" in cells["off999"], cells
            assert "выкл" in str(app.query_one("#summary", Static).render())
            # every toolbar button fits on the screen
            buttons = list(app.query("#toolbar Button"))
            assert len(buttons) == 9, [b.id for b in buttons]
            assert all(b.region.right <= size[0] for b in buttons), [(b.id, b.region) for b in buttons]
            shot(app, f"10_dashboard_{size[0]}")

            # the table is in the order of the site: nobody is on air here, so by name (Alpha, Bravo, Cele, Parked)
            assert [row.key.value for row in table.ordered_rows] == ["demo02", "demo03", "demo04", "off999"], [row.key.value for row in table.ordered_rows]

            # stop / start the room of Alpha with the keyboard
            table.move_cursor(row=table.get_row_index("demo02"))
            await pilot.press("x")
            await settle(pilot, 0.5)
            assert not room_of("demo02").enabled
            assert "выключен" in str(table.get_cell("demo02", "status"))
            assert wait_until(lambda: not monitor.runtimes["demo02"].thread.is_alive(), 10)
            saved = json.loads(path.read_text(encoding="utf-8"))
            assert [item.get("enabled", True) for item in saved] == [True, False, True, False], saved
            await pilot.press("x")
            await settle(pilot, 0.3)  # already off: only a hint
            await pilot.press("r")
            await settle(pilot, 0.3)  # check on a parked room: only a hint, no crash
            await pilot.press("s")
            await settle(pilot, 0.5)
            assert room_of("demo02").enabled and monitor.runtimes["demo02"].thread.is_alive()
            assert "enabled" not in json.loads(path.read_text(encoding="utf-8"))[1]
            await pilot.press("s")
            await settle(pilot, 0.3)  # already on

            # Russian layout: ч = stop, ы = start
            await pilot.press("ч")
            await settle(pilot, 0.4)
            assert not room_of("demo02").enabled
            await pilot.press("ы")
            await settle(pilot, 0.4)
            # may still be closing for a moment after the stop above: retry like a user would
            for _ in range(20):
                if room_of("demo02").enabled:
                    break
                await pilot.press("ы")
                await settle(pilot, 0.3)
            assert room_of("demo02").enabled

            # a room that is recording asks first
            table.move_cursor(row=table.get_row_index("demo03"))
            monitor.runtimes["demo03"].status = STATUS_RECORDING
            await settle(pilot, 1.5)  # the state is cached for half a second and the table follows it every half second
            assert table.ordered_rows[0].key.value == "demo03", "a recorded room goes to the top and the cursor goes with it"
            assert app._cursor_key() == "demo03"
            await pilot.press("x")
            await settle(pilot, 0.4)
            assert len(app.screen_stack) == 2, "confirmation dialog"
            shot(app, f"11_confirm_stop_{size[0]}")
            await pilot.press("escape")
            await settle(pilot, 0.3)
            assert room_of("demo03").enabled and not monitor.runtimes["demo03"].stop.is_set()
            await pilot.press("x")
            await settle(pilot, 0.4)
            await pilot.click("#confirm")
            await settle(pilot, 0.5)
            assert not room_of("demo03").enabled and monitor.runtimes["demo03"].stop.is_set()
            monitor.runtimes["demo03"].status = "остановлена"
            await pilot.click("#start")
            await settle(pilot, 0.4)
            for _ in range(30):
                if room_of("demo03").enabled:
                    break
                await pilot.click("#start")
                await settle(pilot, 0.3)
            assert room_of("demo03").enabled

            # open in the browser: key, Russian key, button
            table.move_cursor(row=table.get_row_index("demo04"))
            await pilot.press("b")
            await pilot.press("и")
            await pilot.click("#stream")
            await settle(pilot, 0.3)
            assert opened == ["https://www.bigo.tv/DEMO04"] * 3, opened
            shot(app, f"12_after_{size[0]}")

            # no action while a dialog is open
            await pilot.press("a")
            await settle(pilot, 0.3)
            assert len(app.screen_stack) == 2
            before = len(opened)
            app.action_open_stream()
            app.action_stop_room()
            assert len(opened) == before and room_of("demo04").enabled
            await pilot.press("escape")
            await settle(pilot, 0.3)

            # leaving still works with parked rooms around
            await pilot.press("q")
            await settle(pilot, 0.3)
            await pilot.click("#confirm")
            for _ in range(200):
                await asyncio.sleep(0.1)
                if app._exit:
                    break
            assert app._exit
        break  # the second size is only for the layout check below
    # second size: layout only, on a fresh app
    store2 = RoomStore(TMP / "rooms_ui2.json")
    for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha")):
        store2.add(room)
    app2 = LiveRecorderApp(h.application(store2, PATHS))
    async with app2.run_test(size=(120, 30)) as pilot:
        await settle(pilot, 0.6)
        buttons = list(app2.query("#toolbar Button"))
        assert all(b.region.right <= 120 for b in buttons), [(b.id, b.region) for b in buttons]
        shot(app2, "13_dashboard_120")
        await pilot.press("q")
        await settle(pilot, 0.3)
        await pilot.click("#confirm")
        for _ in range(200):
            await asyncio.sleep(0.1)
            if app2._exit:
                break
    print("dashboard OK")


test_storage()
test_monitor()
test_start_while_closing()
test_feed_and_backoff()
test_stop_during_probe_never_records()
with mock.patch.object(ui_module.webbrowser, "open", lambda url, *a, **k: opened.append(url) or True):
    asyncio.run(test_dashboard())
print("LIVE UI FEATURES OK")
