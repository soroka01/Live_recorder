from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h
from harness import settle

SANDBOX = h.build_sandbox()
OUT = h.WORK / "live_shots"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*"):
    old.unlink()

from live_recorder.core.settings import UploadSettings  # noqa: E402
from live_recorder.delivery import journal as states  # noqa: E402
from live_recorder.delivery.timing import UploadTiming  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402
from textual.widgets import Static  # noqa: E402

# no network, no Chrome (h.application: offline rooms, cookies off, a FakeUserbot instead of Telegram)

TMP = Path(tempfile.mkdtemp())
PATHS = h.paths(TMP)

VIDEO = SANDBOX / "t.mp4"
h.make_video(VIDEO, 3)


def shot(app, name: str) -> None:
    (OUT / f"{name}.svg").write_text(app.export_screenshot(title=name), encoding="utf-8")


def put(folder: str, session: str, number: int, age_seconds: float) -> Path:
    path = h.RECORDINGS / folder / session / f"{session}-part{number:03d}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(VIDEO.read_bytes())
    h.age(path, age_seconds)
    return path


async def main() -> None:
    store = RoomStore(TMP / "rooms.json")
    for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha"), Room("DEMO04", "Cele")):
        store.add(room)
    put("Bravo demo03", "Old-2026.09.01-10.00.00", 1, 40 * 24 * 3600)      # backlog
    put("Alpha demo02", "New-2026.10.11-01.00.00", 1, 400)            # fresh: goes out by itself
    settings = UploadSettings(enabled=True, min_duration_seconds=1, min_file_bytes=1000)
    application = h.application(
        store, PATHS, uploads=settings, user_settings=object(), upload_timing=UploadTiming(scan_interval_seconds=0.4)
    )
    service = application.uploads

    app = LiveRecorderApp(application)
    async with app.run_test(size=(130, 40)) as pilot:
        await settle(pilot, 0.5)
        for _ in range(150):
            await asyncio.sleep(0.1)
            view = service.view()
            if view.uploaded >= 1:
                break
        view = service.view()
        print("after start:", view.state, "| uploaded", view.uploaded, "| backlog", view.backlog)
        assert view.state == "ready" and view.uploaded == 1 and view.backlog == 1, view
        for _ in range(60):
            await settle(pilot, 0.2)
            bar = str(app.query_one("#telegram-status", Static).render())
            if "отправлено 1" in bar:
                break
        assert "Test User" in bar and "накоплено 1" in bar and "отправлено 1" in bar, bar
        await settle(pilot, 0.6)
        shot(app, "01_dashboard")

        # backlog dialog: Russian-layout key 'г' opens it, confirm requeues the old file
        await pilot.press("г")
        await settle(pilot, 1.0)
        shot(app, "02_backlog_dialog")
        assert len(app.screen_stack) == 2, "backlog dialog is open"
        await pilot.click("#confirm")
        for _ in range(150):
            await asyncio.sleep(0.1)
            if service.view().uploaded >= 2:
                break
        print("after backlog confirm: uploaded", service.view().uploaded)
        assert service.view().uploaded == 2

        # the crash from the report: click the title, Ctrl+C
        await pilot.click("#title", offset=(0, 1))
        await pilot.press("ctrl+c")
        await settle(pilot, 0.5)
        assert len(app.screen_stack) == 2, "Ctrl+C opens the quit dialog instead of crashing"
        await pilot.press("ctrl+c")
        await settle(pilot, 0.2)
        assert len(app.screen_stack) == 2, "a second Ctrl+C does not stack dialogs"
        await pilot.press("escape")
        await settle(pilot, 0.3)

        # a slow upload is running while the user quits: the shutdown screen offers to wait or skip
        service._userbot.send_delay = 10.0  # type: ignore[union-attr]
        slow = put("Cele DEMO04", "Slow-2026.10.11-02.00.00", 1, 400)
        for _ in range(150):
            await asyncio.sleep(0.1)
            if len(service.view().transfers):
                break
        assert len(service.view().transfers) == 1
        shot(app, "03_uploading")
        await pilot.press("q")
        await settle(pilot, 0.4)
        await pilot.click("#confirm")
        for _ in range(100):
            await asyncio.sleep(0.1)
            buttons = app.screen.query("#skip-uploads")
            if buttons and buttons.first().display:
                break
        shot(app, "04_shutdown_waiting_for_upload")
        assert app.screen.query_one("#skip-uploads").display, "the 'don't wait' button appears during the upload stage"
        await pilot.click("#skip-uploads")
        for _ in range(200):
            await asyncio.sleep(0.1)
            if app._exit:
                break
        assert app._exit
    check = states.UploadJournal(PATHS.journal_file)
    record = check.get(slow)
    print("slow file:", record.state, "attempts", record.attempts)
    assert record.state in (states.PENDING, states.UNCERTAIN), record.state
    assert service._thread is not None and not service._thread.is_alive(), "uploader thread has stopped"
    check.close()
    print("exit code:", app.return_code)


asyncio.run(main())
print("LIVE TUI OK")
