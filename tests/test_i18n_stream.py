"""The streaming and delivery area in two languages: the statuses and events of the monitor (a recording, an error, a site that
pushes back, both stages of the disk guard, the pause), the status of the Chrome cookies, the reasons and notices of the delivery,
the Telegram userbot and its sign-in, and the notifications of the bot.

The other suites run the program in Russian and compare its Russian words (that is the proof that the Russian output is what it was);
this one looks at English too. A text that is kept (a status, an event, an error) is a `Msg`: it is judged here in each language
(`localize(text, "en")` / `localize(text, "ru")`), a text that is built on the spot is built under `use_language(...)`, and what the
program says in its own language (the bot, the journal, the console sign-in) is judged under `process_language(...)`."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder import i18n  # noqa: E402
from live_recorder.activity import Activity  # noqa: E402
from live_recorder.bot.notifications import NotificationFeed  # noqa: E402
from live_recorder.bot.timing import BotTiming  # noqa: E402
from live_recorder.core.settings import DiskSettings, UploadSettings  # noqa: E402
from live_recorder.core.vocabulary import STATE_OFFLINE  # noqa: E402
from live_recorder.delivery import journal as states  # noqa: E402
from live_recorder.delivery import notices  # noqa: E402
from live_recorder.delivery import telegram_login  # noqa: E402
from live_recorder.delivery import uploads as up  # noqa: E402
from live_recorder.delivery.journal import UploadJournal  # noqa: E402
from live_recorder.delivery.telegram_credentials import TelegramUserSettings, UserbotAccess, load_userbot_access  # noqa: E402
from live_recorder.delivery.telegram_types import DeliveryUncertain, RetryLater, UserbotUnavailable  # noqa: E402
from live_recorder.delivery.topics import TopicUnavailable  # noqa: E402
from live_recorder.delivery.userbot import Userbot  # noqa: E402
from live_recorder.i18n import Msg, localize, process_text, status_key, tr, use_language  # noqa: E402
from live_recorder.i18n.reasons import reason_of  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.streaming.auth import ChromeCookies  # noqa: E402
from live_recorder.streaming.disk_guard import DiskGuard, size_text  # noqa: E402
from live_recorder.streaming.monitor import STATUS_ERROR, STATUS_FINISHED, STATUS_RECORDING, Monitor, status_msg  # noqa: E402
from live_recorder.streaming.pause import PauseMode  # noqa: E402
from live_recorder.streaming.probe import ProbeResult, SiteDisabled, SiteThrottled, TANGO_DISABLED_TEXT  # noqa: E402
from live_recorder.streaming.tango.api import TangoError  # noqa: E402
from live_recorder.core.registry import RecordingRegistry  # noqa: E402

CYRILLIC = re.compile("[А-Яа-яЁё]")
GB = 10**9
CHAT = -1001234567890

VIDEO = SANDBOX / "template_i18n_stream.mp4"
h.make_video(VIDEO, 3)


def english(text: object) -> str:
    return localize(text, "en")


def russian(text: object) -> str:
    return localize(text, "ru")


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


class Texts(unittest.TestCase):
    def assertEnglish(self, text: object, *words: str) -> None:
        shown = str(text)
        self.assertFalse(CYRILLIC.search(shown), f"Russian letters in English: {shown!r}")
        for word in words:
            self.assertIn(word, shown)


# ---- the monitor: statuses and the feed ---------------------------------------------------------------------------------------


class MonitorTexts(Texts):
    """Real monitors with a stand-in probe and recorder: what the feed and the status say, in either language."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.paths = h.paths(self.base)
        self.store = RoomStore(self.base / "rooms.json")
        self.room = Room("evt01", "Eve")
        self.store.add(self.room)

    def monitor(self, probe, record=None) -> Monitor:
        recorder = h.StubRecorder(record or (lambda room, stream, stop, room_dir: 1))
        timing = h.quiet_monitor_timing(poll_seconds=0.2, recheck_after_recording_seconds=0.2, release_stagger_seconds=0.02)
        monitor = Monitor(self.store, self.paths, probe, recorder, Activity(self.paths), timing=timing)
        self.addCleanup(h.stop_monitor, monitor)
        return monitor

    def feed(self, monitor: Monitor) -> list[tuple[str, object]]:
        return [(room, text) for _stamp, room, text in monitor.recent_events(50)]

    def test_a_recording_that_begins_and_ends_is_told_in_either_language(self) -> None:
        monitor = self.monitor(h.StubProbe(ProbeResult(True, object())))
        monitor.start()
        self.assertTrue(h.wait_until(lambda: any(status_key(text) == STATUS_FINISHED for _room, text in self.feed(monitor)), 5))
        told = [text for _room, text in self.feed(monitor)]
        self.assertEqual([status_key(text) for text in told[:2]], [STATUS_RECORDING, STATUS_FINISHED])
        self.assertEqual([english(text) for text in told[:2]], ["RECORDING", "broadcast ended"])
        self.assertEqual([russian(text) for text in told[:2]], ["ЗАПИСЬ", "эфир завершён"])
        self.assertEqual(self.feed(monitor)[0][0], self.room.folder_name)

    def final_status(self, error: BaseException) -> Msg:
        def fail(room):
            raise error

        monitor = self.monitor(h.StubProbe(fail))
        monitor.start()
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(self.room)) == STATUS_ERROR, 5))
        return monitor.status_for(self.room)

    def test_an_error_carries_its_reason_in_both_languages(self) -> None:
        plain = self.final_status(RuntimeError("network down"))
        self.assertEqual((english(plain), russian(plain)), ("error: network down", "ошибка: network down"))
        denied = self.final_status(TangoError(tr("Tango denied access (403)"), 403))
        self.assertEqual((english(denied), russian(denied)), ("error: Tango denied access (403)", "ошибка: Tango отказал в доступе (403)"))
        odd = self.final_status(RuntimeError(tr("There is no broadcast check for the site “{site}”", site="x")))
        self.assertEqual(english(odd), "error: There is no broadcast check for the site “x”")

    def test_a_site_that_pushes_back_and_a_site_that_is_switched_off(self) -> None:
        throttled = self.final_status(SiteThrottled("bigo", 429))
        self.assertEqual((english(throttled), russian(throttled)), ("error: the site is limiting requests (HTTP 429)", "ошибка: сайт ограничил запросы (HTTP 429)"))

        def off(room):
            raise SiteDisabled(TANGO_DISABLED_TEXT)

        monitor = self.monitor(h.StubProbe(off))
        monitor.start()
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(self.room)) == TANGO_DISABLED_TEXT, 5))
        status = monitor.status_for(self.room)
        self.assertEqual((english(status), russian(status)), ("Tango is off in config.json (tango.enabled)", "Tango выключен в config.json (tango.enabled)"))

    def test_the_errors_of_the_probes_and_the_recorder_are_english_in_english(self) -> None:
        from live_recorder.streaming.probe import SiteProbe

        with self.assertRaises(RuntimeError) as caught:
            SiteProbe({}).probe(self.room)
        self.assertEqual((english(reason_of(caught.exception)), russian(reason_of(caught.exception))), ("There is no broadcast check for the site “bigo”", "Для сайта «bigo» нет проверки эфира"))
        self.assertEnglish(english(reason_of(SiteThrottled("bigo", 403))))
        for error in (
            TangoError(tr("Could not reach Tango (no network, or the site is down)")), TangoError(tr("Tango returned error {status}, try again later", status=502), 502),
            TangoError(tr("Tango did not respond within {seconds:g} s", seconds=20)), TangoError(tr("Tango sent a token that cannot be understood")),
        ):
            self.assertEnglish(english(reason_of(error)), "Tango")
            self.assertTrue(CYRILLIC.search(russian(reason_of(error))))

    def test_both_stages_of_the_disk_guard_and_the_way_back(self) -> None:
        favorite = Room("fav01", "Fav", favorite=True)
        self.store.add(favorite)
        monitor = self.monitor(h.StubProbe(ProbeResult(True, object())), lambda room, stream, stop, room_dir: (stop.wait(30), 1)[1])
        usage = types.SimpleNamespace(free=100 * GB, total=500 * GB)
        guard = DiskGuard(DiskSettings(min_free_gb=20, resume_margin_gb=10, favorites_only_free_gb=60), monitor, lambda: self.paths.output_root, usage=lambda path: usage)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: monitor.stream_for(self.room) is not None and monitor.stream_for(favorite) is not None, 5))
        usage.free = 50 * GB
        guard.tick()
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(self.room)) == "paused: {reasons}", 3))
        held = monitor.status_for(self.room)
        self.assertEqual((english(held), russian(held)), ("paused: favorites only", "пауза: только избранные"))
        usage.free = 10 * GB
        guard.tick()
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(favorite)) == "paused: {reasons}", 3))
        self.assertEqual((english(monitor.status_for(favorite)), russian(monitor.status_for(favorite))), ("paused: low disk space", "пауза: мало места"))
        usage.free = 40 * GB  # the reserve ends, the early stage goes on
        guard.tick()
        usage.free = 80 * GB
        guard.tick()
        told = self.feed(monitor)
        rooms = {room for room, _text in told if not str(room).startswith(("Eve", "Fav"))}
        self.assertEqual(len(rooms), 1)
        self.assertEqual({english(room) for room in rooms}, {"Disk"})
        self.assertEqual({russian(room) for room in rooms}, {"Диск"})
        events = [text for room, text in told if english(room) == "Disk"]
        self.assertEqual(
            [english(text) for text in events],
            [
                "disk space is low, only favorites are recorded: 50.0 GB free, the other rooms wait (closed: 1)",
                "disk space is low: 10.0 GB free, recordings paused (closed: 1)",
                "disk space freed up: 40.0 GB free, recordings resume, but only for the favorites for now",
                "disk space freed up: 80.0 GB free, recordings resume",
            ],
        )
        self.assertEqual(
            [russian(text) for text in events],
            [
                "мало места, пишутся только избранные: свободно 50.0 ГБ, остальные комнаты ждут (закрыто: 1)",
                "мало места на диске: свободно 10.0 ГБ, записи приостановлены (закрыто: 1)",
                "место освободилось: свободно 40.0 ГБ, записи возобновляются, но пока только у избранных",
                "место освободилось: свободно 80.0 ГБ, записи возобновляются",
            ],
        )
        for text in events:
            self.assertEnglish(english(text))

    def test_the_guard_that_has_no_favorite_to_spare_says_so(self) -> None:
        monitor = self.monitor(h.offline_probe())
        usage = types.SimpleNamespace(free=45 * GB, total=500 * GB)
        DiskGuard(DiskSettings(min_free_gb=20, favorites_only_free_gb=60), monitor, lambda: self.paths.output_root, usage=lambda path: usage).tick()
        (_room, text), = self.feed(monitor)
        self.assertEqual(english(text), "disk space is low, but there are no favorite rooms: 45.0 GB free, the favorites-only stage is not on")
        self.assertEqual(russian(text), "мало места, но избранных комнат нет: свободно 45.0 ГБ, этап «только избранные» не включён")
        self.assertEqual((english(size_text(12.34 * GB)), russian(size_text(12.34 * GB))), ("12.3 GB", "12.3 ГБ"))

    def test_the_pause_tells_the_feed_in_both_languages(self) -> None:
        monitor = self.monitor(h.offline_probe())
        pause = PauseMode(self.base / "pause.json", monitor)
        self.assertTrue(pause.set(True))
        self.assertTrue(pause.set(False))
        again = PauseMode(self.base / "pause2.json", monitor)
        (self.base / "pause2.json").write_text('{"paused": true}', encoding="utf-8")
        self.assertTrue(again.restore())
        told = self.feed(monitor)
        self.assertEqual([english(text) for _room, text in told], ["recording paused manually", "recording resumed", "recording paused manually (carried over from the last run)"])
        self.assertEqual(
            [russian(text) for _room, text in told],
            ["запись приостановлена вручную", "запись возобновлена", "запись приостановлена вручную (с прошлого запуска)"],
        )
        self.assertEqual({english(room) for room, _text in told}, {"Recording"})
        self.assertEqual({russian(room) for room, _text in told}, {"Запись"})


# ---- the status of the Chrome cookies ----------------------------------------------------------------------------------------------


class CookieStatusTexts(Texts):
    def status_in(self, code: str, cookies: ChromeCookies) -> str:
        with use_language(code):
            return cookies.status()

    def states(self) -> dict[str, ChromeCookies]:
        off = ChromeCookies(False)
        checking = ChromeCookies(True)
        connected = ChromeCookies(True)
        connected._cookies = [{"name": "a"}] * 3
        stale = ChromeCookies(True)
        stale._cookies = [{"name": "a"}] * 3
        stale._last_error = tr("the Cookies file is locked by Chrome")
        failed = ChromeCookies(True)
        failed._last_error = "PermissionError"
        empty = ChromeCookies(True)
        empty._last_error = tr("no cookies of the Bigo domains found")
        return {"off": off, "checking": checking, "connected": connected, "stale": stale, "failed": failed, "empty": empty}

    def test_every_state_in_english_and_in_russian(self) -> None:
        expected = {
            "off": ("○ Chrome cookies are off (auth.chrome_cookies) · public broadcasts are recorded", "○ Cookies Chrome выключены (auth.chrome_cookies) · публичные эфиры записываются"),
            "checking": ("… Checking the Bigo cookies in Chrome…", "… Проверяю cookies Bigo в Chrome…"),
            "connected": ("● Chrome connected · Bigo cookies: 3", "● Chrome подключён · cookies Bigo: 3"),
            "stale": (
                "● Chrome connected · Bigo cookies: 3 (refresh failed: the Cookies file is locked by Chrome)",
                "● Chrome подключён · cookies Bigo: 3 (обновить не удалось: файл Cookies занят Chrome)",
            ),
            "failed": ("! Chrome: PermissionError · public broadcasts will keep being recorded", "! Chrome: PermissionError · публичные эфиры продолжат записываться"),
            "empty": (
                "! Chrome: no cookies of the Bigo domains found · public broadcasts will keep being recorded",
                "! Chrome: cookies доменов Bigo не найдены · публичные эфиры продолжат записываться",
            ),
        }
        for name, cookies in self.states().items():
            self.assertEnglish(self.status_in("en", cookies))
            self.assertEqual(self.status_in("en", cookies), expected[name][0], name)
            self.assertEqual(self.status_in("ru", cookies), expected[name][1], name)
            self.assertEqual(cookies.status(), expected[name][1], f"{name}: the language of the program")

    def test_a_locked_profile_is_told_in_the_language_of_whoever_asks(self) -> None:
        cookies = ChromeCookies(True)
        with mock.patch("live_recorder.streaming.auth.rookie_cookies.chrome", side_effect=Exception("The process cannot access: share-locked")):
            with self.assertLogs("live_recorder", "WARNING") as logged:
                cookies.get()
        self.assertEnglish(logged.output[0], "locked by Chrome")
        self.assertEqual(self.status_in("en", cookies), "! Chrome: the Cookies file is locked by Chrome · public broadcasts will keep being recorded")
        self.assertEqual(self.status_in("ru", cookies), "! Chrome: файл Cookies занят Chrome · публичные эфиры продолжат записываться")


# ---- the delivery: notices and reasons ----------------------------------------------------------------------------------------------


class Base(unittest.IsolatedAsyncioTestCase, Texts):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.paths = h.paths(tmp)
        self.paths.tmp_dir.mkdir(parents=True)
        self.recordings = h.RECORDINGS
        for child in list(self.recordings.iterdir()):
            import shutil

            shutil.rmtree(child, ignore_errors=True)
        self.store = RoomStore(tmp / "rooms.json")
        self.store.add(Room("demo03", "Bravo"))
        self.events: list[tuple[str, object]] = []
        self.registry = RecordingRegistry()
        self.service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000), self.store, self.paths, self.registry,
            emit=lambda room, text: self.events.append((room, text)), userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
        )
        self.journal = UploadJournal(self.paths.journal_file)
        self.userbot = h.FakeUserbot()
        self.service.bind(self.journal, self.userbot)  # type: ignore[arg-type]
        self.journal.set_meta("since", str(time.time() - 3600))

    async def asyncTearDown(self) -> None:
        for path in list(self.registry.snapshot()):
            self.registry.remove(path)
        self.journal.close()
        self.tmp.cleanup()

    def pending(self, session: str) -> Path:
        path = self.recordings / "Bravo demo03" / session / f"{session}-part001.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(VIDEO.read_bytes())
        h.age(path, 300)
        self.service.scanner.scan_once()
        self.service.scanner.scan_once()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path


class DeliveryTexts(Base):
    async def test_a_delivery_is_told_in_both_languages(self) -> None:
        path = self.pending("E1")
        size = path.stat().st_size
        await self.service._upload_one(str(path))
        (room, text), = self.events
        self.assertEqual(room, "Bravo demo03")
        self.assertEqual(english(text), f"uploaded to Telegram · {size / 1e6:.0f} MB")
        self.assertEqual(russian(text), f"отправлено в Telegram · {size / 1e6:.0f} МБ")

    async def test_a_delivery_that_removes_the_file_says_so(self) -> None:
        self.service.settings = dataclasses.replace(self.service.settings, delete_after_upload=True)
        path = self.pending("E2")
        size = path.stat().st_size
        await self.service._upload_one(str(path))
        text = self.events[-1][1]
        self.assertEqual(english(text), f"uploaded to Telegram · {size / 1e6:.0f} MB · deleted from disk")
        self.assertEqual(russian(text), f"отправлено в Telegram · {size / 1e6:.0f} МБ · удалено с диска")

    async def test_the_complaints_of_the_delivery(self) -> None:
        path = self.pending("E3")
        self.userbot.next_error = RetryLater(120)
        await self.service._upload_one(str(path))
        wait = self.events[-1][1]
        self.assertEqual((english(wait), russian(wait)), ("Telegram asks to wait 120 s", "Telegram просит подождать 120 с"))
        self.assertEqual(self.journal.get(path).last_error, "Telegram просит подождать 120 с", "the journal keeps the words of the program's language")

        error = DeliveryUncertain(tr("Telegram did not confirm the delivered message"))
        error.stage = "send"  # type: ignore[attr-defined]
        self.userbot.next_error = error
        self.journal.defer(path, 0)
        await self.service._upload_one(str(path))
        unconfirmed = self.events[-1][1]
        self.assertEqual(english(unconfirmed), "upload unconfirmed, checking against the topic: Telegram did not confirm the delivered message")
        self.assertEqual(russian(unconfirmed), "отправка не подтверждена, сверяю с темой: Telegram не подтвердил доставленное сообщение")

        failing = self.pending("E4")
        self.service._failed(str(failing), ConnectionError("reset"))
        failed = self.events[-1][1]
        self.assertEqual(english(failed)[:42], "error uploading (1/5): reset; retrying in ")
        self.assertTrue(russian(failed).startswith("ошибка отправки (1/5): reset; повтор через "))
        for _ in range(4):  # the fifth is the last one: no more retries
            self.service._failed(str(failing), ConnectionError("reset"))
        last = self.events[-1][1]
        self.assertEqual(english(last), "error uploading (5/5): reset")
        self.assertEqual(russian(last), "ошибка отправки (5/5): reset")

    async def test_a_topic_that_cannot_be_found_or_made(self) -> None:
        path = self.pending("E5")
        self.userbot.create_error = TopicUnavailable(tr("topic “{title}” not found, and creating topics is off", title="Bravo demo03"))
        await self.service._upload_one(str(path))
        text = self.events[-1][1]
        self.assertEqual(english(text), "Telegram topic unavailable: topic “Bravo demo03” not found, and creating topics is off")
        self.assertEqual(russian(text), "тема в Telegram недоступна: тема «Bravo demo03» не найдена, а создание тем выключено")
        self.assertEqual(status_key(text), notices.EVENT_TOPIC_UNAVAILABLE)

    async def test_a_file_that_is_left_out_has_its_reason_in_the_language_of_the_program(self) -> None:
        path = self.pending("E6")
        self.service.settings = dataclasses.replace(self.service.settings, min_file_bytes=10**9)
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).last_error, "файл меньше минимального размера")
        with process_language("en"):
            again = self.pending("E7")
            await self.service._upload_one(str(again))
            self.assertEqual(self.journal.get(again).last_error, "the file is smaller than the minimum size")
            self.assertEnglish(self.journal.get(again).last_error)

    async def test_the_journal_names_what_a_crash_interrupted(self) -> None:
        for language_code, uploading, sending in (
            ("ru", "программа закрылась во время загрузки файла; отправлю заново", "программа закрылась во время отправки; сверяю с темой"),
            ("en", "the program closed during the upload; will upload the file again", "the program closed during the upload; checking against the topic"),
        ):
            with process_language(language_code):
                journal = UploadJournal(self.paths.tmp_dir / f"j-{language_code}.sqlite3")
                try:
                    for number, stage_name in enumerate(("file", "send")):
                        file = self.recordings / f"x{number}.mp4"
                        journal.add_file(file, "demo03", "Bravo demo03", 5000, time.time(), states.PENDING, f"bg:{number}")
                        self.assertTrue(journal.begin_upload(file))
                        if stage_name == "send":
                            journal.mark_sending(file, CHAT, 1)
                    journal.recover_interrupted()
                    reasons = {journal.get(self.recordings / f"x{number}.mp4").last_error for number in (0, 1)}
                finally:
                    journal.close()
            self.assertEqual(reasons, {uploading, sending}, language_code)

    async def test_the_cryptg_notice_and_the_notice_throttle(self) -> None:
        sent: list = []
        board = notices.Notices(lambda: self.service.timing, lambda room, text: sent.append((room, text)))
        board.emit("Telegram", tr("cryptg is not installed: large files will be uploaded slowly"))
        board.throttled("k", "Telegram", tr("upload postponed: {reason}", reason="x"))
        board.throttled("k", "Telegram", tr("upload postponed: {reason}", reason="y"))
        self.assertEqual([english(text) for _room, text in sent], ["cryptg is not installed: large files will be uploaded slowly", "upload postponed: x"])
        self.assertEqual([russian(text) for _room, text in sent], ["не установлен cryptg: большие файлы будут отправляться медленно", "отправка отложена: x"])


class ReasonTexts(Texts):
    def test_a_reason_keeps_its_translation_and_a_plain_text_is_cut(self) -> None:
        wrapped = RuntimeError(tr("Tango denied access (403)"))
        self.assertIsInstance(reason_of(wrapped), Msg)
        self.assertEqual((english(reason_of(wrapped)), russian(reason_of(wrapped))), ("Tango denied access (403)", "Tango отказал в доступе (403)"))
        self.assertEqual(reason_of(RuntimeError("x" * 50), 10), "x" * 10)
        self.assertEqual(type(reason_of(RuntimeError("plain"))), str)
        self.assertEqual(reason_of(wrapped, 5), "Tango", "a text longer than the limit is cut like any other (and then it is plain)")
        self.assertEqual(reason_of(RuntimeError("a", "b")), "('a', 'b')")


class UserbotTexts(Texts):
    def userbot(self) -> Userbot:
        return Userbot(TelegramUserSettings(1, "hash", Path("session")), 5)

    def test_what_the_userbot_is_missing_is_said_in_both_languages(self) -> None:
        bot = self.userbot()
        bot._set_state(STATE_OFFLINE, tr("connection lost"))
        self.assertEqual((english(bot.error), russian(bot.error)), ("connection lost", "соединение потеряно"))
        with self.assertRaises(UserbotUnavailable) as caught:
            bot._require_ready()
        reason = reason_of(caught.exception)
        self.assertEqual(english(reason), "Telegram is not connected (offline: connection lost)")
        self.assertEqual(russian(reason), "Telegram не подключён (offline: соединение потеряно)")
        bot._set_state(STATE_OFFLINE)
        with self.assertRaises(UserbotUnavailable) as plain:
            bot._require_ready()
        self.assertEqual(english(reason_of(plain.exception)), "Telegram is not connected (offline)")

    def test_the_log_of_the_userbot_is_english_whatever_the_language(self) -> None:
        bot = self.userbot()
        with self.assertLogs("live_recorder", "INFO") as logged:
            bot._set_state(STATE_OFFLINE, tr("connection lost"))
        self.assertEnglish(logged.output[0], "connection lost")

    def test_the_settings_of_telegram_that_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("TG_API_ID", None)
            env.pop("TG_API_HASH", None)
            access = load_userbot_access(UploadSettings(enabled=True, chat_id=CHAT), h.paths(Path(folder)))
        self.assertIsNone(access.user_settings)
        self.assertEqual(english(access.note), "Telegram api_id/api_hash are not set: give them in config.json, TG_API_ID/TG_API_HASH or credentials_config_path")
        self.assertEqual(russian(access.note), "Telegram api_id/api_hash не заданы: укажите их в config.json, TG_API_ID/TG_API_HASH или credentials_config_path")


class SignInTexts(Texts):
    """The console sign-in speaks the language of the program."""

    def sign_in(self, code: str, error: BaseException) -> str:
        with process_language(code), mock.patch.object(telegram_login, "_preflight", side_effect=error):
            _signed, message = telegram_login.sign_in_if_needed(TelegramUserSettings(1, "hash", Path("session")), lambda line: None)
        return message

    def test_the_outcomes(self) -> None:
        self.assertEqual(self.sign_in("en", KeyboardInterrupt()), "Telegram sign-in skipped")
        self.assertEqual(self.sign_in("ru", KeyboardInterrupt()), "вход в Telegram пропущен")
        self.assertEqual(self.sign_in("en", OSError("x")), "no connection to Telegram (OSError); will connect later")
        self.assertEqual(self.sign_in("ru", OSError("x")), "нет связи с Telegram (OSError); подключусь позже")
        self.assertEqual(self.sign_in("en", ValueError("bad")), "Telegram sign-in failed: bad")
        self.assertEqual(self.sign_in("ru", ValueError("bad")), "вход в Telegram не выполнен: bad")

    def test_the_questions_of_the_qr_sign_in(self) -> None:
        class Qr:
            url = "tg://login?token=abc"

            def __init__(self) -> None:
                self.expires = datetime.now(timezone.utc) + timedelta(seconds=0.05)

            async def wait(self, timeout=None):
                raise asyncio.TimeoutError

        class Client:
            session = types.SimpleNamespace(save=lambda: None)

            async def qr_login(self):
                return Qr()

        def run(code: str) -> tuple[list[str], str]:
            said: list[str] = []
            with process_language(code):
                try:
                    asyncio.run(telegram_login._qr_login(Client(), said.append, 1))  # type: ignore[arg-type]
                except RuntimeError as exc:
                    return said, str(exc)
            raise AssertionError("the QR code did not expire")

        said, error = run("en")
        self.assertEqual(said[1:3], ["Telegram sign-in: Settings → Devices → Link Desktop Device.", "Scan the QR code (Ctrl+C skips the sign-in). Fallback link:"])
        self.assertEqual((said[-1], error), ("The QR code has expired, making a new one (1/1).", "The QR code has expired, no attempts left."))
        self.assertEnglish("\n".join(said) + error)
        said, error = run("ru")
        self.assertEqual(said[1:3], ["Вход в Telegram: Настройки → Устройства → Подключить устройство.", "Отсканируйте QR-код (Ctrl+C — пропустить вход). Резервная ссылка:"])
        self.assertEqual((said[-1], error), ("Срок действия QR-кода истёк, создаю новый (1/1).", "QR-код истёк, попытки закончились."))


# ---- the notifications of the bot ---------------------------------------------------------------------------------------------------


class BotNotifications(Texts):
    """What the owner reads in the bot: the program's language, and the same events are trouble in either."""

    def events(self) -> list[tuple[datetime, str, object]]:
        """The sample events, made inside the language under test (an event keeps its template, the words are the program's)."""
        low = tr(notices.EVENT_DISK_LOW, free=size_text(9 * GB), closed=2)
        back = tr(notices.EVENT_DISK_RESTORED, free=size_text(31 * GB), tail=tr("recordings resume"))
        disk = tr("Disk")
        return [
            (datetime.now(), "Room one", status_msg(STATUS_RECORDING)),
            (datetime.now(), "Room one", status_msg(STATUS_FINISHED)),
            (datetime.now(), "Room one", status_msg(STATUS_ERROR, reason="network down")),
            (datetime.now(), "Room two", tr(notices.EVENT_UPLOAD_ERROR, attempt=1, limit=5, reason="reset", retry=tr("; retrying in {seconds:.0f} s", seconds=30))),
            (datetime.now(), "Room two", tr(notices.EVENT_TOPIC_UNAVAILABLE, reason="no rights")),
            (datetime.now(), "Room two", tr(notices.EVENT_TOPIC_GONE, reason="closed")),
            (datetime.now(), "Room two", tr(notices.EVENT_UNCONFIRMED, reason="timeout")),
            (datetime.now(), "Room two", tr(notices.EVENT_TASK_CRASHED, name="pump", reason="x")),
            (datetime.now(), "Room two", tr(notices.EVENT_NOT_DELETED, name="a.mp4", reason="in use")),
            (datetime.now(), disk, low),
            (datetime.now(), disk, back),
            (datetime.now(), "Room two", tr("Telegram asks to wait {seconds:.0f} s", seconds=30)),
            (datetime.now(), "Room two", tr("uploaded to Telegram · {size:.0f} MB", size=12)),
            (datetime.now(), "Room two", tr("cryptg is not installed: large files will be uploaded slowly")),
        ]

    def messages(self, code: str) -> list[str | None]:
        with process_language(code):
            events = self.events()
            result = []
            for event in events:
                feed = NotificationFeed(types.SimpleNamespace(events_since=lambda moment, event=event: [event]))  # type: ignore[arg-type]
                result.append(feed.next_message(True, BotTiming(notify_throttle_seconds=0)))
            return result

    def test_the_same_events_are_news_in_either_language_and_english_has_no_russian(self) -> None:
        english_lines, russian_lines = self.messages("en"), self.messages("ru")
        self.assertEqual([line is None for line in english_lines], [line is None for line in russian_lines])
        self.assertEqual(
            [line is not None for line in english_lines],
            [True, True, True, True, True, True, True, True, True, True, True, False, False, False],
        )
        for line in english_lines:
            if line:
                self.assertEnglish(line)

    def test_the_english_lines(self) -> None:
        lines = self.messages("en")
        self.assertEqual(lines[0], "🔴 <b>Room one</b>: recording started")
        self.assertEqual(lines[1], "⚫ <b>Room one</b>: broadcast ended")
        self.assertEqual(lines[2], "⚠️ <b>Room one</b>: error: network down")
        self.assertEqual(lines[3], "⚠️ <b>Room two</b>: error uploading (1/5): reset; retrying in 30 s")
        self.assertEqual(lines[4], "⚠️ <b>Room two</b>: Telegram topic unavailable: no rights")
        self.assertEqual(lines[9], "⚠️ <b>Disk</b>: disk space is low: 9.0 GB free, recordings paused (closed: 2)")
        self.assertEqual(lines[10], "✅ <b>Disk</b>: disk space freed up: 31.0 GB free, recordings resume")

    def test_the_russian_lines_are_what_the_bot_always_said(self) -> None:
        lines = self.messages("ru")
        self.assertEqual(lines[0], "🔴 <b>Room one</b>: запись началась")
        self.assertEqual(lines[1], "⚫ <b>Room one</b>: эфир завершён")
        self.assertEqual(lines[2], "⚠️ <b>Room one</b>: ошибка: network down")
        self.assertEqual(lines[3], "⚠️ <b>Room two</b>: ошибка отправки (1/5): reset; повтор через 30 с")
        self.assertEqual(lines[4], "⚠️ <b>Room two</b>: тема в Telegram недоступна: no rights")
        self.assertEqual(lines[5], "⚠️ <b>Room two</b>: тема в Telegram удалена или закрыта: closed")
        self.assertEqual(lines[6], "⚠️ <b>Room two</b>: отправка не подтверждена, сверяю с темой: timeout")
        self.assertEqual(lines[7], "⚠️ <b>Room two</b>: сбой внутри отправки (pump): x")
        self.assertEqual(lines[8], "⚠️ <b>Room two</b>: не удалось удалить a.mp4: in use")
        self.assertEqual(lines[9], "⚠️ <b>Диск</b>: мало места на диске: свободно 9.0 ГБ, записи приостановлены (закрыто: 2)")
        self.assertEqual(lines[10], "✅ <b>Диск</b>: место освободилось: свободно 31.0 ГБ, записи возобновляются")

    def test_a_template_is_what_tells_a_problem_not_its_words(self) -> None:
        with process_language("en"):
            problem = tr(notices.EVENT_TOPIC_GONE, reason="x")
            self.assertIn(status_key(problem), notices.PROBLEM_EVENTS)
            self.assertNotIn(status_key(tr("uploaded to Telegram · {size:.0f} MB", size=1)), notices.PROBLEM_EVENTS)
            plain = process_text(problem)
        self.assertEnglish(plain)
        self.assertEqual(
            notices.PROBLEM_NOTICES, ("отправка не подтверждена", "тема в Telegram", "сбой внутри отправки", "не удалось удалить"), "the plain words (an event that is a plain text)"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
