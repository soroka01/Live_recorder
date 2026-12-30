"""Sandbox for Live_recorder tests: a copy of the package whose recordings folder (config.json) points inside the sandbox."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Sandboxes and screenshots go here, never into the project. LIVE_TEST_SANDBOX moves the folder (so that two runs can go at once).
WORK = Path(os.environ.get("LIVE_TEST_SANDBOX") or Path(tempfile.gettempdir()) / "live_tests")
WORK.mkdir(parents=True, exist_ok=True)
PROJECT = Path(__file__).resolve().parent.parent
SANDBOX = WORK / "live_sandbox"
# The tests were written when the program spoke Russian and compare its Russian words: every suite runs the program in Russian (the
# language of its config.json too, for the child processes). A test of English says so itself: `with use_language("en"):`.
TEST_LANGUAGE = "ru"
RECORDINGS = SANDBOX / "recordings"
# What a child Python process gets, so that what it prints (Russian messages) reads the same in any console of the environment.
UTF8_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def build_sandbox() -> Path:
    if SANDBOX.exists():
        shutil.rmtree(SANDBOX, ignore_errors=True)
    SANDBOX.mkdir(parents=True)
    RECORDINGS.mkdir()
    shutil.copytree(PROJECT / "live_recorder", SANDBOX / "live_recorder", ignore=shutil.ignore_patterns("__pycache__"))
    write_sandbox_config(SANDBOX, RECORDINGS)
    sys.path.insert(0, str(SANDBOX))
    pin_language()
    return SANDBOX


def pin_language() -> None:
    """Russian for the whole process, before any module of the program is imported: the language is also pinned against the
    settings that a test builds by hand (`AppSettings()` says English, and `Application` would switch the program to it).
    `i18n.set_language_for_real` is the unpinned function, for the suite that tests the switching itself."""
    from live_recorder import i18n

    if hasattr(i18n, "set_language_for_real"):
        return
    real = i18n.set_language
    i18n.set_language_for_real = real
    i18n.set_language = lambda value=None: real(TEST_LANGUAGE)
    real(TEST_LANGUAGE)


def write_sandbox_config(sandbox: Path, recordings: Path) -> None:
    """The settings that keep a test inside its sandbox: recordings go to `recordings`, the Chrome profile is not read, and the
    disk guard is off (a test must not depend on how much room the machine's disk has)."""
    (sandbox / "config.json").write_text(
        json.dumps({"language": TEST_LANGUAGE, "output_root": str(recordings), "auth": {"chrome_cookies": False}, "disk": {"min_free_gb": 0}}),
        encoding="utf-8",
    )


def paths(root: Path | None = None, recordings: Path | None = None):
    """The AppPaths of a test: the sandbox (or `root`, the test's own folder) with the recordings in the sandbox's recordings
    (or in `recordings`)."""
    from live_recorder.core.paths import AppPaths  # the sandbox is on sys.path once build_sandbox() has run

    return AppPaths(root if root is not None else SANDBOX, recordings if recordings is not None else RECORDINGS)


def ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def make_video(path: Path, seconds: int = 3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=15:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def age(path: Path, seconds: float) -> None:
    import os

    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


class FakeUserbot:
    """Stands in for live_recorder.delivery.userbot.Userbot: it is what `userbot_factory(user_settings, chat_id, parallel_parts)` makes."""

    def __init__(self, user_settings=None, chat_id: int = 0, parallel_parts: int = 8) -> None:
        from live_recorder.core.vocabulary import STATE_READY
        from live_recorder.delivery import userbot as tg

        self.tg = tg
        self.state = STATE_READY
        self.error = ""
        self.account_id = 777
        self.account_name = "Test User (@tester)"
        self.chat_title = "Recordings"
        self.premium = True
        self.flood_until = 0.0
        self.parallel_parts = parallel_parts
        self.max_upload_bytes = 4_000_000_000
        self.topics: dict[str, int] = {}
        self.created: list[str] = []
        self.sent: list[dict] = []
        self.next_error: BaseException | None = None
        self.send_delay = 0.0
        self.found: list = []
        self._next_topic = 500
        self.started = False
        self.stopped = False
        self.create_error: BaseException | None = None
        self.titles: dict[int, str] = {}  # topic id -> its title as written (the case); a topic put into `topics` by hand has its key
        self.renamed: list[tuple[int, str]] = []
        self.rename_error: BaseException | None = None
        self.rename_calls = 0
        self.list_calls = 0

    @property
    def ready(self) -> bool:
        from live_recorder.core.vocabulary import STATE_READY

        return self.state == STATE_READY

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def wait_ready(self, timeout=None) -> bool:
        if self.ready:
            return True
        await asyncio.sleep(min(timeout or 0, 0.05))
        return self.ready

    async def list_topics(self) -> dict[str, int]:
        self.list_calls += 1
        return dict(self.topics)

    async def topic_titles(self) -> dict[int, str]:
        self.list_calls += 1
        return {thread: self.titles.get(thread, key) for key, thread in self.topics.items()}

    async def create_topic(self, title: str) -> int:
        if self.create_error:
            raise self.create_error
        self._next_topic += 1
        self.topics[title.strip().casefold()] = self._next_topic
        self.titles[self._next_topic] = title.strip()
        self.created.append(title)
        return self._next_topic

    async def rename_topic(self, thread_id: int, title: str) -> None:
        self.rename_calls += 1
        if self.rename_error is not None:
            raise self.rename_error
        for key in [key for key, thread in self.topics.items() if thread == thread_id]:
            del self.topics[key]
        self.topics[title.strip().casefold()] = thread_id
        self.titles[thread_id] = title.strip()
        self.renamed.append((thread_id, title))

    async def send_video(self, path, *, caption, thread_id, marker, duration, width, height, thumbnail, handle, before_send=None, send_rejected=None) -> int:
        handle.stage = "upload"
        size = path.stat().st_size
        for step in range(4):
            handle.sent = size * (step + 1) // 4
            await asyncio.sleep(self.send_delay)
        if self.next_error is not None and getattr(self.next_error, "stage", "upload") == "upload":
            error, self.next_error = self.next_error, None
            raise error
        handle.stage = "send"
        if before_send:
            before_send()
        await asyncio.sleep(self.send_delay)
        if self.next_error is not None:
            error, self.next_error = self.next_error, None
            raise error
        self.sent.append(
            {"path": path, "caption": caption, "thread_id": thread_id, "marker": marker, "duration": duration,
             "width": width, "height": height, "thumb": thumbnail}
        )
        return 9000 + len(self.sent)

    async def find_uploaded(self, **kwargs):
        return list(self.found)


class StubProbe:
    """Stands in for live_recorder.streaming.probe.BigoProbe: `answer` is a ProbeResult or a function of the room."""

    def __init__(self, answer) -> None:
        self.answer = answer

    def probe(self, room):
        return self.answer(room) if callable(self.answer) else self.answer


class StubRecorder:
    """Stands in for live_recorder.streaming.recorder.StreamRecorder: `record` is a function of (room, stream, stop_event, room_dir)."""

    def __init__(self, record) -> None:
        self.record_with = record

    def record(self, room, stream, stop_event, room_dir) -> int:
        return self.record_with(room, stream, stop_event, room_dir)


def offline_probe() -> StubProbe:
    from live_recorder.streaming.probe import ProbeResult

    return StubProbe(ProbeResult(False, None))


def quiet_monitor_timing(**changes):
    """The monitor's default pauses without the random part: no jitter on the waits and no spread of the first looks, so that
    a test that counts looks or measures gaps gets exactly what it asks for."""
    import dataclasses

    from live_recorder.streaming.monitor import MonitorTiming

    return dataclasses.replace(MonitorTiming(), poll_jitter_fraction=0, start_spread_seconds=0, **changes)


def application(
    store, paths_=None, *, uploads=None, web=None, bot=None, probe=None, recorder=None, user_settings=None, note="",
    userbot_factory=None, media=None, upload_timing=None, web_factory=None, bot_factory=None, disk=None, disk_usage=None,
):
    """The parts of the program (live_recorder.app.Application) for a test: no Chrome cookies, no web dashboard, no uploads and no disk
    guard unless asked for, rooms that are offline unless `probe` says otherwise, and a FakeUserbot instead of Telegram."""
    from live_recorder.app import Application
    from live_recorder.core.settings import AppSettings, AuthSettings, BotSettings, DiskSettings, UploadSettings, WebSettings
    from live_recorder.delivery.telegram_credentials import UserbotAccess

    settings = AppSettings(
        auth=AuthSettings(chrome_cookies=False), uploads=uploads or UploadSettings(enabled=False),
        web=web or WebSettings(enabled=False), bot=bot or BotSettings(), disk=disk or DiskSettings(min_free_gb=0),
    )
    factories = {name: factory for name, factory in (("web_factory", web_factory), ("bot_factory", bot_factory), ("disk_usage", disk_usage)) if factory is not None}
    built = Application(
        paths_ if paths_ is not None else paths(), settings, store, UserbotAccess(user_settings, note),
        probe=probe if probe is not None else offline_probe(), recorder=recorder,
        media=media, userbot_factory=userbot_factory if userbot_factory is not None else FakeUserbot, **factories,
    )
    built.monitor.timing = quiet_monitor_timing()
    if upload_timing is not None:
        built.uploads.timing = upload_timing
    return built


def wait_until(predicate, timeout: float = 15.0, step: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def stop_monitor(monitor, timeout: float = 10.0) -> bool:
    """What a test's tearDown needs of Monitor.stop: every room's thread has ended (checked every 10 ms, not every 250 ms)."""
    monitor.request_stop()
    return wait_until(lambda: not monitor.active(), timeout, 0.01)


async def settle(pilot, seconds: float = 0.4) -> None:
    """Lets the dashboard under test draw what it has to draw and handle the keys that were pressed."""
    await pilot.pause()
    await asyncio.sleep(seconds)
    await pilot.pause()
