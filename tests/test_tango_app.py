"""Tango through the whole Application (live_recorder/app.py), against the fake Tango server: a room added through Backend.add_room by a
profile link, a name or a link to one broadcast (the Application's own TangoApi/TangoResolver, pointing at the fake), the name of a room
imported from a folder that is learned from the profile, and a recording by the real Monitor + StreamRecorder + ffmpeg that is stopped
through the Application's stop path (no refresher thread outlives it); the CDN tokens come from a visitor of their own. No real network."""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

h.build_sandbox()

import tango_fake as tf  # noqa: E402
from tango_support import SleepClock, fast_fake, make_api  # noqa: E402

from live_recorder.app import Application  # noqa: E402
from live_recorder.backend import ActionError  # noqa: E402
from live_recorder.core.settings import AppSettings, AuthSettings, DiskSettings, UploadSettings, WebSettings  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.sites import SITE_TANGO  # noqa: E402
from live_recorder.i18n import status_key  # noqa: E402
from live_recorder.streaming.monitor import STATUS_RECORDING  # noqa: E402

ACCOUNT = "DemoAccount01XXXXXXXXX"
OTHER = "B" * 22
NO_RECORDING = h.StubRecorder(lambda room, stream, stop, room_dir: 0)


def mp4_has_moov(path: Path) -> tuple[bool, float]:
    out = subprocess.run([h.ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace").stderr
    found = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    seconds = int(found.group(1)) * 3600 + int(found.group(2)) * 60 + float(found.group(3)) if found else 0.0
    return found is not None and "moov atom not found" not in out, seconds


class AppCase(unittest.TestCase):
    """An Application as main.py makes it (the default router, no `probe=`), whose Tango side talks to a fake server."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.store = RoomStore(self.base / "rooms.json")

    def start_fake(self, fake: tf.TangoFake) -> tf.TangoFake:
        self.fake = fake
        self.addCleanup(fake.stop)
        fake.add_streamer(ACCOUNT, ["demostreamer01", "old-name"], "Storm Tiger \U0001F42F")
        return fake

    def make_app(self, api, recorder=None, token_api=None) -> Application:
        settings = AppSettings(
            auth=AuthSettings(chrome_cookies=False), uploads=UploadSettings(enabled=False), web=WebSettings(enabled=False),
            disk=DiskSettings(min_free_gb=0),
        )
        paths = h.paths(self.base, self.base / "recordings")
        app = Application(paths, settings, self.store, userbot_factory=h.FakeUserbot, recorder=recorder, tango_api=api, tango_token_api=token_api)
        app.monitor.timing = h.quiet_monitor_timing(poll_seconds=0.4, recheck_after_recording_seconds=0.4)
        self.addCleanup(app.stop_tango)
        self.addCleanup(h.stop_monitor, app.monitor)
        return app


class AddTests(AppCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_fake(fast_fake())
        self.api = make_api(self.fake, clock=SleepClock())
        self.addCleanup(self.api.close)
        self.app = self.make_app(self.api, recorder=NO_RECORDING)

    def assert_added(self, expected_handle: str, account: str = ACCOUNT) -> Room:
        rooms = [room for room in self.store.snapshot() if room.remote_id == account]
        self.assertEqual(len(rooms), 1, self.store.snapshot())
        room = rooms[0]
        self.assertEqual((room.site_name, room.room_id, room.handle), (SITE_TANGO, "tango-" + account, expected_handle))
        return room

    def test_a_profile_link_is_resolved_through_the_applications_own_api_and_the_room_is_added(self) -> None:
        message = self.app.backend.add_room("https://www.tango.me/demostreamer01", "")
        room = self.assert_added("demostreamer01")
        self.assertEqual(message, f"Добавлено: {room.folder_name}")
        self.assertEqual(room.name, "Storm Tiger", "the emoji of the display name is dropped")
        self.assertEqual(self.fake.hits(tf.WATCH), 0, "a profile link does not join the broadcast")
        self.assertEqual(self.fake.requests(tf.ALIAS)[0].query["alias"], "demostreamer01")
        self.assertTrue(self.app.paths.room_dir(room).is_dir())
        self.assertIn(room.key, self.app.monitor.runtimes, "the monitor watches the new room")
        self.assertTrue(self.app.backend.needs_network("tango:demostreamer01"))
        self.assertFalse(self.app.backend.needs_network("SomeBigoRoom1"))

    def test_a_name_with_the_tango_prefix_and_a_typed_name_are_resolved_too(self) -> None:
        self.app.backend.add_room("tango:@old-name", "My Name")
        room = self.assert_added("old-name")
        self.assertEqual(room.name, "My Name", "a name the user typed wins, and the alias the user typed is kept")

    def test_one_pasted_stream_link_of_a_live_streamer_is_resolved_through_the_page(self) -> None:
        stream_id = self.fake.stream_id(ACCOUNT)
        self.app.backend.add_room(f"https://www.tango.me/stream/{stream_id}", "")
        self.assert_added("demostreamer01")
        self.assertEqual(self.fake.hits(tf.PAGE), 1)
        self.assertEqual(self.fake.hits(tf.WATCH), 0, "the page names the streamer: no viewer join")

    def test_several_inputs_with_a_bigo_room_and_a_duplicate_go_through_the_same_resolver(self) -> None:
        self.fake.add_streamer(OTHER, ["other-streamer"], "Other")
        message = self.app.backend.add_room("tango:demostreamer01\nhttps://www.tango.me/other-streamer\nSomeBigoRoom1 tango:@demostreamer01", "")
        self.assertIn("Добавлено комнат: 3", message)
        self.assertEqual(sorted(room.site_name for room in self.store.snapshot()), ["bigo", "tango", "tango"])

    def test_an_unknown_name_is_refused_with_the_resolvers_text(self) -> None:
        with self.assertRaises(ActionError) as caught:
            self.app.backend.add_room("tango:nobody-here", "")
        self.assertIn("Такого имени в Tango нет", str(caught.exception))
        self.assertEqual(self.store.snapshot(), [])

    def test_the_lock_of_the_room_list_is_not_held_while_the_name_is_resolved(self) -> None:
        # the alias call is held; another change of the list must go through meanwhile
        gate = threading.Event()
        original = self.app.tango_api.alias_to_account

        def slow(alias, **kwargs):
            gate.wait(5)
            return original(alias, **kwargs)

        self.app.tango_api.alias_to_account = slow  # type: ignore[method-assign]
        result: list = []
        worker = threading.Thread(target=lambda: result.append(self.app.backend.add_room("tango:demostreamer01", "")))
        worker.start()
        try:
            time.sleep(0.2)
            began = time.monotonic()
            self.app.backend.add_room("SomeBigoRoom1", "")
            self.assertLess(time.monotonic() - began, 1.0, "a Bigo add is not held up by a Tango add that is waiting for the network")
        finally:
            gate.set()
            worker.join(10)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(self.store.snapshot()), 2)


class TokenVisitorTests(AppCase):
    def test_with_only_tango_api_given_one_visitor_does_everything(self) -> None:
        self.start_fake(fast_fake())
        api = make_api(self.fake, clock=SleepClock())
        self.addCleanup(api.close)
        app = self.make_app(api, recorder=NO_RECORDING)
        self.assertIs(app.tango_token_api, api)
        self.assertIs(app.tango_tokens.api, api)
        self.assertIs(app.tango_probe.api, api)

    def test_the_tokens_of_a_recording_are_asked_for_by_a_visitor_of_their_own(self) -> None:
        self.start_fake(tf.TangoFake().start())
        api = make_api(self.fake, clock=time.monotonic)
        token_api = make_api(self.fake, clock=time.monotonic)
        self.addCleanup(api.close)
        self.addCleanup(token_api.close)
        app = self.make_app(api, token_api=token_api)
        self.assertIs(app.tango_api, api)
        self.assertIs(app.tango_token_api, token_api)
        self.assertIs(app.tango_tokens.api, token_api)
        self.assertIs(app.tango_probe.api, api)
        app.backend.add_room("https://www.tango.me/demostreamer01", "")
        room = self.store.snapshot()[0]
        self.assertTrue(h.wait_until(lambda: status_key(app.monitor.status_for(room)) == STATUS_RECORDING, 12), app.monitor.status_for(room))
        time.sleep(2.0)
        self.assertTrue(app.monitor.stop(10))
        app.stop_services()
        self.assertEqual((api.check_ins, token_api.check_ins), (1, 1), "two visitors, one check-in each")

        def visitors(*endpoints: str) -> set:
            return {record.cookies.get("Tango-VT") for name in endpoints for record in self.fake.requests(name)}

        polling = visitors(tf.ALIAS, tf.STREAM_ID, tf.WATCH, tf.PROFILE)
        tokens = visitors(tf.TOKEN)
        self.assertEqual((len(polling), len(tokens)), (1, 1))
        self.assertTrue(polling.isdisjoint(tokens), "the token requests never carry the cookie of the visitor that polls and watches")
        self.assertGreaterEqual(self.fake.hits(tf.TOKEN), 1)
        self.assertEqual(sorted(self.fake.statuses(tf.MASTER)), [200])
        self.assertEqual(sum(thread.name == "tango-token" for thread in threading.enumerate() if thread.is_alive()), 0)

    def test_a_blocked_token_visitor_is_renewed_and_the_polling_visitor_is_left_alone(self) -> None:
        self.start_fake(tf.TangoFake().start())
        api = make_api(self.fake, clock=time.monotonic)
        token_api = make_api(self.fake, clock=time.monotonic)
        self.addCleanup(api.close)
        self.addCleanup(token_api.close)
        app = self.make_app(api, token_api=token_api)
        app.backend.add_room("https://www.tango.me/demostreamer01", "")
        room = self.store.snapshot()[0]
        self.assertTrue(h.wait_until(lambda: status_key(app.monitor.status_for(room)) == STATUS_RECORDING, 12), app.monitor.status_for(room))
        self.fake.block_visitor()  # both visitors are refused by the token endpoint from now on
        self.assertTrue(h.wait_until(lambda: token_api.check_ins == 2, 10), "the token visitor is renewed")
        time.sleep(1.0)
        self.assertEqual(status_key(app.monitor.status_for(room)), STATUS_RECORDING)
        self.assertEqual(api.check_ins, 1, "the polling visitor never asked for the token and was not touched")
        self.assertTrue(app.monitor.stop(10))
        app.stop_services()


class HandleTests(AppCase):
    def test_a_room_imported_from_a_folder_learns_its_handle_from_the_profile(self) -> None:
        self.start_fake(fast_fake())
        self.fake.set_live(ACCOUNT, False)
        api = make_api(self.fake, clock=time.monotonic)
        self.addCleanup(api.close)
        bare = Room("tango-" + ACCOUNT, "Storm Tiger", site=SITE_TANGO)
        named = Room("tango-" + OTHER, "Other", site=SITE_TANGO, handle="mine")
        self.fake.add_streamer(OTHER, ["something-else", "mine"], "Other", live=False)
        self.store.add(bare)
        self.store.add(named)
        app = self.make_app(api)
        app.monitor.start_room(bare)
        app.monitor.start_room(named)
        self.assertTrue(h.wait_until(lambda: {room.key: room.handle for room in self.store.snapshot()}[bare.key] != "", 8))
        self.assertTrue(h.wait_until(lambda: self.fake.hits(tf.PROFILE) >= 2, 8), "both rooms were looked at")
        handles = {room.key: room.handle for room in self.store.snapshot()}
        self.assertEqual(handles, {bare.key: "demostreamer01", named.key: "mine"}, "the first alias; a stored name is not touched")
        self.assertIn("demostreamer01", (self.base / "rooms.json").read_text(encoding="utf-8"), "saved at once")


class RecordingTests(AppCase):
    def test_a_tango_room_added_by_a_link_is_recorded_and_the_stop_path_leaves_no_thread(self) -> None:
        self.start_fake(tf.TangoFake().start())
        api = make_api(self.fake, clock=time.monotonic)
        self.addCleanup(api.close)
        app = self.make_app(api)
        app.backend.add_room("https://www.tango.me/demostreamer01", "")
        room = self.store.snapshot()[0]
        self.assertTrue(h.wait_until(lambda: status_key(app.monitor.status_for(room)) == STATUS_RECORDING, 12), app.monitor.status_for(room))
        began = time.monotonic()
        time.sleep(6)  # the token is refreshed every 4.5 s
        self.assertEqual(app.tango_tokens.registered, 1)
        self.assertEqual(sum(thread.name == "tango-token" for thread in threading.enumerate()), 1)
        # the existing stop path: the monitor's stop (rooms close in seconds), then the services' stop
        self.assertTrue(app.monitor.stop(10))
        elapsed = time.monotonic() - began
        app.stop_services()
        self.assertTrue(app.shutdown_done)
        files = sorted(app.paths.room_dir(room).rglob("*.mp4"))
        self.assertEqual(len(files), 1)
        has_moov, duration = mp4_has_moov(files[0])
        self.assertTrue(has_moov, "a complete MP4")
        self.assertGreater(duration, elapsed - 1.0)
        self.assertGreaterEqual(self.fake.tokens_issued, 2, "the token was refreshed while recording")
        for endpoint in (tf.MASTER, tf.PLAYLIST, tf.SEGMENT):
            self.assertNotIn(401, self.fake.statuses(endpoint), endpoint)
        self.assertTrue(h.wait_until(lambda: not app.tango_tokens.running, 3), "the refresher ended")
        self.assertEqual(sum(thread.name == "tango-token" for thread in threading.enumerate()), 0, "no stray thread")
        issued = self.fake.tokens_issued
        time.sleep(0.8)
        self.assertEqual(self.fake.tokens_issued, issued, "and it fetches no more tokens")


if __name__ == "__main__":
    unittest.main(verbosity=2)
