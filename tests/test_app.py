"""The lifecycle that live_recorder.app.Application owns: the order of starting, the exit, and the end of the program in the console;
and how it wires the parts together (what is shared is the same object everywhere, the settings reach the parts)."""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

OLD = Path(__file__).resolve().parent
sys.path.insert(0, str(OLD))
import harness as h

SANDBOX = h.build_sandbox()
PATHS = h.paths()

from live_recorder import app as app_module  # noqa: E402
from live_recorder.core.exit_protocol import SHUTDOWN_TIMEOUT  # noqa: E402
from live_recorder.backend import ActionError  # noqa: E402
from live_recorder.core.settings import AppSettings, AuthSettings, BotSettings, TangoSettings, UploadSettings, WebSettings  # noqa: E402
from live_recorder.resolver import DisabledSiteResolver  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.sites import SITE_BIGO, SITE_TANGO  # noqa: E402
from live_recorder.streaming.disk_guard import drive_to_measure  # noqa: E402
from live_recorder.i18n import status_key, tr  # noqa: E402
from live_recorder.streaming.probe import TANGO_DISABLED_TEXT, BigoProbe, SiteProbe  # noqa: E402
from live_recorder.streaming.recorder import StreamRecorder  # noqa: E402
from live_recorder.streaming.tails import TAIL_BYTES  # noqa: E402
from live_recorder.streaming.tango.api import TangoApi  # noqa: E402
from live_recorder.streaming.tango.probe import TangoProbe  # noqa: E402
from live_recorder.streaming.tango.resolve import TangoResolver  # noqa: E402
from live_recorder.streaming.tango.tokens import CdnTokenService  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402

NO_RECORDING = h.StubRecorder(lambda room, stream, stop, room_dir: 0)


# What the Application is expected to call on each service; a stand-in refuses anything else (a renamed or new call must be noticed).
EXPECTED_CALLS = {
    "disk_guard": {"start", "stop"},
    "pause": {"restore"},
    "monitor": {"start"},
    "backend": {"start_background", "begin_shutdown", "stop_background"},
    "uploads": {"start", "stop"},
    "web": {"start", "stop", "open_in_browser"},
    "bot": {"start", "stop", "announce_stopping"},
    "instance": {"set_phase"},
}


class Part:
    """Stands in for a service: a method it is expected to get is recorded in `calls` as `name.method`; any other fails."""

    def __init__(self, calls: list[str], name: str, **methods) -> None:
        self._calls, self._name, self._methods = calls, name, methods

    def __getattr__(self, method: str):
        if method not in EXPECTED_CALLS[self._name]:
            raise AttributeError(f"{self._name}.{method} was not expected to be called")

        def call(*args):
            self._calls.append(f"{self._name}.{method}")
            action = self._methods.get(method)
            return action(*args) if action is not None else None

        return call


def application(calls: list[str], *, web=None, bot=None, web_url="http://127.0.0.1:1/"):
    """An Application whose services are recording stand-ins; `web` and `bot` are the settings that switch those two on."""
    made: dict = {}

    def web_factory(settings, backend, settings_editor=None):
        made["web"] = Part(calls, "web", start=lambda: web_url, stop=lambda: None, open_in_browser=lambda: True)
        made["web_args"] = (settings, backend)
        made["settings_editor"] = settings_editor
        return made["web"]

    def bot_factory(settings, backend, report, state_path):
        made["bot"] = Part(calls, "bot")
        made["bot_args"] = (settings, backend, report, state_path)
        return made["bot"]

    store = RoomStore(Path(tempfile.mkdtemp()) / "rooms.json")
    built = h.application(store, PATHS, web=web, bot=bot, web_factory=web_factory, bot_factory=bot_factory)
    built.monitor = Part(calls, "monitor")
    built.backend = Part(calls, "backend")
    built.uploads = Part(calls, "uploads", stop=lambda *a: True)
    return built, made


class StartTests(unittest.TestCase):
    def test_the_services_start_in_order(self) -> None:
        calls: list[str] = []
        built, made = application(calls, web=WebSettings(), bot=BotSettings(enabled=True, token="t", owner_id=1))
        report = lambda text, level: None
        built.start_services(report)
        self.assertEqual(calls, ["monitor.start", "backend.start_background", "uploads.start", "web.start", "bot.start"])
        self.assertIs(built.web, made["web"])
        self.assertIs(built.bot, made["bot"])
        self.assertIs(made["bot_args"][2], report, "the screen's callback reaches the bot")
        self.assertEqual(made["bot_args"][3], built.paths.bot_state_file)
        self.assertIs(made["web_args"][1], built.backend)

    def test_the_disk_guard_starts_before_the_rooms(self) -> None:
        calls: list[str] = []
        built, _ = application(calls, web=WebSettings(enabled=False))
        built.disk_guard = Part(calls, "disk_guard")
        built.start_services(lambda text, level: None)
        self.assertEqual(calls[:3], ["disk_guard.start", "monitor.start", "backend.start_background"])

    def test_a_pause_left_on_is_taken_up_before_the_guard_and_the_rooms_start(self) -> None:
        calls: list[str] = []
        built, _ = application(calls, web=WebSettings(enabled=False))
        built.pause = Part(calls, "pause")
        built.disk_guard = Part(calls, "disk_guard")
        built.start_services(lambda text, level: None)
        self.assertEqual(calls[:3], ["pause.restore", "disk_guard.start", "monitor.start"])

    def test_the_pause_and_the_guard_are_the_ones_the_backend_shows(self) -> None:
        base = Path(tempfile.mkdtemp())
        built = h.application(RoomStore(base / "rooms.json"), h.paths(base))
        self.assertIs(built.backend.pause, built.pause)
        self.assertIs(built.backend.disk_guard, built.disk_guard)
        self.assertIs(built.make_backend().pause, built.pause)
        self.assertEqual(built.pause._path, built.paths.pause_file)
        self.assertIs(built.pause._monitor, built.monitor)

    def test_the_browser_is_opened_after_the_site_starts_and_before_the_bot(self) -> None:
        calls: list[str] = []
        built, _ = application(calls, web=WebSettings(open_browser=True), bot=BotSettings(enabled=True, token="t", owner_id=1))
        built.start_services(lambda text, level: None)
        self.assertEqual(calls[3:], ["web.start", "web.open_in_browser", "bot.start"])

    def test_a_site_and_a_bot_that_are_off_are_not_made(self) -> None:
        calls: list[str] = []
        built, _ = application(calls, web=WebSettings(enabled=False), bot=BotSettings(note="нет токена"))
        built.start_services(lambda text, level: None)
        self.assertEqual(calls, ["monitor.start", "backend.start_background", "uploads.start"])
        self.assertIsNone(built.web)
        self.assertIsNone(built.bot)

    def test_busy_ports_leave_no_site_and_the_bot_still_starts(self) -> None:
        calls: list[str] = []
        built, _ = application(calls, web=WebSettings(), bot=BotSettings(enabled=True, token="t", owner_id=1), web_url=None)
        built.start_services(lambda text, level: None)
        self.assertIsNone(built.web)
        self.assertIsNotNone(built.bot)
        self.assertEqual(calls[-2:], ["web.start", "bot.start"])

    def test_start_web_returns_the_address(self) -> None:
        calls: list[str] = []
        built, _ = application(calls, web=WebSettings(), web_url="http://127.0.0.1:8765/")
        self.assertEqual(built.start_web(), "http://127.0.0.1:8765/")
        self.assertIsNotNone(built.web)
        busy, _ = application(calls, web=WebSettings(), web_url=None)
        self.assertIsNone(busy.start_web())
        self.assertIsNone(busy.web)


class BeginShutdownTests(unittest.TestCase):
    def test_phase_then_backend_then_the_bot_is_told(self) -> None:
        calls: list[str] = []
        built, made = application(calls, web=WebSettings(enabled=False), bot=BotSettings(enabled=True, token="t", owner_id=1))
        built.instance = Part(calls, "instance")
        built.start_bot(lambda text, level: None)
        calls.clear()
        built.begin_shutdown(True)
        self.assertEqual(calls, ["instance.set_phase", "backend.begin_shutdown", "bot.announce_stopping"])

    def test_the_disk_guard_is_stopped_with_the_phase_before_the_site_and_the_bot_stop_changing_things(self) -> None:
        calls: list[str] = []
        built, _ = application(calls, web=WebSettings(enabled=False))
        built.instance = Part(calls, "instance")
        built.disk_guard = Part(calls, "disk_guard")
        built.begin_shutdown()
        self.assertEqual(calls, ["instance.set_phase", "disk_guard.stop", "backend.begin_shutdown"])

    def test_the_phase_is_stopping_and_no_bot_is_fine(self) -> None:
        calls: list[str] = []
        seen: list[str] = []
        built, _ = application(calls, web=WebSettings(enabled=False))
        built.instance = Part(calls, "instance", set_phase=seen.append)
        built.begin_shutdown()
        self.assertEqual(seen, ["stopping"])
        self.assertEqual(calls, ["instance.set_phase", "backend.begin_shutdown"])


class StopTests(unittest.TestCase):
    def services(self, uploads_stop, web_stop=None, bot_stop=None):
        calls: list[str] = []
        built, _ = application(calls)
        built.uploads = Part(calls, "uploads", stop=uploads_stop)
        built.web = Part(calls, "web", stop=web_stop or (lambda: None))
        built.bot = Part(calls, "bot", stop=bot_stop or (lambda: None))
        built.backend = Part(calls, "backend")
        return built, calls

    def test_stop_services_runs_once_and_each_service_gets_its_turn(self) -> None:
        built, calls = self.services(lambda *a: True)
        built.stop_services()
        built.stop_services()
        self.assertEqual(calls, ["uploads.stop", "web.stop", "bot.stop", "backend.stop_background"], "the second call does nothing")
        self.assertTrue(built.shutdown_done)
        self.assertEqual(built.channel.read_status().get("phase"), "closing")

    def test_a_service_that_fails_does_not_keep_the_others_running(self) -> None:
        def broken(*args):
            raise RuntimeError("boom")

        built, calls = self.services(broken, web_stop=broken)
        built.stop_services()  # must not raise
        self.assertEqual(calls, ["uploads.stop", "web.stop", "bot.stop", "backend.stop_background"])

    def test_a_hung_uploader_is_given_the_stop_timeout_once(self) -> None:
        seen: list[tuple] = []

        def hung(*args):
            seen.append(args)
            return False

        built, _ = self.services(hung)
        built.stop_services()
        self.assertEqual(seen, [(0, 30)])
        self.assertEqual(app_module.UPLOADER_STOP_SECONDS, 30)  # the worst case of the exit: 10 s for a deletion + 10 s for the disconnect, with room to spare

    def test_a_site_and_a_bot_that_never_started_are_skipped(self) -> None:
        calls: list[str] = []
        built, _ = application(calls)
        built.stop_services()
        self.assertEqual(calls, ["uploads.stop", "backend.stop_background"])


class FinishInConsoleTests(unittest.TestCase):
    def fake(self, done: bool, active: bool = True):
        stops: dict = {"services": 0}

        class FakeMonitor:
            def active(self):
                return [("room", "закрываю запись…")] if active else []

            def stop(self, limit, tick):
                stops["limit"] = limit
                tick(1, 3.0)
                tick(0, 4.0)
                return False

        built, _ = application([])
        built.monitor = FakeMonitor()
        built.shutdown_done = done
        built.stop_services = lambda: stops.__setitem__("services", stops["services"] + 1)
        return built, stops

    def finish(self, built) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            built.finish_in_console()
        return out.getvalue()

    def test_no_second_full_wait_after_the_shutdown_screen(self) -> None:
        built, stops = self.fake(done=True)
        text = self.finish(built)
        self.assertEqual(stops["limit"], app_module.LAST_LOOK_SECONDS)
        self.assertLess(app_module.LAST_LOOK_SECONDS, SHUTDOWN_TIMEOUT)
        self.assertEqual(stops["services"], 1)
        self.assertEqual(
            text, "Закрываю активные записи, чтобы не повредить файлы…\n\r  осталось комнат: 1 · прошло 3 с из 5 с   \n"
        )

    def test_the_full_wait_remains_when_the_dashboard_never_got_to_it(self) -> None:
        built, stops = self.fake(done=False)
        text = self.finish(built)
        self.assertEqual(stops["limit"], SHUTDOWN_TIMEOUT)
        self.assertEqual(stops["services"], 1)
        self.assertIn(f"прошло 3 с из {SHUTDOWN_TIMEOUT} с", text)

    def test_nothing_is_printed_or_waited_for_when_no_room_is_active(self) -> None:
        built, stops = self.fake(done=False, active=False)
        text = self.finish(built)
        self.assertEqual(text, "")
        self.assertNotIn("limit", stops)
        self.assertEqual(stops["services"], 1, "the services are stopped all the same")


class DashboardStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_dashboard_sets_the_phase_and_then_starts_the_services(self) -> None:
        store = RoomStore(Path(tempfile.mkdtemp()) / "rooms.json")
        built = h.application(store, PATHS)
        started: list[tuple] = []
        # "starting" would mean that a recording may begin unprotected: the phase is "running" when the services start
        built.start_services = lambda report: started.append((built.instance.read_phase(), report))  # type: ignore[method-assign]
        built.instance.register()
        try:
            app = LiveRecorderApp(built)
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause()
                await asyncio.sleep(0.3)
                self.assertEqual([phase for phase, _ in started], ["running"])
                self.assertEqual(started[0][1], app._report_bot, "the bot reports to the screen")
        finally:
            built.instance.unregister()


class ApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.store = RoomStore(self.base / "rooms.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_what_is_shared_is_one_object(self) -> None:
        app = h.application(self.store, h.paths(self.base), web=WebSettings(preview_clip_seconds=5))
        self.assertIsInstance(app.recorder, StreamRecorder)
        self.assertIs(app.recorder.registry, app.registry)
        self.assertIs(app.recorder.registry, app.uploads.scanner.registry)
        self.assertIs(app.uploads.cleaner.registry, app.backend.registry)
        self.assertIs(app.recorder.tails, app.tails)
        self.assertIsNotNone(app.snapshots)
        self.assertIs(app.snapshots._tails, app.tails)
        self.assertIs(app.monitor.probe, app.probe)
        self.assertIs(app.backend.probe, app.probe)
        self.assertIs(app.monitor.recorder, app.recorder)
        self.assertIs(app.backend.cookies, app.cookies)
        self.assertIs(app.backend.monitor, app.monitor)
        self.assertIs(app.backend.uploads, app.uploads)
        self.assertIs(app.backend.snapshots, app.snapshots)
        self.assertIs(app.monitor.activity, app.activity)

    def test_a_session_of_the_recorder_is_seen_by_the_uploader_and_the_backend(self) -> None:
        app = h.application(self.store, h.paths(self.base))
        session = self.base / "Room x" / "S-2026.10.20-01.00.00"
        session.mkdir(parents=True)
        part = session / "S-2026.10.20-01.00.00-part001.mp4"
        part.write_bytes(b"x" * 100)
        app.recorder.registry.add(session)
        self.assertEqual(app.uploads.scanner.active_files(), {os.path.normcase(str(part))})
        self.assertIn(str(session.parent).lower(), app.backend.projection._recording_info())

    def test_a_probe_and_a_recorder_that_are_given_are_used(self) -> None:
        probe, recorder = h.offline_probe(), NO_RECORDING
        app = h.application(self.store, h.paths(self.base), probe=probe, recorder=recorder)
        self.assertIs(app.probe, probe)
        self.assertIs(app.monitor.probe, probe)
        self.assertIs(app.backend.probe, probe)
        self.assertIs(app.recorder, recorder)
        self.assertIs(app.monitor.recorder, recorder)

    def test_the_default_probe_and_recorder_are_the_real_ones(self) -> None:
        from live_recorder.app import Application

        app = Application(h.paths(self.base), AppSettings(auth=AuthSettings(chrome_cookies=False)), self.store)
        self.assertIsInstance(app.probe, SiteProbe, "the router: each room goes to the probe of its site")
        bigo = app.probe.probes[SITE_BIGO]
        self.assertIsInstance(bigo, BigoProbe)
        self.assertIs(bigo.cookies, app.cookies)
        self.assertIs(bigo.tokens, app.tokens)
        self.assertIsInstance(app.recorder, StreamRecorder)

    def test_the_disk_guard_gets_the_settings_the_monitor_and_the_way_to_measure(self) -> None:
        import shutil

        from live_recorder.core.settings import DiskSettings

        seen: list = []

        def usage(path):
            seen.append(path)
            return types.SimpleNamespace(free=1, total=2)

        built = h.application(self.store, h.paths(self.base), disk=DiskSettings(min_free_gb=7, resume_margin_gb=3), disk_usage=usage)
        guard = built.disk_guard
        self.assertEqual((guard.settings.min_free_gb, guard.settings.resume_margin_gb), (7, 3))
        self.assertIs(guard.monitor, built.monitor)
        self.assertIs(guard._usage, usage)
        guard.tick()
        self.assertEqual(seen, [drive_to_measure(built.paths.output_root)])
        # the program as main.py builds it: the guard is on and measures with the real call
        from live_recorder.app import Application

        real = Application(h.paths(self.base), AppSettings(auth=AuthSettings(chrome_cookies=False)), self.store)
        self.assertTrue(real.disk_guard.enabled)
        self.assertIs(real.disk_guard._usage, shutil.disk_usage)
        # the test harness switches it off
        self.assertFalse(h.application(self.store, h.paths(self.base)).disk_guard.enabled)

    def test_the_settings_reach_the_cookies_and_the_tails(self) -> None:
        from live_recorder.app import Application

        paths = h.paths(self.base)
        off = Application(paths, AppSettings(auth=AuthSettings(chrome_cookies=False), web=WebSettings(enabled=False)), self.store)
        self.assertFalse(off.cookies.enabled)
        self.assertEqual(off.cookies.get(), [], "a switched-off profile is never read")
        self.assertEqual(off.tails.limit, 0)
        self.assertIsNone(off.snapshots)
        self.assertIsNone(off.meter)
        on = Application(paths, AppSettings(auth=AuthSettings(chrome_cookies=True), web=WebSettings(enabled=True)), self.store)
        self.assertTrue(on.cookies.enabled)
        self.assertEqual(on.tails.limit, TAIL_BYTES)
        self.assertIsNotNone(on.snapshots)
        self.assertIsNotNone(on.meter)

    def test_the_credentials_and_the_note_reach_the_uploader(self) -> None:
        marker = object()
        app = h.application(self.store, h.paths(self.base), uploads=UploadSettings(enabled=True, chat_id=-100), user_settings=marker)
        self.assertIs(app.uploads._user_settings, marker)
        none = h.application(self.store, h.paths(self.base), uploads=UploadSettings(enabled=True, chat_id=-100), note="нет api_id")
        self.assertEqual((none.uploads.view().state, none.uploads.view().note), ("not_configured", "нет api_id"))

    def test_the_uploader_sends_the_favorites_first_then_the_rooms_on_air_and_asks_again_each_time(self) -> None:
        from live_recorder.rooms import Room
        from live_recorder.streaming.monitor import RoomRuntime

        favorite, both, live, plain = Room("Fav1", "F", favorite=True), Room("Both1", "B", favorite=True), Room("Live1", "L"), Room("Plain1", "P")
        for room in (favorite, both, live, plain):
            self.store.add(room)
        app = h.application(self.store, h.paths(self.base))
        self.assertEqual(app.uploads._room_tiers, app.room_tiers)
        self.assertEqual(app.room_tiers(), (frozenset({"fav1", "both1"}), frozenset()))
        app.monitor.runtimes["live1"] = RoomRuntime(stream=object())
        app.monitor.runtimes["both1"] = RoomRuntime(stream=object())
        app.monitor.runtimes["plain1"] = RoomRuntime()  # polled, not recorded: not on air
        self.assertEqual(app.room_tiers(), (frozenset({"fav1", "both1"}), frozenset({"live1"})), "a favorite counts as a favorite only")
        self.store.set_favorite([plain], True)
        self.store.set_favorite([both], False)
        self.assertEqual(app.room_tiers(), (frozenset({"fav1", "plain1"}), frozenset({"live1", "both1"})))

    def test_the_uploader_reports_to_the_activity_feed_of_the_monitor(self) -> None:
        app = h.application(self.store, h.paths(self.base))
        app.uploads.notices.emit("room", "sent")
        self.assertEqual([(name, text) for _stamp, name, text in app.monitor.events], [("room", "sent")])


class TangoWiringTests(unittest.TestCase):
    """What Application builds for Tango and when (the fake server tests are in test_tango_app.py)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.store = RoomStore(self.base / "rooms.json")
        self.apps: list = []

    def tearDown(self) -> None:
        for built in self.apps:
            built.stop_tango()
        self.tmp.cleanup()

    def real(self, tango: TangoSettings | None = None, **kwargs):
        from live_recorder.app import Application

        settings = AppSettings(auth=AuthSettings(chrome_cookies=False), tango=tango or TangoSettings())
        built = Application(h.paths(self.base), settings, self.store, **kwargs)
        self.apps.append(built)
        return built

    def test_the_default_wiring_routes_bigo_and_tango_and_hands_the_resolver_to_the_backend(self) -> None:
        app = self.real()
        self.assertIsInstance(app.probe, SiteProbe)
        self.assertEqual(sorted(app.probe.probes), [SITE_BIGO, SITE_TANGO])
        self.assertEqual(app.probe.disabled, {})
        tango = app.probe.probes[SITE_TANGO]
        self.assertIsInstance(tango, TangoProbe)
        self.assertIs(tango, app.tango_probe)
        self.assertIsInstance(app.tango_api, TangoApi)
        self.assertEqual((app.tango_api.gateway_url, app.tango_api.web_url), ("https://gateway.tango.me", "https://www.tango.me"))
        self.assertIsInstance(app.tango_tokens, CdnTokenService)
        self.assertIs(tango.api, app.tango_api)
        self.assertIs(tango.tokens, app.tango_tokens)
        # the CDN tokens have a visitor of their own (own check-in and cookies), the same URLs, timing and clock
        self.assertIsInstance(app.tango_token_api, TangoApi)
        self.assertIsNot(app.tango_token_api, app.tango_api)
        self.assertIs(app.tango_tokens.api, app.tango_token_api)
        self.assertEqual((app.tango_token_api.gateway_url, app.tango_token_api.web_url), (app.tango_api.gateway_url, app.tango_api.web_url))
        self.assertEqual((app.tango_token_api.timing, app.tango_token_api.clock), (app.tango_api.timing, app.tango_api.clock))
        self.assertEqual((app.tango_api.check_ins, app.tango_token_api.check_ins), (0, 0))
        self.assertEqual(tango.on_handle, app._remember_handle)
        # everyone who probes uses the router
        self.assertIs(app.monitor.probe, app.probe)
        self.assertIs(app.backend.probe, app.probe)
        # and the backend (also one made again) resolves Tango input through the same API
        resolver = app.backend.resolver
        self.assertIs(resolver, app.resolver)
        self.assertIs(app.make_backend().resolver, app.resolver)
        self.assertIsInstance(resolver.resolvers[SITE_TANGO], TangoResolver)
        self.assertIs(resolver.resolvers[SITE_TANGO].api, app.tango_api)
        self.assertEqual(resolver.clock, app.tango_api.clock, "the deadline of an add is measured on the clock of the HTTP client")
        self.assertEqual((app.tango_tokens.running, app.tango_tokens.registered), (False, 0), "building starts no thread and makes no request")

    def test_a_switched_off_tango_builds_no_tango_objects_and_has_a_status_text(self) -> None:
        app = self.real(TangoSettings(enabled=False))
        self.assertEqual((app.tango_api, app.tango_token_api, app.tango_tokens, app.tango_probe), (None, None, None, None))
        self.assertIsInstance(app.probe, SiteProbe)
        self.assertEqual(list(app.probe.probes), [SITE_BIGO])
        self.assertEqual(app.probe.disabled, {SITE_TANGO: TANGO_DISABLED_TEXT})
        self.assertIsInstance(app.resolver.resolvers[SITE_TANGO], DisabledSiteResolver)
        app.stop_tango()  # nothing to stop

    def test_a_tango_room_of_a_switched_off_tango_shows_the_text_in_the_real_monitor(self) -> None:
        room = Room("tango-" + "A" * 22, "Streamer", site=SITE_TANGO)
        self.store.add(room)
        app = self.real(TangoSettings(enabled=False))
        app.monitor.timing = h.quiet_monitor_timing()
        with self.assertLogs("live_recorder", "WARNING") as logged:
            app.monitor.start()
            try:
                self.assertTrue(h.wait_until(lambda: status_key(app.monitor.status_for(room)) == TANGO_DISABLED_TEXT, 5), app.monitor.status_for(room))
            finally:
                h.stop_monitor(app.monitor)
        self.assertFalse(any("Traceback" in line for line in logged.output), "a switch is not a failure: no traceback")

    def test_a_tango_input_of_a_switched_off_tango_says_so(self) -> None:
        app = self.real(TangoSettings(enabled=False))
        for text in ("tango:somebody", "https://www.tango.me/somebody", "https://www.tango.me/stream/" + "S" * 22):
            with self.assertRaises(ActionError) as caught:
                app.backend.add_room(text, "")
            self.assertEqual(str(caught.exception), tr(TANGO_DISABLED_TEXT), text)  # (the words the user reads, in the program's language)
        self.assertEqual(self.store.snapshot(), [])
        self.assertEqual(app.backend.add_room("SomeBigoRoom1", ""), "Добавлено: SomeBigoRoom1", "Bigo is not affected")

    def test_the_startup_warning_lists_tango_rooms_only_when_tango_is_off_and_there_are_some(self) -> None:
        self.store.add(Room("BigoRoom1", "Bigo one"))
        with self.assertNoLogs("live_recorder", "WARNING"):
            self.real(TangoSettings(enabled=False))  # no Tango rooms: nothing
        self.store.add(Room("tango-" + "A" * 22, "Streamer A", site=SITE_TANGO))
        self.store.add(Room("tango-" + "B" * 22, "Streamer B", handle="b-handle"))
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.real(TangoSettings(enabled=False))
        lines = [line for line in logged.output if "tango.enabled" in line]
        self.assertEqual(len(lines), 1, "once")
        self.assertIn("(2)", lines[0])
        self.assertTrue("Streamer A" in lines[0] and "Streamer B" in lines[0] and "Bigo one" not in lines[0])
        with self.assertNoLogs("live_recorder", "WARNING"):
            self.real(TangoSettings(enabled=True))  # on: nothing to warn about

    def test_the_startup_warning_cuts_a_long_list(self) -> None:
        for number in range(8):
            self.store.add(Room("tango-" + chr(ord("A") + number) * 22, f"Name {number}", site=SITE_TANGO))
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.real(TangoSettings(enabled=False))
        line = next(line for line in logged.output if "tango.enabled" in line)
        self.assertIn("(8)", line)
        self.assertIn("Name 0", line)
        self.assertNotIn("Name 7", line)
        self.assertIn("and 3 more", line)

    def test_a_probe_that_is_given_replaces_the_whole_router_and_builds_no_tango(self) -> None:
        probe = h.offline_probe()
        app = self.real(probe=probe)
        self.assertIs(app.probe, probe)
        self.assertEqual((app.tango_api, app.tango_tokens, app.tango_probe), (None, None, None))
        self.assertEqual(app.resolver.resolvers, {}, "as before Tango existed: a Tango input is 'not connected'")
        with self.assertRaises(ActionError) as caught:
            app.backend.add_room("tango:somebody", "")
        self.assertIn("не подключён", str(caught.exception))
        # a switched-off Tango with a given probe: the probe is still the test's, the refusal text is the clear one
        off = self.real(TangoSettings(enabled=False), probe=probe)
        self.assertIs(off.probe, probe)
        with self.assertRaises(ActionError) as caught:
            off.backend.add_room("tango:somebody", "")
        self.assertEqual(str(caught.exception), tr(TANGO_DISABLED_TEXT))

    def test_a_given_tango_api_is_used_for_the_resolver_and_for_the_probe_unless_a_probe_is_given(self) -> None:
        api = TangoApi("http://127.0.0.1:1", "http://127.0.0.1:1")
        app = self.real(tango_api=api)
        self.assertIs(app.tango_api, api)
        self.assertIs(app.tango_probe.api, api)
        self.assertIs(app.tango_token_api, api, "only tango_api given: one visitor does everything, as before")
        self.assertIs(app.tango_tokens.api, api)
        self.assertIs(app.resolver.resolvers[SITE_TANGO].api, api)
        self.assertEqual(app.resolver.clock, api.clock)
        probe = h.offline_probe()
        given = self.real(probe=probe, tango_api=api)
        self.assertIs(given.probe, probe)
        self.assertEqual((given.tango_tokens, given.tango_probe, given.tango_token_api), (None, None, None))
        self.assertIs(given.resolver.resolvers[SITE_TANGO].api, api)

    def test_a_given_token_api_is_the_one_the_token_service_uses(self) -> None:
        api = TangoApi("http://127.0.0.1:1", "http://127.0.0.1:1")
        token_api = TangoApi("http://127.0.0.1:1", "http://127.0.0.1:1")
        app = self.real(tango_api=api, tango_token_api=token_api)
        self.assertIs(app.tango_api, api)
        self.assertIs(app.tango_token_api, token_api)
        self.assertIs(app.tango_tokens.api, token_api)
        self.assertIs(app.tango_probe.api, api)
        self.assertIs(app.resolver.resolvers[SITE_TANGO].api, api)
        # without a tango_api the default main api is built and the given token api is still used
        only = self.real(tango_token_api=token_api)
        self.assertIsNot(only.tango_api, token_api)
        self.assertIs(only.tango_tokens.api, token_api)

    def test_the_services_stop_closes_the_token_service_and_both_apis_without_waiting(self) -> None:
        import time

        app = self.real()
        closed: list[str] = []
        app.tango_tokens.close = lambda: closed.append("tokens")  # type: ignore[method-assign]
        app.tango_api.close = lambda: closed.append("api")  # type: ignore[method-assign]
        app.tango_token_api.close = lambda: closed.append("token_api")  # type: ignore[method-assign]
        app.uploads = types.SimpleNamespace(stop=lambda *a: True)
        app.backend = types.SimpleNamespace(stop_background=lambda: None)
        began = time.monotonic()
        app.stop_services()
        self.assertEqual(closed, ["tokens", "api", "token_api"])
        self.assertLess(time.monotonic() - began, 1.0)

    def test_a_failing_tango_close_does_not_break_the_stop(self) -> None:
        app = self.real()

        def broken() -> None:
            raise RuntimeError("boom")

        closed: list[str] = []
        app.tango_tokens.close = broken  # type: ignore[method-assign]
        app.tango_api.close = lambda: closed.append("api")  # type: ignore[method-assign]
        app.tango_token_api.close = lambda: closed.append("token_api")  # type: ignore[method-assign]
        app.uploads = types.SimpleNamespace(stop=lambda *a: True)
        app.backend = types.SimpleNamespace(stop_background=lambda: None)
        with self.assertLogs("live_recorder", "ERROR"):
            app.stop_services()  # must not raise
        self.assertTrue(app.shutdown_done)
        self.assertEqual(closed, ["api", "token_api"], "both APIs are closed all the same")
        del app.tango_tokens.close  # (the tear-down stops it again)

    def test_a_streamer_name_is_kept_for_a_room_without_one_and_never_replaced(self) -> None:
        app = self.real()
        bare = Room("tango-" + "A" * 22, "Streamer A", site=SITE_TANGO)
        named = Room("tango-" + "B" * 22, "Streamer B", site=SITE_TANGO, handle="mine")
        self.store.add(bare)
        self.store.add(named)
        app._remember_handle(bare.key, "found-name")
        app._remember_handle(named.key, "another-alias")
        app._remember_handle("tango-" + "z" * 22, "x")  # a room that was removed meanwhile
        handles = {room.key: room.handle for room in self.store.snapshot()}
        self.assertEqual(handles, {bare.key: "found-name", named.key: "mine"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
