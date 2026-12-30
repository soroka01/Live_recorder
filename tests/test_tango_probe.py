"""TangoProbe (live_recorder/streaming/tango/probe.py) and SiteProbe (live_recorder/streaming/probe.py): what a poll answers for each
state of a streamer, the verdict that is asked for once per broadcast, the profile cache, parallel probes, the log lines, a site that
is switched off (through the real Monitor: a status, no traceback) and the dispatch by the room's site. The fake Tango server and a
stub API (for the cases the fake cannot produce); no real network."""
from __future__ import annotations

import logging
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

h.build_sandbox()

import tango_fake as tf  # noqa: E402
from tango_support import SleepClock, fast_fake, make_api  # noqa: E402

from live_recorder.activity import Activity  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.sites import SITE_BIGO, SITE_TANGO  # noqa: E402
from live_recorder.i18n import status_key, tr  # noqa: E402
from live_recorder.streaming.monitor import STATUS_NO_STREAM, STATUS_OFFLINE, STATUS_PRIVATE, Monitor  # noqa: E402
from live_recorder.streaming.probe import TANGO_DISABLED_TEXT, ProbeResult, RoomProbe, SiteDisabled, SiteProbe  # noqa: E402
from live_recorder.streaming.tango.api import TangoError, TangoProfile, TangoTiming, WatchResult  # noqa: E402
from live_recorder.streaming.tango.probe import TangoProbe, TangoProbeTiming  # noqa: E402
from live_recorder.streaming.tango.resolve import page_is_premium  # noqa: E402
from live_recorder.streaming.tango.stream import TangoStream  # noqa: E402
from live_recorder.streaming.tango.tokens import CdnTokenService  # noqa: E402

ACCOUNT = "DemoAccount01XXXXXXXXX"
OTHER = "B" * 22
ROOM = Room("tango-" + ACCOUNT, "Storm Tiger", handle="demostreamer01")
OTHER_ROOM = Room("tango-" + OTHER, "Other")


class ProbeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = fast_fake()
        self.addCleanup(self.fake.stop)
        self.fake.add_streamer(ACCOUNT, ["demostreamer01", "old-name"], "Storm Tiger \U0001F42F")  # a tiger in the name
        self.clock = SleepClock()
        self.api = make_api(self.fake, clock=self.clock)
        self.addCleanup(self.api.close)
        self.tokens = CdnTokenService(self.api)
        self.addCleanup(self.tokens.close)
        self.probe = TangoProbe(self.api, self.tokens, https_only_covers=False)

    def thumb(self) -> str:
        return f"{self.fake.base_url}/img/thumb/{self.fake.stream_id(ACCOUNT)}.png"

    def picture(self) -> str:
        return f"{self.fake.base_url}/img/profile/{ACCOUNT}.png"


class MappingTests(ProbeCase):
    def test_a_streamer_who_is_not_live(self) -> None:
        self.fake.set_live(ACCOUNT, False)
        result = self.probe.probe(ROOM)
        self.assertEqual(result, ProbeResult(False, None, cover=self.picture()))
        self.assertEqual((self.fake.hits(tf.STREAM_ID), self.fake.hits(tf.WATCH), self.fake.hits(tf.PROFILE)), (1, 0, 1), "no viewer join for a poll")

    def test_a_public_live_stream(self) -> None:
        result = self.probe.probe(ROOM)
        self.assertTrue(result.is_live)
        self.assertIsInstance(result.stream, TangoStream)
        self.assertEqual((result.topic, result.nick, result.cover), ("", "Storm Tiger", self.thumb()), "the emoji of the name is dropped")
        self.assertEqual(self.fake.hits(tf.WATCH), 1)
        self.assertEqual(self.fake.requests(tf.STREAM_ID)[0].query["broadcasterId"], ACCOUNT, "the case of the account id is kept")
        self.assertEqual(self.fake.hits(tf.MASTER), 0, "probing does not touch the CDN")

    def test_covers_are_https_only_unless_the_test_flag_is_off(self) -> None:
        strict = TangoProbe(self.api, self.tokens)  # the fake's picture URLs are plain http
        self.assertEqual(strict.probe(ROOM).cover, "")
        self.fake.update_streamer(ACCOUNT, thumbnail="https://img.example.com/live.png")
        self.fake.set_live(ACCOUNT, False)
        self.fake.set_live(ACCOUNT, True)  # (a new broadcast: the verdict of the old one is not asked again)
        self.assertEqual(strict.probe(ROOM).cover, "https://img.example.com/live.png")
        self.fake.set_live(ACCOUNT, False)
        self.assertEqual(strict.probe(ROOM).cover, "", "offline: the profile picture is http too")
        self.assertEqual(self.probe.probe(ROOM).cover, self.picture(), "the test flag allows it")

    def test_a_live_stream_without_a_thumbnail_uses_the_profile_picture(self) -> None:
        self.fake.update_streamer(ACCOUNT, thumbnail="ftp://nowhere/x.png")
        self.assertEqual(self.probe.probe(ROOM).cover, self.picture())

    def test_a_private_stream_is_online_without_a_stream_and_says_why(self) -> None:
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.stream, result.topic, result.nick), (True, None, "закрытый эфир (PRIVATE)", "Storm Tiger"))
        self.assertEqual(self.fake.hits(tf.MASTER), 0)

    def test_a_stream_that_is_not_living_says_its_status(self) -> None:
        self.fake.set_status(ACCOUNT, "PAUSED")
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.stream, result.topic), (True, None, "эфир не идёт (PAUSED)"))

    def test_watch_says_the_broadcast_is_over_while_the_id_lingers(self) -> None:
        self.fake.end_stream(ACCOUNT, stale_id=True)
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.stream), (False, None))
        self.assertFalse(self.probe.probe(ROOM).is_live)
        self.assertEqual(self.fake.hits(tf.WATCH), 2, "not remembered: asked at every poll while the id lingers (an ended broadcast is not joined)")
        self.assertEqual(self.fake.watches(ACCOUNT), 0)

    def test_a_watch_refused_by_http_is_online_without_a_stream_and_a_warning(self) -> None:
        for status in (503, 403):
            self.fake.fail(tf.WATCH, status=status)
            with self.assertLogs("live_recorder", "WARNING") as logged:
                result = self.probe.probe(ROOM)
            self.assertEqual((result.is_live, result.stream, result.topic), (True, None, f"Tango отказал (HTTP {status})"))
            self.assertTrue(any(f"HTTP {status}" in line for line in logged.output))
            self.fake.clear_failures()
        self.assertIsInstance(self.probe.probe(ROOM).stream, TangoStream, "the next poll asks again (a refusal is not remembered)")

    def test_a_watch_that_cannot_reach_tango_is_an_error(self) -> None:
        self.fake.fail(tf.WATCH, drop=True)
        with self.assertRaises(TangoError) as caught:
            self.probe.probe(ROOM)
        self.assertIsNone(caught.exception.status)
        self.fake.clear_failures()
        self.assertTrue(self.probe.probe(ROOM).is_live)

    def test_a_poll_that_fails_is_an_error_for_the_monitor(self) -> None:
        self.fake.fail(tf.STREAM_ID, status=503)
        with self.assertRaises(TangoError) as caught:
            self.probe.probe(ROOM)
        self.assertEqual(caught.exception.status, 503)
        self.fake.clear_failures()
        self.fake.fail(tf.STREAM_ID, drop=True)
        with self.assertRaises(TangoError):
            self.probe.probe(ROOM)

    def test_a_profile_that_cannot_be_read_does_not_fail_the_poll(self) -> None:
        self.fake.fail(tf.PROFILE, status=500)
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.nick, result.cover), (True, "", self.thumb()))
        self.assertIsInstance(result.stream, TangoStream)
        self.fake.clear_failures()
        self.assertEqual(self.probe.probe(ROOM).nick, "Storm Tiger", "asked again at the next poll")

    def test_an_unknown_account_is_offline_without_a_profile(self) -> None:
        result = self.probe.probe(Room("tango-" + "Z" * 22, "Nobody"))
        self.assertEqual(result, ProbeResult(False, None, cover=""))

    def test_the_nick_falls_back_to_the_handle(self) -> None:
        self.fake.update_streamer(ACCOUNT, name="\U0001F42F\U0001F525")
        self.assertEqual(self.probe.probe(ROOM).nick, "demostreamer01")

    def test_it_implements_the_room_probe_protocol(self) -> None:
        probe: RoomProbe = self.probe
        self.assertTrue(callable(probe.probe))


class VerdictCacheTests(ProbeCase):
    def test_one_watch_per_broadcast_however_many_polls(self) -> None:
        streams = [self.probe.probe(ROOM).stream for _ in range(5)]
        self.assertEqual((self.fake.hits(tf.STREAM_ID), self.fake.watches(ACCOUNT)), (5, 1))
        self.assertEqual(len({id(stream.entry) for stream in streams}), 1, "every stream of the broadcast shares one verdict")

    def test_polls_never_ask_again_for_a_recordable_broadcast(self) -> None:
        self.probe.probe(ROOM)
        self.clock.advance(3600)
        self.assertIsInstance(self.probe.probe(ROOM).stream, TangoStream)
        self.assertEqual(self.fake.watches(ACCOUNT), 1, "only a stream that is opened asks again (after 45 s), not a poll")

    def test_a_new_broadcast_is_joined_once(self) -> None:
        self.probe.probe(ROOM)
        self.fake.set_live(ACCOUNT, False)
        self.assertFalse(self.probe.probe(ROOM).is_live)
        self.fake.set_live(ACCOUNT, True)
        for _ in range(3):
            self.assertTrue(self.probe.probe(ROOM).is_live)
        self.assertEqual(self.fake.watches(ACCOUNT), 1, "watches() counts the CURRENT broadcast")
        self.assertEqual(self.fake.hits(tf.WATCH), 2)

    def test_a_broadcast_that_cannot_be_recorded_is_looked_at_again_after_a_minute(self) -> None:
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        self.probe.probe(ROOM)
        self.fake.set_kind(ACCOUNT, "PUBLIC")
        self.clock.advance(59)
        self.assertEqual(self.probe.probe(ROOM).topic, "закрытый эфир (PRIVATE)")
        self.assertEqual(self.fake.hits(tf.WATCH), 1)
        self.clock.advance(2)
        result = self.probe.probe(ROOM)
        self.assertIsInstance(result.stream, TangoStream, "it became public: recorded")
        self.assertEqual(self.fake.hits(tf.WATCH), 2)
        self.probe.probe(ROOM)
        self.assertEqual(self.fake.hits(tf.WATCH), 2)

    def test_the_recheck_time_is_read_when_it_is_needed(self) -> None:
        self.fake.set_status(ACCOUNT, "PAUSED")
        self.probe.probe(ROOM)
        self.probe.timing = TangoProbeTiming(blocked_recheck=5.0)
        self.fake.set_status(ACCOUNT, "LIVING")
        self.clock.advance(6)
        self.assertIsInstance(self.probe.probe(ROOM).stream, TangoStream)
        self.assertEqual(TangoProbeTiming().blocked_recheck, 60.0)

    def test_the_problem_is_written_to_the_log_once_per_broadcast(self) -> None:
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        with self.assertLogs("live_recorder", "INFO") as logged:
            for _ in range(4):
                self.probe.probe(ROOM)
        self.assertEqual(len([line for line in logged.output if "closed broadcast (PRIVATE)" in line]), 1)
        self.fake.set_live(ACCOUNT, False)
        self.fake.set_live(ACCOUNT, True)
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        with self.assertLogs("live_recorder", "INFO") as logged:
            self.probe.probe(ROOM)
            self.probe.probe(ROOM)
        self.assertEqual(len([line for line in logged.output if "closed broadcast (PRIVATE)" in line]), 1, "a new broadcast is news again")


class ProfileCacheTests(ProbeCase):
    def test_the_profile_is_asked_once_for_six_hours(self) -> None:
        for _ in range(4):
            self.probe.probe(ROOM)
        self.assertEqual(self.fake.hits(tf.PROFILE), 1)
        self.clock.advance(6 * 3600 - 10)
        self.probe.probe(ROOM)
        self.assertEqual(self.fake.hits(tf.PROFILE), 1)
        self.clock.advance(20)
        self.probe.probe(ROOM)
        self.assertEqual(self.fake.hits(tf.PROFILE), 2)

    def test_the_ttl_is_read_when_it_is_needed(self) -> None:
        self.probe.probe(ROOM)
        self.api.timing = replace(self.api.timing, profile_ttl=10.0)
        self.clock.advance(11)
        self.probe.probe(ROOM)
        self.assertEqual(self.fake.hits(tf.PROFILE), 2)

    def test_a_stale_profile_is_kept_when_the_refresh_fails(self) -> None:
        self.probe.probe(ROOM)
        self.fake.fail(tf.PROFILE, status=500)
        self.clock.advance(6 * 3600 + 1)
        self.assertEqual(self.probe.probe(ROOM).nick, "Storm Tiger")

    def test_an_unknown_account_is_not_asked_about_again_at_every_poll(self) -> None:
        room = Room("tango-" + "Z" * 22, "Nobody")
        for _ in range(3):
            self.probe.probe(room)
        self.assertEqual(self.fake.hits(tf.PROFILE), 1)

    def test_the_profile_is_asked_with_the_short_timeout(self) -> None:
        from tango_support import Factory

        factory = Factory()
        api = make_api(self.fake, factory=factory, clock=self.clock)
        self.addCleanup(api.close)
        TangoProbe(api, self.tokens).probe(ROOM)
        timeouts = {url.rsplit("/", 1)[-1]: timeout for _, url, timeout in factory.log}
        self.assertEqual(timeouts["single"], api.timing.resolve_timeout)
        self.assertEqual(timeouts["id"], api.timing.request_timeout)


BARE_ROOM = Room("tango-" + ACCOUNT, "Storm Tiger", site=SITE_TANGO)  # imported from a folder: no handle yet


class HandleHookTests(ProbeCase):
    """`on_handle(room key, handle)`: a room without a handle learns its name from the profile that is fetched anyway."""

    def setUp(self) -> None:
        super().setUp()
        self.told: list[tuple[str, str]] = []
        self.probe = TangoProbe(self.api, self.tokens, https_only_covers=False, on_handle=lambda key, handle: self.told.append((key, handle)))

    def test_a_room_without_a_handle_is_told_the_first_alias_once(self) -> None:
        for _ in range(3):
            self.probe.probe(BARE_ROOM)
        self.assertEqual(self.told, [(BARE_ROOM.key, "demostreamer01")], "the first alias, and not again at every poll")

    def test_an_offline_streamer_tells_the_handle_too(self) -> None:
        self.fake.set_live(ACCOUNT, False)
        self.assertFalse(self.probe.probe(BARE_ROOM).is_live)
        self.assertEqual(self.told, [(BARE_ROOM.key, "demostreamer01")])

    def test_a_room_with_a_handle_is_never_told_one(self) -> None:
        self.probe.probe(ROOM)  # handle "demostreamer01" is stored; the profile's first alias is the same, the next one differs
        self.fake.update_streamer(ACCOUNT, aliases=["renamed", "demostreamer01"])
        self.clock.advance(7 * 3600)  # the profile is fetched again and its aliases are in another order
        self.probe.probe(ROOM)
        self.assertEqual(self.fake.hits(tf.PROFILE), 2)
        self.assertEqual(self.told, [], "a stored name is not replaced: a streamer has several, and they change places")

    def test_a_changed_profile_is_told_again_to_a_room_that_still_has_no_handle(self) -> None:
        self.probe.probe(BARE_ROOM)
        self.fake.update_streamer(ACCOUNT, aliases=["renamed"])
        self.clock.advance(7 * 3600)
        self.probe.probe(BARE_ROOM)
        self.assertEqual([handle for _, handle in self.told], ["demostreamer01", "renamed"])

    def test_no_profile_or_no_alias_tells_nothing(self) -> None:
        self.fake.fail(tf.PROFILE, status=500)
        self.probe.probe(BARE_ROOM)
        self.fake.clear_failures()
        self.fake.update_streamer(ACCOUNT, aliases=[])
        self.clock.advance(7 * 3600)
        self.probe.probe(BARE_ROOM)
        self.assertEqual(self.told, [])

    def test_a_failing_callback_never_fails_the_poll_and_is_asked_again(self) -> None:
        attempts: list[str] = []

        def broken(key: str, handle: str) -> None:
            attempts.append(handle)
            raise OSError("disk full")

        probe = TangoProbe(self.api, self.tokens, https_only_covers=False, on_handle=broken)
        with self.assertLogs("live_recorder", "WARNING") as logged:
            result = probe.probe(BARE_ROOM)
        self.assertTrue(result.is_live)
        self.assertIsNotNone(result.stream)
        self.assertTrue(any("was not saved" in line for line in logged.output))
        probe.probe(BARE_ROOM)
        self.assertEqual(len(attempts), 2, "not told yet: tried again at the next poll")

    def test_the_callback_runs_without_a_lock_of_the_probe(self) -> None:
        free: list[bool] = []

        def spy(key: str, handle: str) -> None:
            got = self.probe._lock.acquire(blocking=False)
            if got:
                self.probe._lock.release()
            free.append(got)

        probe = TangoProbe(self.api, self.tokens, https_only_covers=False, on_handle=spy)
        self.probe = probe
        probe.probe(BARE_ROOM)
        self.assertEqual(free, [True])

    def test_without_a_callback_nothing_happens(self) -> None:
        probe = TangoProbe(self.api, self.tokens, https_only_covers=False)
        self.assertIsNone(probe.on_handle)
        self.assertTrue(probe.probe(BARE_ROOM).is_live)


class StubApi:
    """What TangoProbe needs of TangoApi, with every answer set by the test (and `watch` can be held on a gate)."""

    def __init__(self) -> None:
        self.clock = SleepClock()
        self.timing = TangoTiming()
        self.live: dict[str, str | None] = {}
        self.results: dict[str, WatchResult] = {}
        self.watched: list[str] = []
        self.gates: dict[str, threading.Event] = {}
        self.pages: dict = {}  # stream id -> the page (None: no such page; an exception: raised)
        self.page_requests: list[tuple[str, float | None]] = []
        self.inside: dict[str, threading.Event] = {}
        self.lock = threading.Lock()

    def live_stream_id(self, account, *, timeout=None, deadline=None):
        return self.live.get(account)

    def watch(self, stream_id, *, timeout=None, deadline=None):
        with self.lock:
            self.watched.append(stream_id)
        if stream_id in self.inside:
            self.inside[stream_id].set()
        if stream_id in self.gates:
            self.gates[stream_id].wait(10)
        return self.results[stream_id]

    def stream_page(self, stream_id, *, timeout=None, deadline=None):
        self.page_requests.append((stream_id, timeout))
        page = self.pages.get(stream_id)
        if isinstance(page, Exception):
            raise page
        return page

    def profile(self, account, *, timeout=None, deadline=None):
        return TangoProfile(account, "Name", ("handle",), "", "")


class StubCase(unittest.TestCase):
    def setUp(self) -> None:
        self.api = StubApi()
        self.tokens = CdnTokenService(self.api)  # type: ignore[arg-type]
        self.addCleanup(self.tokens.close)
        self.probe = TangoProbe(self.api, self.tokens)  # type: ignore[arg-type]

    @staticmethod
    def good(stream_id: str, account: str) -> WatchResult:
        return WatchResult("OK", stream_id, "LIVING", "PUBLIC", account, "", "https://cdn.example/master.m3u8")


class ParallelTests(StubCase):
    def test_probes_that_meet_join_the_broadcast_once(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = self.good("S" * 22, ACCOUNT)
        gate = self.api.gates["S" * 22] = threading.Event()
        started = threading.Barrier(8)

        def probe_it(_: int) -> ProbeResult:
            started.wait(5)
            return self.probe.probe(ROOM)

        with ThreadPoolExecutor(8) as pool:
            futures = [pool.submit(probe_it, number) for number in range(8)]
            time.sleep(0.3)
            gate.set()
            results = [future.result(5) for future in futures]
        self.assertEqual(self.api.watched, ["S" * 22], "the monitor and a live view do not both join")
        self.assertTrue(all(isinstance(result.stream, TangoStream) for result in results))

    def test_a_join_that_hangs_holds_back_only_its_own_streamer(self) -> None:
        for account, stream_id in ((ACCOUNT, "S" * 22), (OTHER, "T" * 22)):
            self.api.live[account] = stream_id
            self.api.results[stream_id] = self.good(stream_id, account)
        gate = self.api.gates["S" * 22] = threading.Event()
        self.api.inside["S" * 22] = threading.Event()
        held: list[ProbeResult] = []
        thread = threading.Thread(target=lambda: held.append(self.probe.probe(ROOM)), daemon=True)
        thread.start()
        self.assertTrue(self.api.inside["S" * 22].wait(5))
        started = time.monotonic()
        other = self.probe.probe(OTHER_ROOM)  # not blocked by the other streamer's join
        self.assertIsInstance(other.stream, TangoStream)
        self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(self.probe._lock.acquire(timeout=1), "the probe's own lock is not held across the network call")
        self.probe._lock.release()
        gate.set()
        thread.join(5)
        self.assertEqual(len(held), 1)

    def test_an_answer_that_is_not_ok_and_not_terminated_is_unavailable_not_offline(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = WatchResult("FAILED_EXPIRED")
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.stream, result.topic), (True, None, "эфир недоступен (FAILED_EXPIRED)"))
        self.assertEqual(self.probe.probe(ROOM).topic, "эфир недоступен (FAILED_EXPIRED)")
        self.assertEqual(len(self.api.watched), 1, "the refusal is remembered like any broadcast that cannot be recorded")

    def test_a_broadcast_that_needs_a_tango_login_says_so_and_is_logged_once(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = WatchResult("FAILED_UNAUTHORIZED")
        reason = "эфир только для вошедших в Tango (анонимно не записать)"
        with self.assertLogs("live_recorder", "INFO") as logs:
            first = self.probe.probe(ROOM)
            second = self.probe.probe(ROOM)
        self.assertEqual((first.is_live, first.stream, first.topic), (True, None, reason))
        self.assertEqual(second.topic, reason)
        self.assertEqual(len(self.api.watched), 1, "remembered: not asked again at every poll")
        self.assertEqual(len([line for line in logs.output if "broadcast only for signed-in Tango users" in line]), 1, "the log line is written once per broadcast")

    def test_a_refusal_is_looked_at_again_after_a_minute_not_at_every_poll(self) -> None:
        for code in ("FAILED_UNAUTHORIZED", "FAILED_EXPIRED"):
            with self.subTest(code=code):
                self.api.watched.clear()
                stream_id = code[7:8] * 22
                self.api.live[ACCOUNT] = stream_id
                self.api.results[stream_id] = WatchResult(code)
                self.probe._entries.clear()
                for _ in range(5):
                    self.probe.probe(ROOM)
                    self.api.clock.advance(10)
                self.assertEqual(len(self.api.watched), 1, "50 s of polls: one watch")
                self.api.clock.advance(15)  # 65 s after the first one
                self.probe.probe(ROOM)
                self.assertEqual(len(self.api.watched), 2, "after a minute it is asked once more")
                self.probe.probe(ROOM)
                self.assertEqual(len(self.api.watched), 2, "and then it is quiet again for a minute")

    def test_a_refusal_that_turns_into_a_public_stream_is_recorded(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = WatchResult("FAILED_UNAUTHORIZED")
        self.assertIsNone(self.probe.probe(ROOM).stream)
        self.api.results["S" * 22] = self.good("S" * 22, ACCOUNT)
        self.api.clock.advance(61)
        self.assertIsInstance(self.probe.probe(ROOM).stream, TangoStream)

    def test_a_new_broadcast_after_a_refusal_is_watched_at_once(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = WatchResult("FAILED_UNAUTHORIZED")
        self.probe.probe(ROOM)
        self.api.live[ACCOUNT] = "T" * 22  # the streamer went live again with another stream id, seconds later
        self.api.results["T" * 22] = self.good("T" * 22, ACCOUNT)
        self.api.clock.advance(5)
        self.assertIsInstance(self.probe.probe(ROOM).stream, TangoStream)
        self.assertEqual(self.api.watched, ["S" * 22, "T" * 22])

    def test_a_terminated_answer_is_still_asked_at_every_poll(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = WatchResult("FAILED_TERMINATED")
        self.assertFalse(self.probe.probe(ROOM).is_live)
        self.assertFalse(self.probe.probe(ROOM).is_live)
        self.assertEqual(len(self.api.watched), 2)

    def test_a_stream_without_a_master_url_says_so(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = WatchResult("OK", "S" * 22, "LIVING", "PUBLIC", ACCOUNT)
        self.assertEqual(self.probe.probe(ROOM).topic, "Tango не дал ссылку на поток")


def title_page(title: str, *, og: bool = True) -> str:
    tag = f'<meta property="og:title" content="{title}">' if og else ""
    return f"<!doctype html><html><head><title>{title}</title>{tag}</head><body></body></html>"


class PageTitleTests(unittest.TestCase):
    """`page_is_premium`: the whole word Premium in the title of the page of a broadcast."""

    def test_the_premium_titles_of_the_real_pages(self) -> None:
        for title in ("Anna (@anna_1) - Premium Live on Tango", "Anna (@anna_1) - Premium Hot Live on Tango", "x (@y) - PREMIUM live on tango"):
            with self.subTest(title):
                self.assertTrue(page_is_premium(title_page(title)))
                self.assertTrue(page_is_premium(title_page(title, og=False)), "the <title> does when there is no og:title")

    def test_a_plain_page_and_the_generic_page_are_not_premium(self) -> None:
        for title in ("Anna (@anna_1) is Live on Tango", "Tango - Live Video Chat", "Anna (@anna_1) is Live on Tango &amp; more"):
            with self.subTest(title):
                self.assertFalse(page_is_premium(title_page(title)))
        self.assertFalse(page_is_premium(""))
        self.assertFalse(page_is_premium("<html><body>Premium Premium</body></html>"), "only the title is read")

    def test_only_the_whole_word_counts_and_a_streamer_called_premium_does_not_make_a_public_show_paid(self) -> None:
        self.assertFalse(page_is_premium(title_page("Anna (@anna_1) - Premiumish Live on Tango")))
        self.assertFalse(page_is_premium(title_page("Premium Queen (@premium_queen) is Live on Tango")))
        self.assertFalse(page_is_premium(title_page("Premium (@premium) is Live on Tango")))
        self.assertTrue(page_is_premium(title_page("Premium Queen (@premium_queen) - Premium Live on Tango")))
        self.assertTrue(page_is_premium(title_page("A (b) (@anna_1) - Premium Live on Tango")), "a bracket in the name")

    def test_the_other_attribute_order_and_entities(self) -> None:
        page = '<meta content="Anna (@a) - Premium Live on Tango" property="og:title">'
        self.assertTrue(page_is_premium(page))
        self.assertTrue(page_is_premium(title_page("Anna (@a) &#45; Premium Live on Tango")))


class PremiumShowTests(ProbeCase):
    """A paid (Premium) show on the fake server: watch refuses with FAILED_UNAUTHORIZED, the page says Premium."""

    GENERIC = "эфир только для вошедших в Tango (анонимно не записать)"

    def setUp(self) -> None:
        super().setUp()
        self.fake.set_premium(ACCOUNT)

    def test_a_premium_show_is_private_online_without_a_stream(self) -> None:
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.stream, result.topic, result.private, result.nick), (True, None, "PRIVATE", True, "Storm Tiger"))
        self.assertEqual(self.fake.requests(tf.PAGE)[0].path, f"/stream/{self.fake.stream_id(ACCOUNT)}")
        self.assertEqual(self.fake.requests(tf.PAGE)[0].headers["accept-language"], "en")
        self.assertEqual(self.fake.hits(tf.MASTER), 0)

    def test_the_hot_variant_is_private_too(self) -> None:
        self.fake.set_premium(ACCOUNT, hot=True)
        result = self.probe.probe(ROOM)
        self.assertEqual((result.topic, result.private), ("PRIVATE", True))

    def test_a_plain_poll_result_is_not_private(self) -> None:
        self.fake.clear_premium(ACCOUNT)
        result = self.probe.probe(ROOM)
        self.assertEqual((result.private, ProbeResult(True).private), (False, False))
        self.assertEqual(self.fake.hits(tf.PAGE), 0, "the page is only read after a refusal")

    def test_the_page_and_the_watch_are_asked_once_not_at_every_poll(self) -> None:
        for _ in range(6):
            self.assertTrue(self.probe.probe(ROOM).private)
            self.clock.advance(5)
        self.assertEqual((self.fake.hits(tf.WATCH), self.fake.hits(tf.PAGE)), (1, 1))

    def test_a_refresh_after_a_minute_asks_watch_again_but_keeps_the_known_answer(self) -> None:
        self.probe.probe(ROOM)
        self.clock.advance(61)
        self.assertTrue(self.probe.probe(ROOM).private)
        self.assertEqual((self.fake.hits(tf.WATCH), self.fake.hits(tf.PAGE)), (2, 1), "a show does not turn paid or free half way")

    def test_the_log_line_is_written_once_per_broadcast(self) -> None:
        with self.assertLogs("live_recorder", "INFO") as logged:
            for _ in range(4):
                self.probe.probe(ROOM)
        lines = [line for line in logged.output if f"Tango: {ROOM.folder_name}: PRIVATE" in line]
        self.assertEqual(len(lines), 1, logged.output)
        self.assertFalse(any("cannot be recorded anonymously" in line for line in logged.output))

    def test_a_page_that_cannot_be_fetched_falls_back_to_the_generic_text_and_never_fails_the_poll(self) -> None:
        self.fake.fail(tf.PAGE, status=503)
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.stream, result.topic, result.private), (True, None, self.GENERIC, False))
        self.fake.fail(tf.PAGE, drop=True)
        self.clock.advance(61)
        self.assertFalse(self.probe.probe(ROOM).private, "a dropped connection is not an error of the poll either")
        self.fake.clear_failures()
        self.assertEqual(self.probe.probe(ROOM).topic, self.GENERIC, "within the minute: not asked")
        self.clock.advance(61)
        result = self.probe.probe(ROOM)
        self.assertEqual((result.topic, result.private), ("PRIVATE", True), "the next refresh reads the page again")

    def test_a_new_broadcast_is_judged_again_and_a_stale_private_is_not_kept(self) -> None:
        self.assertTrue(self.probe.probe(ROOM).private)
        self.fake.set_live(ACCOUNT, False)
        self.assertFalse(self.probe.probe(ROOM).is_live)
        self.fake.set_live(ACCOUNT, True)  # a new stream id, not premium
        result = self.probe.probe(ROOM)
        self.assertIsInstance(result.stream, TangoStream)
        self.assertEqual((result.private, result.topic), (False, ""))
        self.fake.set_live(ACCOUNT, False)
        self.fake.set_live(ACCOUNT, True)
        self.fake.set_premium(ACCOUNT)  # and a paid one again: the page is read for it
        self.assertTrue(self.probe.probe(ROOM).private)
        self.assertEqual(self.fake.hits(tf.PAGE), 2)

    def test_a_show_that_turns_public_is_recorded(self) -> None:
        self.assertTrue(self.probe.probe(ROOM).private)
        self.fake.clear_premium(ACCOUNT)
        self.clock.advance(61)
        result = self.probe.probe(ROOM)
        self.assertEqual((type(result.stream), result.private), (TangoStream, False))


class RefusalWithoutPremiumTests(StubCase):
    """FAILED_UNAUTHORIZED for a broadcast whose page is not a Premium one keeps the old text; other refusals are unchanged."""

    GENERIC = "эфир только для вошедших в Tango (анонимно не записать)"

    def refuse(self, code: str = "FAILED_UNAUTHORIZED") -> str:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = WatchResult(code)
        return "S" * 22

    def test_a_plain_refusal_keeps_the_generic_text(self) -> None:
        stream_id = self.refuse()
        self.api.pages[stream_id] = title_page("Name (@handle) is Live on Tango")
        result = self.probe.probe(ROOM)
        self.assertEqual((result.is_live, result.stream, result.topic, result.private), (True, None, self.GENERIC, False))
        self.assertEqual(len(self.api.page_requests), 1)
        self.probe.probe(ROOM)
        self.assertEqual(len(self.api.page_requests), 1, "known (not premium): not read again")

    def test_a_premium_page_is_private_and_is_read_with_the_short_timeout(self) -> None:
        stream_id = self.refuse()
        self.api.pages[stream_id] = title_page("Name (@handle) - Premium Live on Tango")
        result = self.probe.probe(ROOM)
        self.assertEqual((result.topic, result.private), ("PRIVATE", True))
        self.assertEqual(self.api.page_requests, [(stream_id, self.api.timing.resolve_timeout)])

    def test_a_missing_page_or_an_error_is_the_generic_text_and_is_asked_again_at_the_next_refresh(self) -> None:
        stream_id = self.refuse()
        for page in (None, TangoError("Tango не ответил за 8 с"), TangoError("Tango отказал (HTTP 403)", 403), RuntimeError("boom")):
            with self.subTest(page=page):
                self.probe._entries.clear()
                self.api.page_requests.clear()
                self.api.pages[stream_id] = page
                result = self.probe.probe(ROOM)
                self.assertEqual((result.topic, result.private), (self.GENERIC, False))
                self.api.clock.advance(61)
                self.api.pages[stream_id] = title_page("Name (@handle) - Premium Live on Tango")
                self.assertTrue(self.probe.probe(ROOM).private)
                self.assertEqual(len(self.api.page_requests), 2)

    def test_the_other_refusals_do_not_read_the_page(self) -> None:
        for code in ("FAILED_EXPIRED", "FAILED_TERMINATED"):
            with self.subTest(code=code):
                stream_id = self.refuse(code)
                self.api.pages[stream_id] = title_page("Name (@handle) - Premium Live on Tango")
                self.probe._entries.clear()
                result = self.probe.probe(ROOM)
                self.assertFalse(result.private)
                self.assertEqual(self.api.page_requests, [])

    def test_a_public_stream_and_a_closed_kind_are_not_private(self) -> None:
        self.api.live[ACCOUNT] = "S" * 22
        self.api.results["S" * 22] = self.good("S" * 22, ACCOUNT)
        self.assertFalse(self.probe.probe(ROOM).private)
        self.api.live[ACCOUNT] = "T" * 22
        self.api.results["T" * 22] = WatchResult("OK", "T" * 22, "LIVING", "PRIVATE", ACCOUNT)
        result = self.probe.probe(ROOM)
        self.assertEqual((result.topic, result.private), ("закрытый эфир (PRIVATE)", False), "a kind is not the paid show")
        self.assertEqual(self.api.page_requests, [])


class PrivateInTheMonitorTests(unittest.TestCase):
    """The real Monitor with the real TangoProbe on the fake: the status text of the room."""

    def make_monitor(self, probe, room: Room):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RoomStore(Path(tmp.name) / "rooms.json")
        store.add(room)
        timing = h.quiet_monitor_timing(poll_seconds=0.05, error_backoff_max_seconds=0.1)
        monitor = Monitor(store, h.paths(Path(tmp.name), Path(tmp.name) / "recordings"), probe, h.StubRecorder(lambda *args: 0), Activity(h.paths(Path(tmp.name))), timing=timing)
        self.addCleanup(h.stop_monitor, monitor)
        return monitor

    def test_a_paid_show_has_its_own_status_and_the_room_goes_back_to_normal(self) -> None:
        fake = fast_fake()
        self.addCleanup(fake.stop)
        fake.add_streamer(ACCOUNT, ["demostreamer01"], "Storm Tiger")
        fake.set_premium(ACCOUNT)
        api = make_api(fake, clock=SleepClock())
        self.addCleanup(api.close)
        tokens = CdnTokenService(api)
        self.addCleanup(tokens.close)
        monitor = self.make_monitor(TangoProbe(api, tokens, https_only_covers=False), ROOM)
        monitor.start()
        self.assertEqual(STATUS_PRIVATE, "PRIVATE")
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(ROOM)) == STATUS_PRIVATE, 5), monitor.status_for(ROOM))
        self.assertNotEqual(status_key(monitor.status_for(ROOM)), STATUS_NO_STREAM)
        self.assertEqual(monitor.meta_for(ROOM)[1], "PRIVATE", "the topic carries the same label")
        self.assertIn((ROOM.folder_name, "PRIVATE"), [(name, text) for _stamp, name, text in monitor.recent_events(20)], "it is in the feed")
        fake.set_live(ACCOUNT, False)  # the show ends
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(ROOM)) == STATUS_OFFLINE, 5), monitor.status_for(ROOM))
        self.assertEqual(monitor.meta_for(ROOM)[1], "", "the topic is cleared")

    def test_a_result_without_the_flag_keeps_the_old_status(self) -> None:
        class Probe:
            def probe(self, room):
                return ProbeResult(True, None, topic="закрытый эфир (PRIVATE)")

        other = Room("tango-" + OTHER, "Other")
        monitor = self.make_monitor(Probe(), other)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(other)) == STATUS_NO_STREAM, 5), monitor.status_for(other))


class FakeProbe:
    def __init__(self, result: ProbeResult) -> None:
        self.result, self.rooms = result, []

    def probe(self, room: Room) -> ProbeResult:
        self.rooms.append(room)
        return self.result


class SiteProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bigo = FakeProbe(ProbeResult(True, None, topic="bigo"))
        self.tango = FakeProbe(ProbeResult(True, None, topic="tango"))

    def test_each_room_goes_to_the_probe_of_its_site(self) -> None:
        router = SiteProbe({SITE_BIGO: self.bigo, SITE_TANGO: self.tango})
        bigo_room, tango_room = Room("amx123", "Bigo room"), Room("tango-" + ACCOUNT, "Tango room", site=SITE_TANGO)
        self.assertEqual(router.probe(bigo_room).topic, "bigo")
        self.assertEqual(router.probe(tango_room).topic, "tango")
        self.assertEqual((self.bigo.rooms, self.tango.rooms), ([bigo_room], [tango_room]))

    def test_the_site_is_the_effective_one_a_tango_id_without_a_stored_site_is_tango(self) -> None:
        router = SiteProbe({SITE_BIGO: self.bigo, SITE_TANGO: self.tango})
        self.assertEqual(router.probe(Room("tango-" + ACCOUNT, "No site stored")).topic, "tango")

    def test_a_disabled_site_raises_site_disabled_and_is_not_asked(self) -> None:
        router = SiteProbe({SITE_BIGO: self.bigo, SITE_TANGO: self.tango}, disabled={SITE_TANGO: TANGO_DISABLED_TEXT})
        with self.assertRaises(SiteDisabled) as caught:
            router.probe(Room("tango-" + ACCOUNT, "Tango room"))
        self.assertEqual(str(caught.exception), TANGO_DISABLED_TEXT)  # (the template: the status is made from it)
        self.assertIsInstance(caught.exception, RuntimeError)
        self.assertEqual(self.tango.rooms, [])
        self.assertEqual(router.probe(Room("amx123", "Bigo room")).topic, "bigo", "the other site is not affected")

    def test_a_disabled_site_needs_no_probe_at_all(self) -> None:
        router = SiteProbe({SITE_BIGO: self.bigo}, disabled={SITE_TANGO: TANGO_DISABLED_TEXT})
        with self.assertRaises(SiteDisabled):
            router.probe(Room("tango-" + ACCOUNT, "Tango room"))

    def test_a_site_without_a_probe_is_a_plain_error(self) -> None:
        router = SiteProbe({SITE_BIGO: self.bigo})
        with self.assertRaises(RuntimeError) as caught:
            router.probe(Room("tango-" + ACCOUNT, "Tango room"))
        self.assertNotIsInstance(caught.exception, SiteDisabled)
        self.assertIn("tango", str(caught.exception))

    def test_it_implements_the_room_probe_protocol_and_keeps_its_dicts_to_itself(self) -> None:
        probes = {SITE_BIGO: self.bigo}
        router = SiteProbe(probes)
        probes[SITE_TANGO] = self.tango
        with self.assertRaises(RuntimeError):
            router.probe(Room("tango-" + ACCOUNT, "Tango room"))
        site_probe: RoomProbe = router
        self.assertTrue(callable(site_probe.probe))


class DisabledSiteInTheMonitorTests(unittest.TestCase):
    """A Tango room of a program whose Tango is switched off: a status that says so, one line in the log, no traceback."""

    def test_the_room_shows_the_text_and_the_log_has_no_traceback(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RoomStore(Path(tmp.name) / "rooms.json")
        tango_room, bigo_room = Room("tango-" + ACCOUNT, "Storm Tiger"), Room("amx123", "Bigo room")
        store.add(tango_room)
        store.add(bigo_room)
        asked: list[str] = []

        class Bigo:
            def probe(self, room):
                asked.append(room.key)
                return ProbeResult(False, None)

        router = SiteProbe({SITE_BIGO: Bigo()}, disabled={SITE_TANGO: TANGO_DISABLED_TEXT})
        timing = h.quiet_monitor_timing(poll_seconds=0.05, error_backoff_max_seconds=0.1)
        monitor = Monitor(store, h.paths(Path(tmp.name), Path(tmp.name) / "recordings"), router, h.StubRecorder(lambda *args: 0), Activity(h.paths(Path(tmp.name))), timing=timing)
        records: list[logging.LogRecord] = []

        class Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler, logger = Collect(logging.DEBUG), logging.getLogger("live_recorder")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(h.stop_monitor, monitor)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: status_key(monitor.status_for(tango_room)) == TANGO_DISABLED_TEXT, 5), monitor.status_for(tango_room))
        time.sleep(0.8)  # several polls, with the backoff
        self.assertEqual(status_key(monitor.status_for(tango_room)), TANGO_DISABLED_TEXT)
        self.assertEqual(monitor.status_for(tango_room), tr(TANGO_DISABLED_TEXT))
        self.assertFalse(monitor.status_for(tango_room).startswith("ошибка"), "not reported as a failure (the bot would announce one)")
        self.assertEqual(status_key(monitor.status_for(bigo_room)), STATUS_OFFLINE)
        problems = [record for record in records if record.name == "live_recorder" and "Storm Tiger" in record.getMessage() and record.levelno >= logging.WARNING]
        self.assertEqual(len(problems), 1, [record.getMessage() for record in problems])
        self.assertIn(TANGO_DISABLED_TEXT, problems[0].getMessage())
        self.assertTrue(all(record.exc_info is None for record in records), "no traceback")
        self.assertGreaterEqual(len(asked), 3, "the Bigo room goes on being polled")


class TangoTroubleInTheMonitorTests(unittest.TestCase):
    """No network (or a slow Tango) at start-up: every Tango room fails at once. The status says why; the log gets ONE warning line per
    room and no traceback. A refusal of Tango (HTTP 4xx) is still logged with its traceback, once."""

    NO_NETWORK = "Не удалось связаться с Tango (нет сети или сайт недоступен)"

    def run_monitor(self, errors: dict[str, TangoError]) -> tuple[Monitor, list[Room], list[logging.LogRecord]]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RoomStore(Path(tmp.name) / "rooms.json")
        rooms = [Room("tango-" + letter * 22, f"Streamer {letter}") for letter in errors]
        for room in rooms:
            store.add(room)
        failing = {room.key: error for room, error in zip(rooms, errors.values())}

        class Probe:
            def probe(self, room):
                raise failing[room.key]

        timing = h.quiet_monitor_timing(poll_seconds=0.05, error_backoff_max_seconds=0.1)
        monitor = Monitor(store, h.paths(Path(tmp.name), Path(tmp.name) / "recordings"), Probe(), h.StubRecorder(lambda *args: 0), Activity(h.paths(Path(tmp.name))), timing=timing)
        records: list[logging.LogRecord] = []

        class Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler, logger = Collect(logging.DEBUG), logging.getLogger("live_recorder")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(h.stop_monitor, monitor)
        monitor.start()
        for room in rooms:
            self.assertTrue(h.wait_until(lambda room=room: monitor.status_for(room).startswith("ошибка"), 5), monitor.status_for(room))
        time.sleep(0.8)  # many more polls, with the backoff
        return monitor, rooms, records

    @staticmethod
    def problems(records: list[logging.LogRecord], room: Room) -> list[logging.LogRecord]:
        return [record for record in records if record.name == "live_recorder" and room.folder_name in record.getMessage() and record.levelno >= logging.WARNING]

    def test_a_network_failure_is_one_warning_line_per_room_without_a_traceback(self) -> None:
        monitor, rooms, records = self.run_monitor({letter: TangoError(self.NO_NETWORK) for letter in "ABC"})
        for room in rooms:
            self.assertEqual(monitor.status_for(room), f"ошибка: {self.NO_NETWORK}", "the status text is unchanged")
            lines = self.problems(records, room)
            self.assertEqual(len(lines), 1, [record.getMessage() for record in lines])
            self.assertIn(self.NO_NETWORK, lines[0].getMessage())
        self.assertTrue(all(record.exc_info is None for record in records), "no traceback at all")

    def test_a_timeout_and_a_server_error_are_quiet_in_the_same_way(self) -> None:
        errors = {"D": TangoError("Tango не ответил за 8 с"), "E": TangoError("Tango временно недоступен (HTTP 503)", 503)}
        monitor, rooms, records = self.run_monitor(errors)
        for room in rooms:
            self.assertEqual(len(self.problems(records, room)), 1)
        self.assertTrue(all(record.exc_info is None for record in records))

    def test_a_refusal_by_tango_keeps_its_traceback_once(self) -> None:
        monitor, rooms, records = self.run_monitor({"F": TangoError("Tango отказал (HTTP 403)", 403)})
        self.assertEqual(monitor.status_for(rooms[0]), "ошибка: Tango отказал (HTTP 403)")
        with_traceback = [record for record in records if record.exc_info is not None and rooms[0].folder_name in record.getMessage()]
        self.assertEqual(len(with_traceback), 1, "the first failure of a room that is not a network trouble is logged with its traceback")


if __name__ == "__main__":
    unittest.main()
