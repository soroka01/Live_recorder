"""Direct tests of the small modules that had none of their own: the resource meter, the caches of the BIGO sign-in, the
Telegram credentials and the console sign-in, the import of existing folders, the log set-up, the request channel's retry and
the folder buttons. (Every value that looks like a secret in here is made up.)"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

SANDBOX = h.build_sandbox()
shutil.copy(h.PROJECT / "main.py", SANDBOX / "main.py")

import main as live_main  # noqa: E402  (the copy in the sandbox)
from telethon import errors  # noqa: E402

from live_recorder import backend as backend_module, usage  # noqa: E402
from live_recorder.bot.timing import BotTiming  # noqa: E402
from live_recorder.control.channel import ControlChannel  # noqa: E402
from live_recorder.control.timing import ControlTiming  # noqa: E402
from live_recorder.core import paths as paths_module, settings as settings_module  # noqa: E402
from live_recorder.core.atomic import FileBusyError, write_atomic  # noqa: E402
from live_recorder.core.logging_setup import LOG, setup_logging  # noqa: E402
from live_recorder.core.paths import AppPaths  # noqa: E402
from live_recorder.core.settings import DEFAULT_PORT, AppSettings, AuthSettings, DiskSettings, UploadSettings, WebSettings  # noqa: E402
from live_recorder.i18n import Msg  # noqa: E402
from live_recorder.delivery import telegram_login  # noqa: E402
from live_recorder.delivery.timing import UploadTiming  # noqa: E402
from live_recorder.delivery.telegram_credentials import (  # noqa: E402
    PLACEHOLDER_PREFIX, TelegramUserSettings, load_telegram_credentials, load_user_settings, load_userbot_access,
)
from live_recorder.rooms import Room, RoomStore, import_existing_folders  # noqa: E402
from live_recorder.streaming import auth  # noqa: E402
from live_recorder.web.console import WebTiming  # noqa: E402


class TempFolder(unittest.TestCase):
    """A fresh folder for each test."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)


# ---- usage.py ----------------------------------------------------------------------------------------------


class ProcessTreeTests(unittest.TestCase):
    def tree(self):
        return [
            usage._Process(1, 0, "main.exe"), usage._Process(2, 1, "ffmpeg.exe"), usage._Process(3, 2, "helper.exe"),
            usage._Process(4, 1, "other.exe"), usage._Process(9, 0, "unrelated.exe"), usage._Process(10, 9, "unrelated-child.exe"),
        ]

    def test_a_process_and_everything_it_started_however_deep(self) -> None:
        self.assertEqual({p.pid for p in usage.descendants(self.tree(), 1)}, {1, 2, 3, 4})
        self.assertEqual({p.pid for p in usage.descendants(self.tree(), 2)}, {2, 3})
        self.assertEqual({p.pid for p in usage.descendants(self.tree(), 9)}, {9, 10})

    def test_a_process_that_is_not_there_has_no_descendants_of_its_own(self) -> None:
        self.assertEqual(usage.descendants(self.tree(), 777), [])
        self.assertEqual({p.pid for p in usage.descendants([usage._Process(5, 777, "orphan.exe")], 777)}, {5})

    def test_a_reused_pid_cannot_make_the_walk_circular(self) -> None:
        circular = [usage._Process(5, 6, "a.exe"), usage._Process(6, 5, "b.exe")]
        found = usage.descendants(circular, 5)
        self.assertEqual(sorted(p.pid for p in found), [5, 6], "each process once")


class ResourceMeterTests(unittest.TestCase):
    def spawn(self, command: list[str]) -> subprocess.Popen:
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_the_memory_of_the_program_is_a_number(self) -> None:
        memory = usage.process_memory_bytes()
        self.assertIsInstance(memory, int)
        self.assertGreater(memory, 10_000_000, "a Python process is bigger than 10 MB")

    def test_the_first_sample_is_empty_and_the_second_has_numbers(self) -> None:
        meter = usage.ResourceMeter()
        self.assertIsNone(meter.usage)
        self.assertIsNone(meter.sample(), "a rate needs two points")
        time.sleep(0.3)
        second = meter.sample()
        self.assertIsNotNone(second)
        for key in ("cpu", "cpu_ffmpeg"):
            self.assertIsInstance(second[key], float)
            self.assertGreaterEqual(second[key], 0.0)
            self.assertLessEqual(second[key], 100.0)
        self.assertGreater(second["memory"], 10_000_000)

    def test_a_busy_child_of_the_program_is_counted(self) -> None:
        meter = usage.ResourceMeter()
        meter.sample()
        child = self.spawn([sys.executable, "-c", "while True: pass"])
        self.assertTrue(h.wait_until(lambda: child.pid in {p.pid for p in usage.descendants(usage._processes(), os.getpid())}, 10))
        one_core = 100.0 / (os.cpu_count() or 1)
        for _ in range(3):  # a window of one second on a machine that is busy with other things may miss the child's share: look again
            time.sleep(1.0)
            measured = meter.sample()
            if measured["cpu"] > one_core * 0.3:
                break
        self.assertGreater(measured["cpu"], one_core * 0.3, "a process that burns a core is part of the program's load")
        self.assertEqual(measured["cpu_ffmpeg"], 0.0, "and it is not ffmpeg")

    def test_ffmpeg_is_told_apart_by_its_name(self) -> None:
        meter = usage.ResourceMeter()
        meter.sample()
        self.spawn([h.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x480:rate=1000", "-f", "null", "-"])
        time.sleep(1.2)
        measured = meter.sample()
        self.assertGreater(measured["cpu_ffmpeg"], 0.0, "the encoder's share is reported on its own")
        self.assertGreaterEqual(measured["cpu"], measured["cpu_ffmpeg"])

    def test_a_process_that_vanishes_between_the_list_and_the_question_is_not_an_error(self) -> None:
        gone = [usage._Process(os.getpid(), 0, "python.exe"), usage._Process(0xFFFFFF0, os.getpid(), "ffmpeg.exe")]
        meter = usage.ResourceMeter()
        with mock.patch.object(usage, "_processes", lambda: gone):
            self.assertIsNone(meter.sample())
            time.sleep(0.2)
            measured = meter.sample()
        self.assertIsNotNone(measured)
        self.assertEqual(measured["cpu_ffmpeg"], 0.0)

    def test_the_thread_keeps_the_latest_numbers_and_survives_a_failure(self) -> None:
        meter = usage.ResourceMeter()
        with mock.patch.object(usage, "SAMPLE_SECONDS", 0.1):
            meter.start()
            try:
                self.assertTrue(h.wait_until(lambda: meter.usage is not None, 10), "the numbers appear after two samples")
            finally:
                meter.stop()
            self.assertIsNone(meter._thread)
            broken = usage.ResourceMeter()
            calls: list[int] = []

            def failing():
                calls.append(1)
                raise RuntimeError("no counters")

            broken.sample = failing  # type: ignore[method-assign]
            with self.assertLogs("live_recorder", "ERROR") as logged:
                broken.start()
                try:
                    self.assertTrue(h.wait_until(lambda: len(calls) >= 2, 10), "it tries again")
                finally:
                    broken.stop()
            self.assertEqual(len(logged.records), 1, "the traceback is logged once, not at every failure")
            self.assertIsNone(broken.usage)


class LagMeterTests(unittest.TestCase):
    """The scheduling-delay meter, on a clock that only moves when the test moves it."""

    class Clock:
        def __init__(self, late: list[float]) -> None:
            self.now = 1000.0
            self.late = list(late)  # how much later than asked each sleep returns
            self.asked: list[float] = []

        def monotonic(self) -> float:
            return self.now

        def wait(self, seconds: float) -> bool:
            if not self.late:
                return True  # the meter has been stopped
            self.asked.append(seconds)
            self.now += seconds + self.late.pop(0)
            return False

    def run_on_clock(self, late: list[float], **options) -> tuple[usage.LagMeter, "LagMeterTests.Clock"]:
        clock = self.Clock(late)
        meter = usage.LagMeter(clock=clock.monotonic, wait=clock.wait, **options)
        meter._run()  # the loop of the thread, on this thread: it ends when the clock says "stopped"
        return meter, clock

    def test_nothing_is_reported_before_the_first_measurement(self) -> None:
        self.assertEqual(usage.LagMeter().snapshot(), {"lag_ms": None, "lag_max_ms": None})

    def test_the_95th_percentile_and_the_worst_overrun_of_the_sleeps(self) -> None:
        # 100 sleeps: ninety-four on time, then 0.01 s ... 0.05 s late, and one 2 s stall: p95 is the 95th of the sorted overruns
        late = [0.0] * 94 + [0.01, 0.02, 0.03, 0.04, 0.05] + [2.0]
        meter, clock = self.run_on_clock(late)
        self.assertEqual(set(clock.asked), {0.1}, "it sleeps a tenth of a second at a time")
        self.assertEqual(len(clock.asked), 100)
        snapshot = meter.snapshot()
        self.assertEqual(snapshot["lag_max_ms"], 2000.0)
        self.assertEqual(snapshot["lag_ms"], 10.0, "the 95th of 100 is the first of the late ones: a single stall does not move it")

    def test_a_steady_delay_is_what_the_percentile_shows(self) -> None:
        meter, _ = self.run_on_clock([0.03] * 50)
        self.assertEqual(meter.snapshot(), {"lag_ms": 30.0, "lag_max_ms": 30.0})

    def test_a_wait_that_ends_early_is_not_a_negative_delay(self) -> None:
        meter, _ = self.run_on_clock([-0.05, -0.05])
        self.assertEqual(meter.snapshot(), {"lag_ms": 0.0, "lag_max_ms": 0.0})

    def test_only_the_last_minute_is_kept(self) -> None:
        # a 5 s stall, then 70 s of quiet sleeps (700 of them): the stall is out of the window and the numbers forget it
        meter, _ = self.run_on_clock([5.0] + [0.0] * 700)
        self.assertEqual(meter.snapshot(), {"lag_ms": 0.0, "lag_max_ms": 0.0})
        self.assertLessEqual(len(meter._overruns), 601)
        meter, _ = self.run_on_clock([5.0] + [0.0] * 300)  # 30 s later the stall is still in
        self.assertEqual(meter.snapshot()["lag_max_ms"], 5000.0)

    def test_the_thread_starts_with_the_meter_and_stops_with_it_at_once(self) -> None:
        meter = usage.ResourceMeter()
        meter.lag.interval = 0.02
        meter.start()
        try:
            thread = meter.lag._thread
            self.assertIsNotNone(thread)
            self.assertTrue(thread.daemon)
            self.assertEqual(thread.name, "lag-meter")
            self.assertTrue(h.wait_until(lambda: meter.lag.snapshot()["lag_ms"] is not None, 5), "it measures")
            self.assertLess(meter.lag.snapshot()["lag_max_ms"], 1000, "an idle test process is not a second late")
        finally:
            began = time.monotonic()
            meter.stop()
        self.assertLess(time.monotonic() - began, 1.0, "stop does not wait for the next sleep to end")
        self.assertFalse(thread.is_alive())
        self.assertIsNone(meter.lag._thread)
        meter.stop()  # again: harmless
        meter.start()
        self.assertIsNone(meter.lag._thread, "a stopped meter is not started again")

    def test_a_slow_sleep_is_waited_out_by_stop_only_up_to_its_timeout(self) -> None:
        release = threading.Event()
        meter = usage.LagMeter(wait=lambda seconds: (release.wait(10), False)[1])  # a sleep that never ends by itself
        meter.start()
        try:
            began = time.monotonic()
            meter.stop()
            self.assertLess(time.monotonic() - began, 5.0, "the join has a timeout: the exit is never held up")
        finally:
            release.set()

    def test_the_numbers_go_into_the_process_data_beside_the_load(self) -> None:
        meter = usage.ResourceMeter()
        meter.sample = lambda: {"cpu": 1.0, "cpu_ffmpeg": 0.5, "memory": 123}  # type: ignore[method-assign]
        meter.lag.note(1000.0, 0.25)
        meter.lag.note(1000.1, 0.05)
        self.assertEqual(
            meter._measure(), {"cpu": 1.0, "cpu_ffmpeg": 0.5, "memory": 123, "lag_ms": 250.0, "lag_max_ms": 250.0}
        )
        meter.sample = lambda: None  # type: ignore[method-assign]
        self.assertIsNone(meter._measure(), "no load rate yet: as before, nothing is shown")


# ---- streaming/auth.py -------------------------------------------------------------------------------------


class Clock:
    """A clock for the caches of auth.py: `now` only moves when the test moves it; `sleep` is recorded, not slept."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def install(self, case: unittest.TestCase) -> None:
        patcher = mock.patch.object(auth, "time", self)
        patcher.start()
        case.addCleanup(patcher.stop)


class ChromeCookiesCacheTests(unittest.TestCase):
    SECRET = "secret-value-42"

    def setUp(self) -> None:
        self.clock = Clock()
        self.clock.install(self)
        self.calls = 0
        self.outcome: object = [{"name": "uid", "value": self.SECRET}]

        def chrome(domains):
            self.calls += 1
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome

        patcher = mock.patch.object(auth, "rookie_cookies", types.SimpleNamespace(chrome=chrome))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_load_is_kept_for_the_ttl_and_then_read_again(self) -> None:
        cookies = auth.ChromeCookies()
        self.assertEqual(len(cookies.get()), 1)
        self.clock.now += auth.ChromeCookies.TTL - 1
        cookies.get()
        self.assertEqual(self.calls, 1, "still inside the TTL")
        self.clock.now += 2
        self.outcome = [{"name": "uid", "value": self.SECRET}, {"name": "sid", "value": "another-fake"}]
        self.assertEqual(len(cookies.get()), 2, "past the TTL the profile is read again")
        self.assertEqual(self.calls, 2)

    def test_a_profile_without_bigo_cookies_is_not_read_at_every_probe(self) -> None:
        self.outcome = []
        cookies = auth.ChromeCookies()
        self.assertEqual(cookies.get(), [])
        cookies.get()
        cookies.get()
        self.assertEqual(self.calls, 1)
        self.assertEqual(cookies.status(), "! Chrome: cookies доменов Bigo не найдены · публичные эфиры продолжат записываться")

    def test_after_a_failure_the_next_try_waits_and_then_a_success_clears_the_complaint(self) -> None:
        self.outcome = RuntimeError("boom")
        cookies = auth.ChromeCookies()
        with self.assertLogs("live_recorder", "WARNING"):
            self.assertEqual(cookies.get(), [])
        self.assertEqual(cookies.status(), "! Chrome: RuntimeError · публичные эфиры продолжат записываться")
        self.clock.now += auth.ChromeCookies.RETRY_AFTER_ERROR - 1
        cookies.get()
        self.assertEqual(self.calls, 1, "no new try before the pause is over")
        self.clock.now += 2
        self.outcome = [{"name": "uid", "value": self.SECRET}]
        self.assertEqual(len(cookies.get()), 1, "the retry succeeds")
        self.assertEqual(self.calls, 2)
        self.assertEqual(cookies.status(), "● Chrome подключён · cookies Bigo: 1")

    def test_a_failed_refresh_keeps_the_old_cookies_and_says_so(self) -> None:
        cookies = auth.ChromeCookies()
        cookies.get()
        self.clock.now += auth.ChromeCookies.TTL + 1
        self.outcome = RuntimeError("share-locked database")
        with self.assertLogs("live_recorder", "WARNING"):
            self.assertEqual(len(cookies.get()), 1)
        self.assertEqual(cookies.status(), "● Chrome подключён · cookies Bigo: 1 (обновить не удалось: файл Cookies занят Chrome)")

    def test_the_status_and_the_log_never_carry_a_cookie_value(self) -> None:
        cookies = auth.ChromeCookies()
        texts = [cookies.status()]
        cookies.get()
        texts.append(cookies.status())
        self.clock.now += auth.ChromeCookies.TTL + 1
        self.outcome = RuntimeError(f"cannot read {self.SECRET}")  # even an error that quotes a value is reduced to its type
        with self.assertLogs("live_recorder", "DEBUG") as logged:
            cookies.get()
        texts.append(cookies.status())
        texts.extend(logged.output)
        self.assertEqual(len(texts), 3 + len(logged.output))
        for text in texts:
            self.assertNotIn(self.SECRET, text)

    def test_when_it_is_switched_off_the_profile_is_never_read(self) -> None:
        cookies = auth.ChromeCookies(enabled=False)
        self.assertEqual(cookies.get(), [])
        self.assertEqual(self.calls, 0)
        self.assertEqual(cookies.status(), "○ Cookies Chrome выключены (auth.chrome_cookies) · публичные эфиры записываются")

    def test_with_the_default_settings_the_profile_is_never_read(self) -> None:
        cookies = auth.ChromeCookies(AuthSettings().chrome_cookies)
        self.assertEqual(cookies.get(), [])
        self.assertEqual(self.calls, 0)
        self.assertTrue(cookies.status().startswith("○ Cookies Chrome выключены"))

    def test_an_interrupt_during_a_load_does_not_leave_the_cache_stuck_loading(self) -> None:
        self.outcome = KeyboardInterrupt()
        cookies = auth.ChromeCookies()
        with self.assertRaises(KeyboardInterrupt):
            cookies.get()
        self.outcome = [{"name": "uid", "value": self.SECRET}]
        self.assertEqual(len(cookies.get()), 1, "the next call loads instead of waiting for a load that is gone")


class TokenCacheTests(unittest.TestCase):
    class Plugin:
        def __init__(self, outcomes: list) -> None:
            self.outcomes = outcomes
            self.calls = 0

        def _get_token(self) -> str:
            self.calls += 1
            outcome = self.outcomes.pop(0) if self.outcomes else f"token-{self.calls}"
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    def setUp(self) -> None:
        self.clock = Clock()
        self.clock.install(self)
        logging.getLogger("live_recorder").addFilter(self.quiet)
        self.addCleanup(logging.getLogger("live_recorder").removeFilter, self.quiet)

    @staticmethod
    def quiet(record: logging.LogRecord) -> bool:
        return record.levelno < logging.WARNING  # the warnings and errors of the failures below are not for the console

    def test_a_token_is_shared_until_its_ttl_is_over(self) -> None:
        cache, plugin = auth.TokenCache(), self.Plugin([])
        self.assertEqual(cache.get(plugin), "token-1")
        self.clock.now += auth.TokenCache.TTL - 1
        self.assertEqual(cache.get(plugin), "token-1")
        self.assertEqual(plugin.calls, 1)
        self.clock.now += 2
        self.assertEqual(cache.get(plugin), "token-2")

    def test_a_failed_request_is_repeated_after_the_delays_within_one_call(self) -> None:
        cache, plugin = auth.TokenCache(), self.Plugin([RuntimeError("one"), RuntimeError("two"), "third-time-lucky"])
        self.assertEqual(cache.get(plugin), "third-time-lucky")
        self.assertEqual(plugin.calls, 3)
        self.assertEqual(self.clock.slept, [1, 3], "no delay before the first try, then the pauses of RETRY_DELAYS")

    def test_when_every_try_fails_the_last_error_is_raised_and_the_issue_pauses(self) -> None:
        cache = auth.TokenCache()
        plugin = self.Plugin([RuntimeError("a"), RuntimeError("b"), ValueError("the last one")])
        with self.assertRaises(auth.TokenUnavailable) as caught:
            cache.get(plugin)
        self.assertIsInstance(caught.exception.__cause__, ValueError)
        self.assertEqual(str(caught.exception.__cause__), "the last one")
        calls = plugin.calls
        with self.assertRaises(auth.TokenUnavailable) as paused:
            cache.get(plugin)
        self.assertIn("на паузе", str(paused.exception))
        self.assertEqual(plugin.calls, calls, "the paused cache does not ask BIGO")
        self.clock.now += auth.TokenCache.PAUSE_AFTER_FAILURE + 1
        self.assertEqual(cache.get(plugin), f"token-{calls + 1}", "after the pause it asks again")

    def test_the_pause_doubles_while_every_round_is_refused_up_to_a_limit_and_a_token_resets_it(self) -> None:
        cache = auth.TokenCache()
        plugin = self.Plugin([RuntimeError("no")] * 100)
        seen = []
        for _ in range(5):
            with self.assertRaises(auth.TokenUnavailable):
                cache.get(plugin)
            with self.assertRaises(auth.TokenUnavailable) as paused:
                cache.get(plugin)
            seen.append(int("".join(ch for ch in str(paused.exception) if ch.isdigit())))  # "paused for another N s" (read back from the text)
            self.clock.now += auth.TokenCache.MAX_PAUSE + 1
        self.assertEqual(seen, [60, 120, 120, 120, 120], "60 s, doubled for each refused round, never above MAX_PAUSE")
        plugin.outcomes.clear()  # the next try succeeds
        self.assertTrue(cache.get(plugin).startswith("token-"))
        self.assertEqual(cache._refused_rounds, 0)

    def test_a_refused_token_is_dropped_and_only_that_token(self) -> None:
        cache, plugin = auth.TokenCache(), self.Plugin([])
        token = cache.get(plugin)
        cache.invalidate("some-other-token")
        self.assertEqual(cache.get(plugin), token, "another token is not ours to drop")
        cache.invalidate(token)
        self.assertEqual(cache.get(plugin), "token-2")


# ---- delivery/telegram_credentials.py ----------------------------------------------------------------------


class TelegramCredentialsTests(TempFolder):
    FAKE_HASH = "fake-hash-for-tests"

    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TG_API_ID", None)
        os.environ.pop("TG_API_HASH", None)

    def write(self, name: str, content) -> Path:
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")
        return path

    def test_the_settings_themselves_come_first(self) -> None:
        os.environ["TG_API_ID"], os.environ["TG_API_HASH"] = "999", "from-the-environment"
        got = load_user_settings({"api_id": 12345, "api_hash": self.FAKE_HASH}, self.base)
        self.assertEqual((got.api_id, got.api_hash), (12345, self.FAKE_HASH))

    def test_the_environment_fills_what_the_settings_do_not_say(self) -> None:
        os.environ["TG_API_ID"], os.environ["TG_API_HASH"] = "4242", self.FAKE_HASH
        got = load_user_settings({}, self.base)
        self.assertEqual((got.api_id, got.api_hash), (4242, self.FAKE_HASH))
        os.environ.pop("TG_API_HASH")
        with self.assertRaises(ValueError):
            load_user_settings({"api_id": 5}, self.base)  # half of a pair is nothing

    def test_a_placeholder_is_not_a_value(self) -> None:
        placeholders = {"api_id": f"{PLACEHOLDER_PREFIX}API_ID_HERE", "api_hash": f"{PLACEHOLDER_PREFIX}API_HASH_HERE"}
        with self.assertRaises(ValueError) as caught:
            load_user_settings(placeholders, self.base)
        self.assertIn("не заданы", str(caught.exception))
        os.environ["TG_API_ID"], os.environ["TG_API_HASH"] = "77", self.FAKE_HASH
        got = load_user_settings(placeholders, self.base)
        self.assertEqual((got.api_id, got.api_hash), (77, self.FAKE_HASH), "the environment replaces a placeholder")

    def test_the_id_must_be_a_whole_number(self) -> None:
        with self.assertRaises(ValueError) as caught:
            load_user_settings({"api_id": "twelve", "api_hash": self.FAKE_HASH}, self.base)
        self.assertEqual(str(caught.exception), "telegram.api_id должен быть целым числом")

    def test_the_session_file_is_taken_from_the_folder_of_the_program(self) -> None:
        pair = {"api_id": 1, "api_hash": self.FAKE_HASH}
        self.assertEqual(load_user_settings(pair, self.base).session_path, (self.base / "data" / "telegram").resolve())
        self.assertEqual(load_user_settings({**pair, "session_path": "sessions/main"}, self.base).session_path, (self.base / "sessions" / "main").resolve())
        absolute = self.base / "elsewhere" / "s"
        self.assertEqual(load_user_settings({**pair, "session_path": str(absolute)}, self.base).session_path, absolute)

    def test_a_credentials_file_can_point_to_another_one_and_each_file_is_read_relative_to_itself(self) -> None:
        self.write("deep/outer.json", {"telegram": {"credentials_config_path": "inner.json", "api_hash": self.FAKE_HASH}})
        self.write("deep/inner.json", {"api_id": 31337, "api_hash": "overridden-by-the-outer-file"})
        got = load_user_settings({"credentials_config_path": "deep/outer.json"}, self.base)
        self.assertEqual((got.api_id, got.api_hash), (31337, self.FAKE_HASH), "the nearer file wins what both say")

    def test_the_chain_only_fills_what_is_still_missing(self) -> None:
        self.write("creds.json", {"api_id": 1, "api_hash": "from-the-file"})
        got = load_user_settings({"api_hash": self.FAKE_HASH, "credentials_config_path": "creds.json"}, self.base)
        self.assertEqual((got.api_id, got.api_hash), (1, self.FAKE_HASH), "the hash of the settings is kept, the id comes from the file")

    def test_two_files_that_point_at_each_other_are_refused(self) -> None:
        self.write("a.json", {"telegram": {"credentials_config_path": "b.json"}})
        self.write("b.json", {"telegram": {"credentials_config_path": "a.json"}})
        with self.assertRaises(ValueError) as caught:
            load_telegram_credentials(self.base / "a.json")
        self.assertIn("по кругу", str(caught.exception))

    def test_the_access_of_the_uploader_says_why_there_is_none(self) -> None:
        paths = h.paths(self.base)
        missing = load_userbot_access(UploadSettings(enabled=True, chat_id=-100, telegram={"credentials_config_path": "nowhere.json"}), paths)
        self.assertIsNone(missing.user_settings)
        self.assertTrue(missing.note, "a file that is not there is a reason, not a crash")
        found = load_userbot_access(UploadSettings(enabled=True, chat_id=-100, telegram={"api_id": 9, "api_hash": self.FAKE_HASH}), paths)
        self.assertEqual((found.user_settings.api_id, found.note), (9, ""))
        self.assertNotIn(self.FAKE_HASH, repr(found.note))


# ---- main.sign_in_to_telegram and telegram_login ---------------------------------------------------------------


class ConsoleSignInTests(TempFolder):
    PAIR = {"api_id": 1, "api_hash": "fake-hash-for-tests"}

    def run_sign_in(self, settings: UploadSettings, answer, *, tty: bool | None):
        """main.sign_in_to_telegram with `sign_in_if_needed` replaced; returns (access, what it was called with, what it printed)."""
        calls: list[tuple] = []

        def fake(user_settings, say=print, *, attempts=10):
            calls.append((user_settings, attempts))
            return answer

        stdin = None if tty is None else types.SimpleNamespace(isatty=lambda: tty)
        out = io.StringIO()
        with mock.patch.object(live_main, "sign_in_if_needed", fake), mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(out):
            access = live_main.sign_in_to_telegram(settings, h.paths(self.base))
        return access, calls, out.getvalue()

    def test_a_signed_in_user_is_named_and_the_credentials_go_on(self) -> None:
        access, calls, text = self.run_sign_in(UploadSettings(enabled=True, chat_id=-100, telegram=self.PAIR), (True, "Test User (@tester)"), tty=True)
        self.assertEqual(access.user_settings, calls[0][0])
        self.assertEqual(access.user_settings.api_id, 1)
        self.assertIn("Проверяю вход в Telegram", text)
        self.assertIn("Telegram: вошёл как Test User (@tester)", text)

    def test_at_a_console_the_qr_code_may_be_asked_for_and_without_one_it_is_not(self) -> None:
        settings = UploadSettings(enabled=True, chat_id=-100, telegram=self.PAIR)
        attempts = {}
        for name, tty in (("console", True), ("pipe", False), ("no stdin", None)):
            _, calls, _ = self.run_sign_in(settings, (True, "x"), tty=tty)
            attempts[name] = calls[0][1]
        self.assertEqual(attempts, {"console": 10, "pipe": 0, "no stdin": 0})

    def test_a_sign_in_that_did_not_happen_does_not_stop_the_recording(self) -> None:
        settings = UploadSettings(enabled=True, chat_id=-100, telegram=self.PAIR)
        access, _, text = self.run_sign_in(settings, (False, "вход в Telegram пропущен"), tty=True)
        self.assertIsNotNone(access.user_settings, "the uploader is kept: it signs in later")
        self.assertIn("вход в Telegram пропущен. Запись работает, отправка начнётся после входа.", text)

    def test_no_credentials_means_no_uploads_and_a_note(self) -> None:
        settings = UploadSettings(enabled=True, chat_id=-100, telegram={})
        access, calls, text = self.run_sign_in(settings, (True, "x"), tty=True)
        self.assertIsNone(access.user_settings)
        self.assertEqual(calls, [], "no credentials: Telegram is not even asked")
        self.assertIn("Отправка отключена, запись работает.", text)
        self.assertTrue(access.note)

    def test_switched_off_uploads_touch_nothing(self) -> None:
        access, calls, text = self.run_sign_in(UploadSettings(enabled=False, note="выключено в config.json"), (True, "x"), tty=True)
        self.assertEqual((access.user_settings, access.note, calls, text), (None, "выключено в config.json", [], ""))


class FakeClient:
    """A Telethon client for the sign-in: whether the session is authorized, and what happens at every step."""

    def __init__(self, authorized: bool = True) -> None:
        self.authorized = authorized
        self.connect_error: BaseException | None = None
        self.disconnected = False
        self.session = types.SimpleNamespace(saves=0, save=self._save)
        self.qr_logins = 0
        self.qr_waits: list = []  # per login: None (scanned), or the exception qr.wait raises
        self.expires_in = 60
        self.password: str | None = None

    def _save(self) -> None:
        self.session.saves += 1

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def get_me(self):
        return types.SimpleNamespace(first_name="Test", last_name="User", username="tester", id=777)

    async def disconnect(self) -> None:
        self.disconnected = True

    async def qr_login(self):
        self.qr_logins += 1
        outcome = self.qr_waits.pop(0) if self.qr_waits else None
        client = self

        class Qr:
            url = "tg://login?token=fake-token-for-tests"
            expires = datetime.now(timezone.utc) + timedelta(seconds=client.expires_in)

            async def wait(self, timeout=None):
                if outcome is not None:
                    raise outcome
                client.authorized = True

        return Qr()

    async def sign_in(self, password=None) -> None:
        self.password = password
        self.authorized = True


class QrLoginTests(unittest.IsolatedAsyncioTestCase):
    async def login(self, client: FakeClient, attempts: int = 3) -> list[str]:
        said: list[str] = []
        await telegram_login._qr_login(client, said.append, attempts)  # type: ignore[arg-type]
        return said

    async def test_a_scanned_code_saves_the_session_and_shows_the_link_and_the_picture(self) -> None:
        client = FakeClient(authorized=False)
        said = await self.login(client)
        self.assertEqual((client.qr_logins, client.session.saves, client.authorized), (1, 1, True))
        text = "\n".join(said)
        self.assertIn("Отсканируйте QR-код", text)
        self.assertIn("tg://login?token=fake-token-for-tests", text, "the reserve link")
        self.assertGreater(len(said), 10, "and the picture of the code, line by line")

    async def test_an_expired_code_is_replaced_by_a_new_one(self) -> None:
        client = FakeClient(authorized=False)
        client.qr_waits = [asyncio.TimeoutError(), None]
        said = await self.login(client)
        self.assertEqual((client.qr_logins, client.session.saves), (2, 1))
        self.assertIn("Срок действия QR-кода истёк, создаю новый (1/3).", said)

    async def test_the_attempts_are_limited(self) -> None:
        client = FakeClient(authorized=False)
        client.qr_waits = [asyncio.TimeoutError()] * 3
        with self.assertRaises(RuntimeError) as caught:
            await self.login(client, attempts=3)
        self.assertEqual(str(caught.exception), "QR-код истёк, попытки закончились.")
        self.assertEqual(client.qr_logins, 3)

    async def test_a_cloud_password_is_asked_for_without_echo_and_not_kept(self) -> None:
        client = FakeClient(authorized=False)
        client.qr_waits = [errors.SessionPasswordNeededError(None)]
        with mock.patch.object(telegram_login.getpass, "getpass", return_value="made-up-password") as asked:
            await self.login(client)
        self.assertEqual(client.password, "made-up-password")
        self.assertEqual(client.session.saves, 1)
        self.assertIn("ввод скрыт", asked.call_args.args[0])

    async def test_a_flood_wait_is_reported_with_its_length(self) -> None:
        client = FakeClient(authorized=False)
        client.qr_waits = [errors.FloodWaitError(request=None, capture=45)]
        with self.assertRaises(RuntimeError) as caught:
            await self.login(client)
        self.assertEqual(str(caught.exception), "Telegram ограничил вход. Подождите 45 с.")


class SignInIfNeededTests(unittest.TestCase):
    SETTINGS = TelegramUserSettings(1, "fake-hash-for-tests", Path("session"))

    def sign_in(self, client: FakeClient, attempts: int = 10):
        said: list[str] = []
        with mock.patch.object(telegram_login, "new_client", lambda *args, **kwargs: client):
            return telegram_login.sign_in_if_needed(self.SETTINGS, said.append, attempts=attempts), said

    def test_an_authorized_session_just_names_the_user(self) -> None:
        client = FakeClient(authorized=True)
        (ok, text), said = self.sign_in(client)
        self.assertEqual((ok, text), (True, "Test User (@tester)"))
        self.assertEqual(client.qr_logins, 0)
        self.assertTrue(client.disconnected, "the connection is always closed")

    def test_without_a_console_an_unauthorized_session_is_reported_and_no_code_is_shown(self) -> None:
        client = FakeClient(authorized=False)
        (ok, text), said = self.sign_in(client, attempts=0)
        self.assertFalse(ok)
        self.assertIn("сессия не авторизована", text)
        self.assertEqual((client.qr_logins, said), (0, []))

    def test_at_a_console_the_code_is_scanned_and_the_user_named(self) -> None:
        client = FakeClient(authorized=False)
        (ok, text), said = self.sign_in(client)
        self.assertEqual((ok, text, client.qr_logins), (True, "Test User (@tester)", 1))

    def test_no_network_is_a_message_not_an_exception(self) -> None:
        client = FakeClient()
        client.connect_error = ConnectionError("down")
        (ok, text), _ = self.sign_in(client)
        self.assertFalse(ok)
        self.assertEqual(text, "нет связи с Telegram (ConnectionError); подключусь позже")
        self.assertTrue(client.disconnected)

    def test_ctrl_c_skips_the_sign_in(self) -> None:
        client = FakeClient(authorized=False)
        client.qr_waits = [KeyboardInterrupt()]
        (ok, text), _ = self.sign_in(client)
        self.assertEqual((ok, text), (False, "вход в Telegram пропущен"))

    def test_any_other_failure_is_text(self) -> None:
        client = FakeClient()
        client.connect_error = ValueError("api_id is rejected")
        (ok, text), _ = self.sign_in(client)
        self.assertEqual((ok, text), (False, "вход в Telegram не выполнен: api_id is rejected"))


# ---- rooms.import_existing_folders -------------------------------------------------------------------------


class ImportExistingFoldersTests(TempFolder):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.base / "recordings"
        self.store = RoomStore(self.base / "rooms.json")

    def make(self, *names: str) -> None:
        for name in names:
            (self.root / name).mkdir(parents=True, exist_ok=True)

    def test_folders_named_after_a_room_become_rooms(self) -> None:
        self.make("Bravo demo03", "demo02", "Two Words Name room7777")
        added = import_existing_folders(self.store, self.root)
        self.assertEqual(sorted((r.room_id, r.name) for r in added), [("demo02", ""), ("demo03", "Bravo"), ("room7777", "Two Words Name")])
        self.assertEqual({r.key for r in self.store.snapshot()}, {"demo03", "demo02", "room7777"})
        self.assertTrue(all(r.enabled for r in added))

    def test_a_room_that_is_already_listed_is_kept_as_it_is_and_not_returned(self) -> None:
        self.store.add(Room("demo03", "Own Name", favorite=True))
        self.make("Bravo demo03", "newroom1")
        added = import_existing_folders(self.store, self.root)
        self.assertEqual([r.room_id for r in added], ["newroom1"])
        kept = next(r for r in self.store.snapshot() if r.key == "demo03")
        self.assertEqual((kept.name, kept.favorite), ("Own Name", True))
        self.assertEqual(import_existing_folders(self.store, self.root), [], "a second import finds nothing new")

    def test_names_that_cannot_be_a_room_are_left_alone(self) -> None:
        self.make("ab", "!!!", "___", "wow!")
        (self.root / "file1234.txt").write_text("a file is not a folder", encoding="utf-8")
        (self.root / "videos").mkdir()  # a plain word is a valid id, so this one is the single room
        added = import_existing_folders(self.store, self.root)
        self.assertEqual([r.room_id for r in added], ["videos"])

    def test_a_folder_that_ends_in_a_device_name_of_windows_is_a_room_as_it_always_was(self) -> None:
        self.make("Some Folder com1", "Photos nul")
        added = import_existing_folders(self.store, self.root)
        self.assertEqual(sorted((r.room_id, r.name) for r in added), [("com1", "Some Folder"), ("nul", "Photos")])
        self.assertEqual(sorted(r.folder_name for r in added), ["Photos nul", "Some Folder com1"], "the room finds its own folder again")

    def test_the_recordings_folder_is_made_when_it_is_not_there(self) -> None:
        self.assertEqual(import_existing_folders(self.store, self.root), [])
        self.assertTrue(self.root.is_dir())


# ---- core/logging_setup.py ---------------------------------------------------------------------------------


class LogSetupCase(TempFolder):
    """A folder with the paths of an installation, and the global loggers put back as they were after the test."""

    def setUp(self) -> None:
        super().setUp()
        telethon_log = logging.getLogger("telethon")
        saved = (LOG.handlers[:], LOG.level, telethon_log.handlers[:], telethon_log.level)

        def restore() -> None:
            for handler in [*LOG.handlers, *telethon_log.handlers]:
                if handler not in saved[0] and handler not in saved[2]:
                    handler.close()
            LOG.handlers[:], telethon_log.handlers[:] = saved[0], saved[2]
            LOG.setLevel(saved[1])
            telethon_log.setLevel(saved[3])

        self.addCleanup(restore)
        self.paths = h.paths(self.base)


class SetupLoggingTests(LogSetupCase):
    def test_one_rotating_file_handler_with_the_documented_limits(self) -> None:
        setup_logging(self.paths)
        self.assertEqual(len(LOG.handlers), 1)
        handler = LOG.handlers[0]
        self.assertIsInstance(handler, RotatingFileHandler)
        self.assertEqual((handler.maxBytes, handler.backupCount), (10 * 1024 * 1024, 5))
        self.assertEqual(Path(handler.baseFilename), self.paths.log_file)
        self.assertEqual(handler.encoding, "utf-8")
        self.assertEqual(LOG.level, logging.DEBUG)

    def test_telethons_connection_events_go_to_the_same_file(self) -> None:
        setup_logging(self.paths)
        telethon_log = logging.getLogger("telethon")
        self.assertEqual(telethon_log.handlers, LOG.handlers)
        self.assertEqual(telethon_log.level, logging.INFO)

    def test_a_second_call_replaces_the_handler_and_no_line_is_written_twice(self) -> None:
        setup_logging(self.paths)
        first = LOG.handlers[0]
        setup_logging(self.paths)
        self.assertEqual(len(LOG.handlers), 1, "never two handlers for one file")
        self.assertIsNot(LOG.handlers[0], first)
        self.assertEqual(len(logging.getLogger("telethon").handlers), 1)
        first.close()
        LOG.info("a line that must appear once: %s", "marker-7")
        LOG.handlers[0].flush()
        text = self.paths.log_file.read_text(encoding="utf-8")
        self.assertEqual(text.count("marker-7"), 1)
        self.assertEqual(text.count("Live Recorder starting"), 2, "the banner of each call")
        self.assertIn(f"OUTPUT_ROOT={self.paths.output_root}", text)

    def test_the_line_has_the_time_the_level_and_the_thread(self) -> None:
        setup_logging(self.paths)
        LOG.warning("a warning")
        LOG.handlers[0].flush()
        last = self.paths.log_file.read_text(encoding="utf-8").splitlines()[-1]
        self.assertRegex(last, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \| (?i:warning)  \| MainThread \| a warning$")  # (streamlink writes the levels in lower case)


# ---- control: the request channel ---------------------------------------------------------------------------


class SendRequestRetryTests(TempFolder):
    def channel(self, attempts: int) -> ControlChannel:
        return ControlChannel(h.paths(self.base), ControlTiming(replace_attempts=attempts, replace_pause=0.0))

    def flaky_replace(self, failures: int):
        real = Path.replace
        calls: list[Path] = []

        def replace(path, target):
            calls.append(path)
            if len(calls) <= failures:
                raise PermissionError("the dashboard has the file open")
            return real(path, target)

        return replace, calls

    def test_a_request_the_dashboard_holds_open_gets_through_on_a_later_try(self) -> None:
        channel = self.channel(attempts=4)
        replace, calls = self.flaky_replace(failures=2)
        with mock.patch.object(Path, "replace", replace):
            channel.send_request("restart")
        self.assertEqual(len(calls), 3)
        self.assertEqual(channel.paths.request_file.read_text(encoding="utf-8"), "restart")
        self.assertEqual(channel.paths.intent_file.read_text(encoding="utf-8"), "restart")

    def test_when_every_try_fails_the_error_is_raised_but_the_intent_is_already_written(self) -> None:
        channel = self.channel(attempts=3)
        replace, calls = self.flaky_replace(failures=99)
        with mock.patch.object(Path, "replace", replace), self.assertRaises(PermissionError):
            channel.send_request("stop")
        self.assertEqual(len(calls), 3, "exactly the attempts of the timing")
        self.assertEqual(channel.paths.intent_file.read_text(encoding="utf-8"), "stop", "start.bat still knows what was meant")
        self.assertFalse(channel.paths.request_file.exists())


# ---- Backend: the folder buttons ----------------------------------------------------------------------------


class OpenFolderTests(TempFolder):
    def test_the_recordings_folder_is_made_and_opened_by_the_explorer_of_windows(self) -> None:
        # (the folder of one room, its absolute explorer and its fixed error text are in test_web)
        app = h.application(RoomStore(self.base / "rooms.json"), h.paths(self.base, self.base / "not-made-yet"))
        opened: list = []
        with mock.patch.object(backend_module.subprocess, "Popen", lambda cmd, *a, **k: opened.append(cmd)):
            message = app.backend.open_root_folder()
        self.assertEqual(message, "Папка открыта в проводнике")
        self.assertEqual(opened, [[os.path.join(os.environ["SystemRoot"], "explorer.exe"), str(app.paths.output_root)]])
        self.assertTrue(app.paths.output_root.is_dir())

    def test_an_unknown_room_has_no_folder(self) -> None:
        app = h.application(RoomStore(self.base / "rooms.json"), h.paths(self.base))
        with self.assertRaises(backend_module.ActionError):
            app.backend.open_folder("nobody")


# ---- config.example.json against the loader ---------------------------------------------------------------------


class Tracked(dict):
    """A dict from json.loads that notes every key the loader looks at, with the path of the section it belongs to."""

    looked: set[tuple[str, str]] = set()
    path = ""

    def _note(self, key) -> None:
        Tracked.looked.add((self.path, str(key)))

    def get(self, key, default=None):
        self._note(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self._note(key)
        return super().__getitem__(key)

    def __contains__(self, key) -> bool:
        self._note(key)
        return super().__contains__(key)


def tracked_loads(text: str):
    document = json.loads(text, object_hook=Tracked)

    def tag(node: Tracked, path: str) -> None:
        node.path = path
        for key, value in dict.items(node):
            if isinstance(value, Tracked):
                tag(value, f"{path}.{key}" if path else key)

    tag(document, "")
    return document


class ConfigExampleTests(TempFolder):
    EXAMPLE = h.PROJECT / "config.example.json"

    def keys_of(self, document: dict) -> set[tuple[str, str]]:
        found = set()
        for key, value in document.items():
            found.add(("", key))
            if isinstance(value, dict):
                found |= {(key, inner) for inner in value}
        return found

    def keys_the_loader_looks_at(self, document: dict) -> set[tuple[str, str]]:
        (self.base / "config.json").write_text(json.dumps(document), encoding="utf-8")
        Tracked.looked = set()
        patches = [
            mock.patch.object(settings_module, "json", types.SimpleNamespace(loads=tracked_loads)),
            mock.patch.object(paths_module, "json", types.SimpleNamespace(loads=tracked_loads, dumps=json.dumps)),
            mock.patch.dict(os.environ, {"TG_API_ID": "1", "TG_API_HASH": "fake-hash-for-tests"}),
        ]
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            settings = AppSettings.load(self.base / "config.json")
            AppPaths.locate(self.base)
            load_user_settings(settings.uploads.telegram, self.base)  # api_id, api_hash, credentials_config_path, session_path
        return set(Tracked.looked)

    def test_the_example_has_every_key_the_loader_reads_and_no_key_it_ignores(self) -> None:
        example = json.loads(self.EXAMPLE.read_text(encoding="utf-8-sig"))
        # The bot section of the example is off, and a section that is off is not read further: look at it switched on.
        switched_on = copy.deepcopy(example)
        switched_on["bot"].update(enabled=True, token="123456789:AAFakeTokenForTestsOnly_abcdefghijklmnop", owner_id=5)
        looked = self.keys_the_loader_looks_at(example) | self.keys_the_loader_looks_at(switched_on)
        written = self.keys_of(example)
        self.assertEqual(sorted(looked - written), [], "read by the loader, missing from config.example.json")
        self.assertEqual(sorted(written - looked), [], "in config.example.json, ignored by the loader")

    def test_the_example_is_a_working_file_with_placeholders_only(self) -> None:
        text = self.EXAMPLE.read_text(encoding="utf-8-sig")
        example = json.loads(text)
        self.assertTrue(example["telegram"]["api_id"].startswith(PLACEHOLDER_PREFIX))
        self.assertTrue(example["telegram"]["api_hash"].startswith(PLACEHOLDER_PREFIX))
        self.assertTrue(example["bot"]["token"].startswith(PLACEHOLDER_PREFIX))
        settings = AppSettings.load(self.EXAMPLE)
        self.assertEqual((settings.uploads.note, settings.web.note, settings.auth.note), ("", "", ""), "no complaint about its own example")
        self.assertFalse(settings.bot.enabled, "the bot is off until a token is put in")
        self.assertEqual(example["output_root"], "recordings")
        self.assertFalse(example["auth"]["chrome_cookies"], "the profile of Chrome is not read unless the user asks for it")
        self.assertFalse(settings.auth.chrome_cookies)
        self.assertEqual(AppPaths.locate(self.EXAMPLE.parent).output_root, self.EXAMPLE.parent / "recordings")


# ---- the pauses that tests shorten ------------------------------------------------------------------------


class TimingDefaultsTests(unittest.TestCase):
    def test_the_pauses_that_tests_shorten_are_what_they_always_were(self) -> None:
        bot = BotTiming()
        self.assertEqual((bot.notify_tick_seconds, bot.conflict_wait_seconds, bot.retry_delay_seconds, bot.retry_cap_seconds), (2.0, 30.0, 3.0, 60.0))
        uploads = UploadTiming()
        self.assertEqual((uploads.pump_interval_seconds, uploads.clean_next_batch_seconds), (1.0, 1.0))
        self.assertEqual(WebTiming().serve_poll_seconds, 0.5)


# ---- core/atomic.py ----------------------------------------------------------------------------------------------


class WriteAtomicTests(TempFolder):
    def leftovers(self) -> list[str]:
        return sorted(item.name for item in self.base.iterdir())

    def test_text_and_bytes_are_put_in_place_whole_and_no_temporary_file_stays(self) -> None:
        target = self.base / "deep" / "state.json"
        write_atomic(target, '{"a": 1}', temp_suffix=".json.tmp")
        self.assertEqual(target.read_text(encoding="utf-8"), '{"a": 1}')
        write_atomic(target, b"\xef\xbb\xbf{}")
        self.assertEqual(target.read_bytes(), b"\xef\xbb\xbf{}")
        self.assertEqual(sorted(item.name for item in target.parent.iterdir()), ["state.json"])

    def test_a_text_is_written_the_way_write_text_writes_it(self) -> None:
        text = "one\ntwo\nтест"
        plain, atomic = self.base / "plain.txt", self.base / "atomic.txt"
        plain.write_text(text, encoding="utf-8")
        write_atomic(atomic, text)
        self.assertEqual(atomic.read_bytes(), plain.read_bytes())

    def test_the_temporary_file_has_the_name_the_caller_gives_and_a_unique_one_on_request(self) -> None:
        seen: list[str] = []
        real = Path.replace

        def spy(path, target):
            seen.append(path.name)
            return real(path, target)

        with mock.patch.object(Path, "replace", spy):
            write_atomic(self.base / "a.json", "x", temp_suffix=".json.tmp")
            write_atomic(self.base / "b.pid", "x")
            write_atomic(self.base / "c.json", "x", unique=True)
        self.assertEqual(seen[:2], ["a.json.tmp", "b.tmp"])
        self.assertRegex(seen[2], r"^c\.json\..+\.tmp$")

    def test_a_replace_that_is_refused_is_tried_again_and_then_reported_as_a_busy_file(self) -> None:
        sleeps: list[float] = []
        with mock.patch.object(Path, "replace", side_effect=PermissionError("held")) as replace:
            with self.assertRaises(FileBusyError) as caught:
                write_atomic(self.base / "f.json", "new", attempts=4, pause=0.5, sleep=sleeps.append)
        self.assertEqual((replace.call_count, sleeps), (4, [0.5, 0.5, 0.5]))
        self.assertIsInstance(caught.exception, PermissionError, "a caller that handles PermissionError handles this")
        self.assertEqual(self.leftovers(), [], "no temporary file and no half file")

    def test_a_short_refusal_is_survived(self) -> None:
        real, calls = Path.replace, []

        def flaky(path, target):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("held")
            return real(path, target)

        with mock.patch.object(Path, "replace", flaky):
            write_atomic(self.base / "f.json", "new", attempts=5, sleep=lambda seconds: None)
        self.assertEqual((len(calls), (self.base / "f.json").read_text(encoding="utf-8")), (3, "new"))

    def test_the_old_file_survives_any_failure_and_the_temporary_file_does_not(self) -> None:
        target = self.base / "f.json"
        target.write_text("old", encoding="utf-8")
        with mock.patch.object(Path, "replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError) as caught:
                write_atomic(target, "new")
        self.assertNotIsInstance(caught.exception, FileBusyError)
        self.assertEqual((target.read_text(encoding="utf-8"), self.leftovers()), ("old", ["f.json"]))

    def test_the_check_before_the_replace_can_veto_it(self) -> None:
        target = self.base / "f.json"
        target.write_text("old", encoding="utf-8")

        def veto() -> None:
            raise RuntimeError("changed meanwhile")

        with self.assertRaises(RuntimeError):
            write_atomic(target, "new", unique=True, before_replace=veto)
        self.assertEqual((target.read_text(encoding="utf-8"), self.leftovers()), ("old", ["f.json"]))

    def test_the_disk_flush_is_opt_in(self) -> None:
        with mock.patch("os.fsync") as flush:
            write_atomic(self.base / "a.json", "x")
            self.assertEqual(flush.call_count, 0, "the files written every few seconds do not pay for a flush")
            write_atomic(self.base / "b.json", "x", fsync=True)
            write_atomic(self.base / "c.json", b"x", fsync=True, unique=True)
        self.assertEqual(flush.call_count, 2)

    def test_the_small_state_files_are_written_through_it(self) -> None:
        from live_recorder.streaming import pause as pause_module

        paths = h.paths(self.base)
        monitor = types.SimpleNamespace(set_hold=lambda *args, **kwargs: 0, clear_hold=lambda *args: None, add_event=lambda *args: None)
        with mock.patch.object(pause_module, "write_atomic", wraps=pause_module.write_atomic) as wrote:
            pause_module.PauseMode(self.base / "recording_pause.json", monitor).set(True)  # type: ignore[arg-type]
        self.assertEqual(wrote.call_count, 1)
        self.assertEqual(json.loads((self.base / "recording_pause.json").read_text(encoding="utf-8")), {"paused": True})
        ControlChannel(paths).write_status({"phase": "rooms"})
        self.assertEqual(ControlChannel(paths).read_status(), {"phase": "rooms"})
        RoomStore(self.base / "rooms.json").add(Room("atom1", "Atom"))
        self.assertEqual([item["id"] for item in json.loads((self.base / "rooms.json").read_text(encoding="utf-8"))], ["atom1"])
        self.assertFalse(any(item.name.endswith(".tmp") for item in self.base.rglob("*")), "nothing is left behind")

    def test_a_pause_switch_that_cannot_be_written_is_told_and_leaves_no_temporary_file(self) -> None:
        from live_recorder.streaming import pause as pause_module

        monitor = types.SimpleNamespace(set_hold=lambda *args, **kwargs: 0, clear_hold=lambda *args: None, add_event=lambda *args: None)
        mode = pause_module.PauseMode(self.base / "recording_pause.json", monitor)  # type: ignore[arg-type]
        with mock.patch.object(Path, "replace", side_effect=OSError("disk full")), self.assertLogs("live_recorder", "WARNING") as logged:
            self.assertTrue(mode.set(True))
        self.assertTrue(any("recording_pause.json cannot be written" in line for line in logged.output), logged.output)
        self.assertEqual(self.leftovers(), [])


# ---- core/settings.py: numbers that are not numbers, a bad key of the site section, one set of limits ----------------


class SettingsOverflowTests(TempFolder):
    def load(self, text: str) -> AppSettings:
        path = self.base / "config.json"
        path.write_text(text, encoding="utf-8")
        return AppSettings.load(path)

    def test_a_number_too_large_to_convert_never_stops_the_loading(self) -> None:
        keys = (
            ("telegram", "workers"), ("telegram", "parallel_parts"), ("telegram", "upload_limit_bytes"), ("telegram", "chat_id"),
            ("telegram", "min_file_mb"), ("telegram", "min_duration_seconds"), ("telegram", "max_attempts"),
            ("telegram", "reconcile_max_checks"), ("telegram", "reconcile_window_hours"),
            ("web", "port"), ("web", "port_tries"), ("web", "max_previews"), ("web", "preview_clip_seconds"), ("web", "preview_refresh_minutes"),
            ("disk", "min_free_gb"), ("disk", "resume_margin_gb"), ("disk", "favorites_only_free_gb"),
        )
        for number in ("1e999", "-1e999", "Infinity", "-Infinity", "NaN", "1" + "0" * 400):
            for section, key in keys:
                with self.subTest(number=number[:12], key=f"{section}.{key}"):
                    chat = '"chat_id": -100123, ' if section == "telegram" else ""
                    self.assertIsInstance(self.load('{"' + section + '": {' + chat + '"' + key + '": ' + number + "}}"), AppSettings)

    def test_an_overflow_in_the_uploads_names_the_key_and_switches_only_the_uploads_off(self) -> None:
        settings = self.load('{"telegram": {"chat_id": -100123, "workers": 1e999}, "web": {"port": 9000}}')
        self.assertFalse(settings.uploads.enabled)
        self.assertIn("workers", settings.uploads.note)
        self.assertEqual(settings.web.port, 9000)

    def test_a_huge_amount_of_gigabytes_takes_the_default_and_says_so(self) -> None:
        settings = self.load('{"disk": {"min_free_gb": 1' + "0" * 400 + "}}")
        self.assertEqual(settings.disk.min_free_gb, DiskSettings().min_free_gb)
        self.assertIn("disk.min_free_gb", settings.disk.note)

    def test_a_bad_key_of_the_site_section_falls_back_alone(self) -> None:
        web = self.load('{"web": {"enabled": false, "open_browser": true, "port": "abc", "max_previews": 3}}').web
        self.assertEqual((web.enabled, web.open_browser, web.max_previews), (False, True, 3), "the keys that are fine are kept")
        self.assertEqual(web.port, DEFAULT_PORT)
        self.assertIn("web.port", web.note)

    def test_a_port_out_of_range_or_infinite_keeps_the_switch_of_the_site(self) -> None:
        for port in ("80", "70000", "1e999", "null"):
            with self.subTest(port=port):
                web = self.load('{"web": {"enabled": false, "port": ' + port + "}}").web
                self.assertFalse(web.enabled, "the site stays off as the file says")
                self.assertEqual(web.port, DEFAULT_PORT)
                self.assertIn("web.port", web.note)

    def test_the_other_numbers_of_the_site_fall_back_one_by_one(self) -> None:
        web = self.load(
            '{"web": {"port": 9100, "port_tries": "x", "max_previews": 1e999, "preview_clip_seconds": 12, "preview_refresh_minutes": null}}'
        ).web
        defaults = WebSettings()
        self.assertEqual(
            (web.port, web.port_tries, web.max_previews, web.preview_clip_seconds, web.preview_refresh_minutes),
            (9100, defaults.port_tries, defaults.max_previews, 12, defaults.preview_refresh_minutes),
        )
        for key in ("web.port_tries", "web.max_previews", "web.preview_refresh_minutes"):
            self.assertIn(key, web.note)
        self.assertNotIn("web.preview_clip_seconds", web.note)

    def test_the_numbers_that_are_in_range_but_too_large_or_small_are_still_clamped_as_before(self) -> None:
        web = self.load('{"web": {"port_tries": 500, "max_previews": 99, "preview_clip_seconds": -4, "preview_refresh_minutes": 0.1}}').web
        self.assertEqual((web.port_tries, web.max_previews, web.preview_clip_seconds, web.preview_refresh_minutes), (50, 10, 0, 1.0))
        self.assertEqual(web.note, "")

    def test_the_texts_of_the_notes_are_translated(self) -> None:
        from live_recorder.i18n import localize

        settings = self.load('{"web": {"port": 80}, "telegram": {"chat_id": -1, "workers": 9}}')
        self.assertIn("web.port: допустимы значения от 1024 до 65535", localize(settings.web.note, "ru"))
        self.assertIn("web.port must be from 1024 to 65535", localize(settings.web.note, "en"))
        self.assertIn("workers: 1–4, parallel_parts: 1–32", localize(settings.uploads.note, "en"))
        self.assertIsInstance(settings.uploads.note, Msg)

    def test_the_settings_window_takes_the_limits_of_the_loader_and_the_loader_enforces_them(self) -> None:
        from live_recorder.core import settings_schema

        fields = {field.key: field for field in settings_schema.SETTING_FIELDS}
        clamped = {
            "web.max_previews": settings_module.MAX_PREVIEWS_RANGE,
            "web.preview_clip_seconds": settings_module.PREVIEW_CLIP_SECONDS_RANGE,
            "web.preview_refresh_minutes": settings_module.PREVIEW_REFRESH_MINUTES_RANGE,
        }
        for key, (low, high) in clamped.items():
            with self.subTest(key=key):
                self.assertEqual((fields[key].minimum, fields[key].maximum), (low, high))
                name = settings_schema.split_key(key)[1]
                self.assertEqual(fields[key].read(AppSettings.from_document({"web": {name: high}})), high)
                self.assertEqual(fields[key].read(AppSettings.from_document({"web": {name: high + 1}})), high, "the loader clamps at the page's maximum")
                self.assertEqual(fields[key].read(AppSettings.from_document({"web": {name: low - 1}})), low)
        refused = {"telegram.workers": settings_module.WORKERS_RANGE, "telegram.parallel_parts": settings_module.PARALLEL_PARTS_RANGE}
        for key, (low, high) in refused.items():
            with self.subTest(key=key):
                self.assertEqual((fields[key].minimum, fields[key].maximum), (low, high))
                name = settings_schema.split_key(key)[1]
                for value, accepted in ((low, True), (high, True), (low - 1, False), (high + 1, False)):
                    settings = AppSettings.from_document({"telegram": {"chat_id": -1, name: value}})
                    self.assertEqual(settings.uploads.enabled, accepted, (key, value))
                    if accepted:
                        self.assertEqual(fields[key].read(settings), value)


if __name__ == "__main__":
    unittest.main(verbosity=1)
