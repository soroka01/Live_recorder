"""The streaming package: the monitor reads its timing when it needs it, and the probe uses what it was given."""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import requests
from streamlink.exceptions import PluginError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder.activity import Activity  # noqa: E402
from live_recorder.core.settings import AppSettings  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.streaming.monitor import Monitor, MonitorTiming, RoomRuntime, stagger_offsets  # noqa: E402
from live_recorder.streaming.probe import BigoProbe, ProbeResult, SiteThrottled  # noqa: E402
from live_recorder.core.registry import RecordingRegistry  # noqa: E402
from live_recorder.streaming.recorder import StreamRecorder  # noqa: E402
from live_recorder.streaming.tails import StreamTails  # noqa: E402

NO_RECORDING = h.StubRecorder(lambda room, stream, stop, room_dir: 0)


class MonitorTimingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = h.paths(Path(self.tmp.name))
        self.store = RoomStore(Path(self.tmp.name) / "rooms.json")
        self.room = Room("tim1", "Timing")
        self.store.add(self.room)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_defaults(self) -> None:
        # The pause between two looks at a room (30 s) is the one the README promises; the others are the documented-in-code pauses.
        timing = MonitorTiming()
        self.assertEqual(
            (timing.poll_seconds, timing.recheck_after_recording_seconds, timing.error_backoff_max_seconds, timing.heartbeat_seconds),
            (30, 5, 120, 30),
        )
        self.assertEqual((timing.poll_jitter_fraction, timing.start_spread_seconds), (0.15, 8))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            timing.poll_seconds = 1  # type: ignore[misc]

    def test_the_pause_after_a_failure_is_read_when_it_is_needed(self) -> None:
        seen: list[float] = []

        def failing(room):
            seen.append(time.monotonic())
            raise RuntimeError("network down")

        monitor = Monitor(self.store, self.paths, h.StubProbe(failing), NO_RECORDING, Activity(self.paths), timing=h.quiet_monitor_timing())
        monitor.start()
        try:
            self.assertTrue(h.wait_until(lambda: len(seen) == 1, 5))
            time.sleep(0.3)
            self.assertEqual(len(seen), 1, "the default pause is long")
            monitor.timing = dataclasses.replace(monitor.timing, poll_seconds=0.2, error_backoff_max_seconds=0.4)
            monitor.check_now(self.room)  # wakes the wait that began with the old pause
            self.assertTrue(h.wait_until(lambda: len(seen) >= 6, 10), len(seen))
            gaps = [b - a for a, b in zip(seen[1:], seen[2:])]
            self.assertLess(max(gaps), 1.0, gaps)  # capped by the swapped-in maximum (0.4 s), not by the default 120 s
        finally:
            monitor.stop(5)

    def test_the_heartbeat_of_a_running_recording_is_read_when_it_is_needed(self) -> None:
        beats: list[str] = []

        class Activity:
            def note_live(self, key: str) -> None:
                beats.append(key)

        release = threading.Event()
        recorder = h.StubRecorder(lambda room, stream, stop, room_dir: (release.wait(15), 1)[1])
        monitor = Monitor(self.store, self.paths, h.StubProbe(ProbeResult(True, object())), recorder, Activity(), timing=h.quiet_monitor_timing())  # type: ignore[arg-type]
        monitor.start()
        try:
            self.assertTrue(h.wait_until(lambda: monitor.stream_for(self.room) is not None, 5), "recording started")
            before = len(beats)
            time.sleep(0.6)
            self.assertEqual(len(beats), before, "the default heartbeat is half a minute")
            monitor.timing = dataclasses.replace(monitor.timing, heartbeat_seconds=0.2)
            self.assertTrue(h.wait_until(lambda: len(beats) >= before + 3, 5), (before, len(beats)))
        finally:
            release.set()
            monitor.stop(10)


class StaggerTests(unittest.TestCase):
    def test_room_i_of_n_starts_at_i_times_spread_over_n(self) -> None:
        self.assertEqual(stagger_offsets(4, 8), [0.0, 2.0, 4.0, 6.0])
        self.assertEqual(stagger_offsets(1, 8), [0.0])
        self.assertEqual(stagger_offsets(3, 0.9), [0.0, 0.3, 0.6])
        self.assertEqual(stagger_offsets(0, 8), [])

    def test_the_last_room_is_always_earlier_than_the_whole_spread_and_the_first_is_not_late(self) -> None:
        for count in (1, 2, 3, 7, 50, 400):
            offsets = stagger_offsets(count, 8)
            self.assertEqual(len(offsets), count)
            self.assertEqual(offsets[0], 0)
            self.assertLess(offsets[-1], 8)
            self.assertEqual(offsets, sorted(offsets))

    def test_no_spread_means_nobody_waits(self) -> None:
        self.assertEqual(stagger_offsets(5, 0), [0.0] * 5)
        self.assertEqual(stagger_offsets(5, -3), [0.0] * 5)


def failing_probe(room):
    raise RuntimeError("down")


class MonitorJitterTests(unittest.TestCase):
    """The random part of the polling: the waits between looks, and the first looks at the start."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = h.paths(Path(self.tmp.name))
        self.store = RoomStore(Path(self.tmp.name) / "rooms.json")
        self.monitors: list[Monitor] = []
        self.looked: dict[str, float] = {}  # room key -> when the probe first saw it

    def tearDown(self) -> None:
        for monitor in self.monitors:
            h.stop_monitor(monitor)
        self.tmp.cleanup()

    def make(self, probe=None, recorder=NO_RECORDING, rng=None, **timing) -> Monitor:
        monitor = Monitor(
            self.store, self.paths, probe or h.offline_probe(), recorder, Activity(self.paths),
            timing=dataclasses.replace(MonitorTiming(), **timing), rng=rng,
        )
        self.monitors.append(monitor)
        return monitor

    def add_rooms(self, count: int) -> list[Room]:
        rooms = [Room(f"jit{index}", f"Jit {index}") for index in range(count)]
        for room in rooms:
            self.store.add(room)
        return rooms

    def noting_probe(self) -> h.StubProbe:
        def look(room):
            self.looked.setdefault(room.key, time.monotonic())
            return ProbeResult(False, None)

        return h.StubProbe(look)

    def waits_of(self, probe, recorder, count: int = 40, **timing) -> list[float]:
        """Runs one room and returns the lengths of its first `count` waits between looks (the sleeping itself is skipped)."""
        self.add_rooms(1)
        monitor = self.make(probe, recorder, start_spread_seconds=0, **timing)
        waits: list[float] = []
        done = threading.Event()

        def fake_wait(runtime, seconds: float) -> bool:
            waits.append(seconds)
            if len(waits) >= count:
                done.set()
                return True
            return False

        monitor._wait = fake_wait  # type: ignore[method-assign]
        monitor.start()
        self.assertTrue(done.wait(10))
        self.assertEqual(len(waits), count)
        return waits

    def test_a_jittered_wait_stays_within_the_fraction_and_does_vary(self) -> None:
        monitor = self.make()
        samples = [monitor._jittered(30) for _ in range(5000)]
        self.assertGreaterEqual(min(samples), 30 * 0.85)
        self.assertLessEqual(max(samples), 30 * 1.15)
        self.assertGreater(len({round(sample, 6) for sample in samples}), 1000)
        self.assertAlmostEqual(sum(samples) / len(samples), 30, delta=0.5)  # lengthens and shortens alike
        self.assertLess(min(samples), 29)
        self.assertGreater(max(samples), 31)

    def test_the_fraction_is_read_when_the_wait_is_made(self) -> None:
        monitor = self.make()
        monitor.timing = dataclasses.replace(monitor.timing, poll_jitter_fraction=0.5)
        samples = [monitor._jittered(10) for _ in range(3000)]
        self.assertGreaterEqual(min(samples), 5)
        self.assertLessEqual(max(samples), 15)
        self.assertGreater(max(samples), 11.5, "a wider fraction is used at once")

    def test_no_fraction_means_the_wait_is_exact_and_the_random_source_is_not_asked(self) -> None:
        class Refusing:
            def uniform(self, low: float, high: float) -> float:
                raise AssertionError("the random source must not be used")

        monitor = self.make(rng=Refusing(), poll_jitter_fraction=0)  # type: ignore[arg-type]
        self.assertEqual([monitor._jittered(seconds) for seconds in (30, 5, 0.2, 120)], [30, 5, 0.2, 120])

    def test_the_random_source_is_the_one_that_was_given_and_a_wait_never_goes_below_zero(self) -> None:
        asked: list[tuple[float, float]] = []

        class Fixed:
            def uniform(self, low: float, high: float) -> float:
                asked.append((low, high))
                return low

        monitor = self.make(rng=Fixed(), poll_jitter_fraction=0.15)  # type: ignore[arg-type]
        self.assertAlmostEqual(monitor._jittered(30), 25.5)
        self.assertEqual(asked, [(-0.15, 0.15)])
        monitor.timing = dataclasses.replace(monitor.timing, poll_jitter_fraction=3)
        self.assertEqual(monitor._jittered(30), 0.0)

    def assert_around(self, waits: list[float], expected: list[float]) -> None:
        self.assertTrue(all(0.85 * e <= w <= 1.15 * e for e, w in zip(expected, waits)), waits[:6])
        self.assertGreater(len({round(wait, 6) for wait in waits}), 20, "the waits differ from each other")

    def test_the_wait_between_two_looks_at_an_offline_room_is_jittered(self) -> None:
        self.assert_around(self.waits_of(h.offline_probe(), NO_RECORDING), [30] * 40)

    def test_the_wait_after_a_recording_is_jittered(self) -> None:
        recorder = h.StubRecorder(lambda room, stream, stop, room_dir: 1)
        # (a recording that is not «short», so that the wait is the plain one; the short ones have their own tests)
        self.assert_around(self.waits_of(h.StubProbe(ProbeResult(True, object())), recorder, short_recording_seconds=0), [5] * 40)

    def test_the_backoff_after_failures_is_jittered(self) -> None:
        waits = self.waits_of(h.StubProbe(failing_probe), NO_RECORDING)
        self.assert_around(waits, [min(30 * 2**index, 120) for index in range(40)])

    def test_with_no_jitter_the_waits_are_exactly_the_timing(self) -> None:
        self.add_rooms(1)
        monitor = self.make(h.StubProbe(ProbeResult(True, object())), h.StubRecorder(lambda room, stream, stop, room_dir: 1),
                            poll_jitter_fraction=0, start_spread_seconds=0, short_recording_seconds=0)
        waits: list[float] = []
        monitor._wait = lambda runtime, seconds: (waits.append(seconds), len(waits) >= 3)[1]  # type: ignore[method-assign]
        monitor.start()
        self.assertTrue(h.wait_until(lambda: len(waits) >= 3, 5))
        self.assertEqual(waits[:3], [5, 5, 5])

    def test_the_first_looks_are_spread_over_the_start_spread(self) -> None:
        rooms = self.add_rooms(4)
        monitor = self.make(self.noting_probe(), poll_jitter_fraction=0, start_spread_seconds=8)
        delays: dict[str, float] = {}

        def fake_wait(runtime, seconds: float) -> bool:
            key = next(key for key, item in monitor.runtimes.items() if item is runtime)
            if key not in self.looked:  # a wait before the first look is the delay of the start
                delays[key] = seconds
            return True  # the room stops right after its wait

        monitor._wait = fake_wait  # type: ignore[method-assign]
        monitor.start()
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5))
        self.assertEqual([delays.get(room.key, 0.0) for room in rooms], [0.0, 2.0, 4.0, 6.0])

    def test_a_room_switched_off_takes_no_slot_of_the_spread(self) -> None:
        for room in (Room("slot1", "S1"), Room("slot2", "S2", enabled=False), Room("slot3", "S3")):
            self.store.add(room)
        monitor = self.make(self.noting_probe(), poll_jitter_fraction=0, start_spread_seconds=8)
        delays: list[float] = []
        monitor._wait = lambda runtime, seconds: (delays.append(seconds), True)[1]  # type: ignore[method-assign]
        monitor.start()
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5))
        self.assertEqual(sorted(delays), [4.0, 30], "two rooms share the spread: the second waits half of it, not a third; the first only waits for its next poll")

    def test_no_spread_keeps_todays_start_every_room_looks_at_once_and_no_wait_comes_first(self) -> None:
        rooms = self.add_rooms(5)
        monitor = self.make(self.noting_probe(), poll_jitter_fraction=0, start_spread_seconds=0)
        waits: list[float] = []
        monitor._wait = lambda runtime, seconds: (waits.append(seconds), True)[1]  # type: ignore[method-assign]
        started = time.monotonic()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: len(self.looked) == 5, 5), self.looked)
        self.assertLess(max(self.looked.values()) - started, 2.0)
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5))
        self.assertEqual(waits, [30] * len(rooms), "only the wait that follows each look, never one before it")

    def test_the_spread_is_real_time_and_the_looks_come_in_order(self) -> None:
        rooms = self.add_rooms(3)
        monitor = self.make(self.noting_probe(), poll_jitter_fraction=0, start_spread_seconds=1.5)
        started = time.monotonic()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: len(self.looked) == 3, 8), self.looked)
        offsets = [self.looked[room.key] - started for room in rooms]
        for index, offset in enumerate(offsets):
            self.assertGreaterEqual(offset, index * 0.5 - 0.02, offsets)
            self.assertLess(offset, index * 0.5 + 0.6, offsets)

    def test_stopping_during_the_spread_is_prompt_and_the_waiting_rooms_never_look(self) -> None:
        self.add_rooms(3)
        monitor = self.make(self.noting_probe(), poll_jitter_fraction=0, start_spread_seconds=300)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: len(self.looked) == 1, 5))
        self.assertEqual(len(monitor.active()), 3, "two rooms are still waiting for their first look")
        started = time.monotonic()
        self.assertTrue(monitor.stop(10))
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(len(self.looked), 1)
        self.assertEqual(monitor.active(), [])

    def test_check_now_ends_the_wait_for_the_first_look(self) -> None:
        rooms = self.add_rooms(2)
        monitor = self.make(self.noting_probe(), poll_jitter_fraction=0, start_spread_seconds=300)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: len(self.looked) == 1, 5))
        monitor.check_now(rooms[1])
        self.assertTrue(h.wait_until(lambda: len(self.looked) == 2, 3), self.looked)

    def test_a_recording_that_is_running_is_never_waited_on(self) -> None:
        rooms = self.add_rooms(1)
        release = threading.Event()
        monitor = self.make(h.StubProbe(ProbeResult(True, object())), h.StubRecorder(lambda room, stream, stop, room_dir: (release.wait(15), 1)[1]))
        waits: list[float] = []
        monitor._wait = lambda runtime, seconds: (waits.append(seconds), True)[1]  # type: ignore[method-assign]
        monitor.start()
        try:
            self.assertTrue(h.wait_until(lambda: monitor.stream_for(rooms[0]) is not None, 5), "the first room starts with no delay")
            time.sleep(0.3)
            self.assertEqual(waits, [], "nothing between the look and the end of the recording is a polling wait")
        finally:
            release.set()


class FakeResponse:
    def __init__(self, text: str = "", body: dict | None = None) -> None:
        self.text, self._body = text, body or {}
        self.content = text.encode()
        self.status_code = 200

    def json(self) -> dict:
        return self._body


class FakeHttp:
    def __init__(self, page: str, api: dict) -> None:
        self.page, self.api = page, api
        self.timeouts: list[float] = []
        self.posted: list[dict] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def valid_request_args(self, **kwargs) -> dict:  # what HLSStream asks of the session when it is built
        return kwargs

    def get(self, url: str, timeout: float = 0):
        self.timeouts.append(timeout)
        return FakeResponse(self.page)

    def post(self, url: str, data: dict, headers: dict, timeout: float = 0):
        self.timeouts.append(timeout)
        self.posted.append(data)
        return FakeResponse(body=self.api)


class FakePlugin:
    _URL_API = "https://api.invalid/room"

    def __init__(self, session, url) -> None:
        pass


class FakeSession:
    def __init__(self, page: str, api: dict) -> None:
        self.http = FakeHttp(page, api)

    def resolve_url(self, url: str):
        return "bigo", FakePlugin, url


class SpyTokens:
    def __init__(self) -> None:
        self.asked = 0
        self.rejected: list[str] = []

    def get(self, plugin) -> str:
        self.asked += 1
        return "token-1"

    def invalidate(self, token: str) -> None:
        self.rejected.append(token)


class SpyCookies:
    enabled = True

    def __init__(self, cookies: list[dict]) -> None:
        self.cookies, self.asked = cookies, 0

    def get(self) -> list[dict]:
        self.asked += 1
        return self.cookies


class BigoProbeTests(unittest.TestCase):
    ROOM = Room("probe1", "Probe")
    LIVE_PAGE = '<script>x.aliOSUrl="https://h/live?roomid=123"</script>'

    def probe_with(self, session: FakeSession, timeout: float = 7, tokens: SpyTokens | None = None) -> tuple[BigoProbe, SpyTokens]:
        tokens = tokens or SpyTokens()
        probe = BigoProbe(SpyCookies([]), tokens, http_timeout=timeout)  # type: ignore[arg-type]
        probe.new_streamlink_session = lambda: session  # type: ignore[method-assign,assignment]
        return probe, tokens

    def test_the_default_timeout(self) -> None:
        self.assertEqual(BigoProbe(SpyCookies([]), SpyTokens()).http_timeout, 20)  # type: ignore[arg-type]

    def test_a_token_failure_is_not_reported_as_a_missing_public_stream(self) -> None:
        from live_recorder.streaming.auth import TokenUnavailable

        session = FakeSession(self.LIVE_PAGE, {})
        probe, tokens = self.probe_with(session)
        with mock.patch.object(tokens, "get", side_effect=TokenUnavailable("playback authorization failed")):
            with self.assertRaises(TokenUnavailable):
                probe.probe(self.ROOM)
        self.assertTrue(session.http.closed)
        self.assertEqual(session.http.posted, [], "the API has not supplied any stream verdict")

    def test_token_retries_and_cooldown_preserve_a_safe_failure(self) -> None:
        from live_recorder.streaming.auth import TokenCache, TokenUnavailable

        cache = TokenCache()
        plugin = mock.Mock()
        plugin._get_token.side_effect = PluginError("upstream response details")
        with mock.patch("live_recorder.streaming.auth.time.sleep"), self.assertLogs("live_recorder", level="WARNING"):
            with self.assertRaises(TokenUnavailable) as failed:
                cache.get(plugin)
        self.assertNotIn("upstream response details", str(failed.exception))
        self.assertEqual(plugin._get_token.call_count, len(cache.RETRY_DELAYS))
        with self.assertRaises(TokenUnavailable):
            cache.get(plugin)
        self.assertEqual(plugin._get_token.call_count, len(cache.RETRY_DELAYS))

    def test_an_offline_page_is_read_with_the_given_timeout(self) -> None:
        session = FakeSession('<meta property="og:image" content="https://img/c.jpg">', {})
        probe, tokens = self.probe_with(session)
        result = probe.probe(self.ROOM)
        self.assertEqual(result, ProbeResult(False, None, cover="https://img/c.jpg"))
        self.assertEqual(session.http.timeouts, [7])
        self.assertEqual(tokens.asked, 0, "an offline room costs no token")

    def test_a_live_room_asks_the_api_with_the_given_timeout_and_token_cache(self) -> None:
        api = {"code": 0, "data": {"hls_src": "https://h/x.m3u8", "roomTopic": "  A  topic ", "nick_name": "Nick", "snapshot": "https://img/s.jpg"}}
        session = FakeSession(self.LIVE_PAGE, api)
        probe, tokens = self.probe_with(session, timeout=9)
        result = probe.probe(self.ROOM)
        self.assertTrue(result.is_live)
        self.assertIsNotNone(result.stream)
        self.assertEqual((result.cover, result.topic, result.nick), ("https://img/s.jpg", "A topic", "Nick"))
        self.assertEqual(session.http.timeouts, [9, 9], "the page and the API")
        self.assertEqual(session.http.posted[0]["token"], "token-1")
        self.assertEqual(tokens.asked, 1)

    def test_a_rejected_token_is_given_back_to_the_cache_and_the_failure_is_a_live_room_without_a_stream(self) -> None:
        session = FakeSession(self.LIVE_PAGE, {"code": 7, "msg": "bad token"})
        probe, tokens = self.probe_with(session)
        log = logging.getLogger("live_recorder")
        level = log.level
        log.setLevel(logging.CRITICAL + 10)  # the traceback of the expected failure is not for the console
        try:
            result = probe.probe(self.ROOM)
        finally:
            log.setLevel(level)
        self.assertEqual(result, ProbeResult(True, None, cover=""))
        self.assertEqual(tokens.rejected, ["token-1"] * 3, "every attempt gives its token back")

    def test_the_cookies_of_the_profile_go_into_the_session(self) -> None:
        cookie = {"domain": ".bigo.tv", "path": "/", "secure": True, "expires": None, "name": "uid", "value": "42", "http_only": False, "same_site": 0}
        cookies = SpyCookies([cookie])
        probe = BigoProbe(cookies, SpyTokens())  # type: ignore[arg-type]
        session = probe.new_streamlink_session()
        self.assertEqual(cookies.asked, 1)
        self.assertIn(("uid", "42"), [(item.name, item.value) for item in session.http.cookies])
        empty = BigoProbe(SpyCookies([]), SpyTokens()).new_streamlink_session()  # type: ignore[arg-type]
        self.assertEqual(len(list(empty.http.cookies)), 0)


class ProbeSessionTests(unittest.TestCase):
    """A session that nothing is recorded from is closed (its connections would pile up with every poll)."""

    ROOM = Room("probe2", "Probe")
    LIVE_PAGE = BigoProbeTests.LIVE_PAGE

    def run_probe(self, page: str, api: dict) -> tuple[ProbeResult, FakeSession]:
        session = FakeSession(page, api)
        probe = BigoProbe(SpyCookies([]), SpyTokens())  # type: ignore[arg-type]
        probe.new_streamlink_session = lambda: session  # type: ignore[method-assign,assignment]
        log = logging.getLogger("live_recorder")
        level = log.level
        log.setLevel(logging.CRITICAL + 10)
        try:
            return probe.probe(self.ROOM), session
        finally:
            log.setLevel(level)

    def test_an_offline_room_closes_its_session(self) -> None:
        result, session = self.run_probe("<html></html>", {})
        self.assertFalse(result.is_live)
        self.assertTrue(session.http.closed)

    def test_a_live_room_without_a_public_stream_closes_its_session(self) -> None:
        result, session = self.run_probe(self.LIVE_PAGE, {"code": 0, "data": {"hls_src": ""}})
        self.assertEqual((result.is_live, result.stream), (True, None))
        self.assertTrue(session.http.closed)

    def test_a_failed_api_closes_its_session(self) -> None:
        result, session = self.run_probe(self.LIVE_PAGE, {"code": 7, "msg": "bad token"})
        self.assertEqual((result.is_live, result.stream), (True, None))
        self.assertTrue(session.http.closed)

    def test_the_session_of_a_stream_stays_open_because_the_recording_reads_it(self) -> None:
        result, session = self.run_probe(self.LIVE_PAGE, {"code": 0, "data": {"hls_src": "https://h/x.m3u8"}})
        self.assertIsNotNone(result.stream)
        self.assertFalse(session.http.closed)


class ChromeCookiesTests(unittest.TestCase):
    def setUp(self) -> None:
        from live_recorder.streaming import auth

        self.auth = auth
        self.entered, self.release = threading.Event(), threading.Event()
        self.calls = 0
        self.fails = False

        def chrome(domains):
            self.calls += 1
            self.entered.set()
            self.release.wait(15)
            if self.fails:
                raise RuntimeError("share-locked")
            return [{"name": "uid", "value": "secret-value-42"}]

        patcher = mock.patch.object(auth, "rookie_cookies", types.SimpleNamespace(chrome=chrome))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.release.set)

    def test_the_status_and_the_other_probes_do_not_wait_for_a_load(self) -> None:
        cookies = self.auth.ChromeCookies()
        loader = threading.Thread(target=cookies.get, daemon=True)
        loader.start()
        self.assertTrue(self.entered.wait(5), "the load began")
        seen: list = []

        def others() -> None:
            seen.append(cookies.status())
            seen.append(cookies.get())

        other = threading.Thread(target=others, daemon=True)
        other.start()
        other.join(3)
        self.assertFalse(other.is_alive(), "status() and get() waited for the slow load")
        self.assertEqual(seen, ["… Проверяю cookies Bigo в Chrome…", []], "the others get what there was")
        self.release.set()
        loader.join(5)
        self.assertEqual(self.calls, 1, "one thread loads")
        self.assertEqual(len(cookies.get()), 1)
        self.assertEqual(self.calls, 1, "the TTL holds")
        self.assertIn("cookies Bigo: 1", cookies.status())

    def test_a_failed_load_keeps_the_previous_cookies_and_waits_before_the_next_try(self) -> None:
        self.release.set()
        cookies = self.auth.ChromeCookies()
        self.assertEqual(len(cookies.get()), 1)
        cookies._expires_at = 0.0  # the TTL is over
        self.fails = True
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.assertEqual(len(cookies.get()), 1, "what we had is better than nothing")
        self.assertNotIn("secret-value-42", "\n".join(logged.output), "values are never logged")
        self.assertEqual(self.calls, 2)
        self.assertEqual(len(cookies.get()), 1)
        self.assertEqual(self.calls, 2, "no new try before the pause is over")
        self.assertIn("файл Cookies занят Chrome", cookies.status())
        self.assertFalse(cookies._loading)


class StallingFfmpeg:
    """A fake ffmpeg whose stdin takes data until `jam` is set, and then blocks until the process is killed."""

    def __init__(self, jam: threading.Event | None = None) -> None:
        self.jam = jam
        self.entered_jam = threading.Event()
        self.killed = threading.Event()
        self.kills = 0
        self.returncode: int | None = None
        self.pid = 4242
        outer = self

        class Stdin:
            def write(self, chunk: bytes) -> int:
                if outer.jam is not None and outer.jam.is_set():
                    outer.entered_jam.set()
                    outer.killed.wait(20)  # a stalled ffmpeg: the write returns when the process is gone
                    raise BrokenPipeError("the pipe is broken")
                return len(chunk)

            def close(self) -> None:
                if outer.returncode is None and not (outer.jam is not None and outer.jam.is_set()):
                    outer.returncode = 0  # a healthy ffmpeg finishes the MP4 when its input ends

        class Stderr:
            def read1(self, size: int) -> bytes:
                return b""

            def close(self) -> None:
                pass

        self.stdin = Stdin()
        self.stderr = Stderr()

    def kill(self) -> None:
        self.kills += 1
        self.returncode = -9
        self.killed.set()

    def terminate(self) -> None:
        self.returncode = -15

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            if self.jam is not None and self.jam.is_set():
                self.killed.wait(timeout)
            if self.returncode is None:
                raise subprocess.TimeoutExpired("ffmpeg", timeout or 0)
        return self.returncode


class StallingStream:
    class Source:
        def read(self, size: int) -> bytes:
            time.sleep(0.01)
            return b"x" * 100

        def close(self) -> None:
            pass

    def open(self) -> "StallingStream.Source":
        return self.Source()


class SharedProcessHelperTests(unittest.TestCase):
    def test_the_times_of_a_process_are_read_in_one_place_for_the_pid_file_and_the_meter(self) -> None:
        from live_recorder import usage
        from live_recorder.control.instance import _kernel32, creation_time
        from live_recorder.core.process import PROCESS_QUERY_LIMITED_INFORMATION, process_times

        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, os.getpid())
        try:
            times = process_times(kernel32, handle)
        finally:
            kernel32.CloseHandle(handle)
        assert times is not None
        created, kernel, user = times
        self.assertEqual(created, creation_time(os.getpid()))
        started, cpu = usage._times(os.getpid())  # type: ignore[misc]
        self.assertAlmostEqual(started, (created - usage._FILETIME_UNIX_OFFSET) / 1e7, places=3)
        self.assertGreater(cpu, 0)
        self.assertIsNone(usage._times(0xFFFFFF0), "no such process")
        self.assertIsNone(creation_time(0xFFFFFF0))

    def test_one_helper_finds_ffmpeg_and_the_two_commands_say_what_they_do(self) -> None:
        from live_recorder import live_view
        from live_recorder.core.process import ffmpeg_exe
        from live_recorder.streaming import recorder as recorder_module

        exe = ffmpeg_exe()
        self.assertTrue(os.path.isfile(exe), exe)
        recording = recorder_module.recording_command(Path("room-%03d.mp4"), 60)
        preview = live_view.preview_command("copy")
        self.assertEqual((recording[0], preview[0]), (exe, exe))
        self.assertIn("segment", recording)
        self.assertIn("pipe:1", preview)
        self.assertIs(live_view.CHUNK_SIZE, recorder_module.CHUNK_SIZE, "one chunk size for the streams")


class RecorderStallTests(unittest.TestCase):
    def setUp(self) -> None:
        from live_recorder.streaming import recorder as recorder_module

        self.module = recorder_module
        recorder_module.recording_command(Path("x"), 1)  # finds ffmpeg now: the fake Popen below must not see that
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.room = Room("stall1", "Stall")

    def record_in_thread(self, recorder: StreamRecorder, stop: threading.Event, results: list) -> threading.Thread:
        def run() -> None:
            try:
                results.append(recorder.record(self.room, StallingStream(), stop, Path(self.tmp.name)))
            except BaseException as exc:  # reported by the test
                results.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def test_an_ffmpeg_that_stops_taking_data_after_a_stop_is_killed(self) -> None:
        jam, stop, results = threading.Event(), threading.Event(), []
        process = StallingFfmpeg(jam)
        recorder = StreamRecorder(RecordingRegistry(), StreamTails(), stall_kill_seconds=0.5)
        with mock.patch.object(self.module.subprocess, "Popen", lambda *args, **kwargs: process):
            thread = self.record_in_thread(recorder, stop, results)
            try:
                time.sleep(0.3)  # it records for a moment
                jam.set()  # ffmpeg stalls: the next write blocks
                self.assertTrue(process.entered_jam.wait(5))
                stop.set()
                thread.join(8)
                self.assertFalse(thread.is_alive(), "the pump is stuck in a write to a stalled ffmpeg")
            finally:
                process.killed.set()
                thread.join(5)
        self.assertEqual(results, [0])
        self.assertEqual(process.kills, 1)

    def test_the_time_is_read_when_it_is_needed(self) -> None:
        jam, stop, results = threading.Event(), threading.Event(), []
        process = StallingFfmpeg(jam)
        recorder = StreamRecorder(RecordingRegistry(), StreamTails())
        self.assertEqual(recorder.stall_kill_seconds, 10.0)
        with mock.patch.object(self.module.subprocess, "Popen", lambda *args, **kwargs: process):
            thread = self.record_in_thread(recorder, stop, results)
            try:
                jam.set()
                self.assertTrue(process.entered_jam.wait(5))
                recorder.stall_kill_seconds = 0.3  # swapped after the recording began
                stop.set()
                thread.join(8)
                self.assertFalse(thread.is_alive())
            finally:
                process.killed.set()
                thread.join(5)
        self.assertEqual(process.kills, 1)

    def test_a_healthy_ffmpeg_is_never_killed(self) -> None:
        stop, results = threading.Event(), []
        process = StallingFfmpeg()
        recorder = StreamRecorder(RecordingRegistry(), StreamTails(), stall_kill_seconds=0.2)
        with mock.patch.object(self.module.subprocess, "Popen", lambda *args, **kwargs: process):
            thread = self.record_in_thread(recorder, stop, results)
            time.sleep(0.5)
            stop.set()
            thread.join(8)
        self.assertFalse(thread.is_alive())
        self.assertEqual((results, process.kills), ([0], 0))


class MonitorRemovedRoomTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = h.paths(Path(self.tmp.name))
        self.store = RoomStore(Path(self.tmp.name) / "rooms.json")
        self.room = Room("gone1", "Gone")
        self.store.add(self.room)
        self.recorder = h.StubRecorder(lambda room, stream, stop, room_dir: (stop.wait(15), 1)[1])
        self.monitor = Monitor(self.store, self.paths, h.StubProbe(ProbeResult(True, object())), self.recorder, Activity(self.paths), timing=h.quiet_monitor_timing())
        self.addCleanup(self.monitor.stop, 10)

    def test_a_removed_room_does_not_stay_in_the_runtimes(self) -> None:
        self.monitor.start()
        self.assertTrue(h.wait_until(lambda: self.monitor.stream_for(self.room) is not None, 5))
        self.store.remove(self.room)
        self.monitor.stop_room(self.room)
        self.assertTrue(h.wait_until(lambda: self.room.key not in self.monitor.runtimes, 5), "the runtime of a removed room is dropped")
        self.assertEqual(self.monitor.active(), [])

    def test_a_room_that_is_only_stopped_keeps_its_runtime_and_its_status(self) -> None:
        self.monitor.start()
        self.assertTrue(h.wait_until(lambda: self.monitor.stream_for(self.room) is not None, 5))
        self.monitor.stop_room(self.room)
        self.assertTrue(h.wait_until(lambda: self.monitor.status_for(self.room) == "остановлена", 5))
        self.assertTrue(h.wait_until(lambda: self.monitor.active() == [], 5))
        self.assertIn(self.room.key, self.monitor.runtimes)

    def test_a_runtime_that_was_replaced_is_not_dropped_by_the_old_thread(self) -> None:
        owner = RoomRuntime()
        self.monitor.runtimes[self.room.key] = owner  # a newer runtime owns the key
        self.store.remove(self.room)
        self.monitor._leave(self.room, RoomRuntime())
        self.assertIs(self.monitor.runtimes[self.room.key], owner)


class MonitorHoldTests(unittest.TestCase):
    """Holds: reasons not to record (the disk is low, the user paused). A hold closes the recordings that run through the stop
    path and keeps the threads polling; the last reason going away wakes the held rooms one by one."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = h.paths(Path(self.tmp.name))
        self.store = RoomStore(Path(self.tmp.name) / "rooms.json")
        self.starts: list[tuple[str, float]] = []  # (room key, when) of every recording that began
        self.probed: list[str] = []
        self.closing_delay = 0.0  # how long a recording takes to close after its stop (a user's stop is not instant either)
        self.ends_by_itself = threading.Event()  # a recording that ends without a stop (the broadcast is over)
        self.monitors: list[Monitor] = []

    def tearDown(self) -> None:
        self.ends_by_itself.set()
        for monitor in self.monitors:
            h.stop_monitor(monitor)

    def record(self, room, stream, stop, room_dir) -> int:
        self.starts.append((room.key, time.monotonic()))
        while not (stop.is_set() or self.ends_by_itself.is_set()):
            time.sleep(0.01)
        if stop.is_set():
            time.sleep(self.closing_delay)
        return 1

    def make(self, rooms: int = 1, favorites: tuple[int, ...] = (), **timing) -> tuple[Monitor, list[Room]]:
        made = [Room(f"hold{index}", f"Hold {index}", favorite=index in favorites) for index in range(rooms)]
        for room in made:
            self.store.add(room)

        def look(room):
            self.probed.append(room.key)
            return ProbeResult(True, object())

        changes = {"poll_seconds": 0.2, "recheck_after_recording_seconds": 0.2, "release_stagger_seconds": 0.05, **timing}
        monitor = Monitor(self.store, self.paths, h.StubProbe(look), h.StubRecorder(self.record), Activity(self.paths), timing=h.quiet_monitor_timing(**changes))
        self.monitors.append(monitor)
        return monitor, made

    def recording(self, monitor: Monitor, room: Room) -> bool:
        return monitor.stream_for(room) is not None

    def held(self, monitor: Monitor, room: Room, text: str) -> bool:
        return monitor.status_for(room) == text and not self.recording(monitor, room)

    def texts(self, monitor: Monitor) -> list[str]:
        return [text for _stamp, _room, text in monitor.recent_events(100)]

    def test_a_hold_closes_the_recording_and_the_thread_goes_on_polling(self) -> None:
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        began = time.monotonic()
        self.assertEqual(monitor.set_hold("disk", "мало места"), 1, "one recording was closed")
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: мало места"), 3), monitor.status_for(room))
        self.assertLess(time.monotonic() - began, 1.5, "closed the way a user's stop closes a recording: at once")
        seen = len(self.probed)
        self.assertTrue(h.wait_until(lambda: len(self.probed) >= seen + 2, 3), "the room keeps being looked at")
        self.assertEqual(len(self.starts), 1, "and is not recorded")
        self.assertEqual(len(monitor.active()), 1, "the thread is alive")
        self.assertFalse(monitor.runtimes[room.key].stop.is_set(), "the stop was taken back")

    def test_the_end_of_the_last_hold_resumes_the_recording(self) -> None:
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.set_hold("disk", "мало места")
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: мало места"), 3))
        monitor.clear_hold("disk")
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2 and self.recording(monitor, room), 3), self.starts)
        self.assertEqual(monitor.status_for(room), "ЗАПИСЬ")

    def test_a_room_stays_held_while_any_reason_is_on(self) -> None:
        monitor, (room,) = self.make(poll_seconds=30)  # (only a wake or a hold changes anything here)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.set_hold("disk", "мало места")
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: мало места"), 3), monitor.status_for(room))
        self.assertEqual(monitor.set_hold("pause", "вручную"), 0, "nothing is being recorded: a room that is only held is not stopped")
        monitor.check_now(room)
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: мало места, вручную"), 3), monitor.status_for(room))
        self.assertEqual(len(monitor.active()), 1, "the thread of a held room goes on")
        self.assertEqual(monitor.hold_snapshot(), {"disk": "мало места", "pause": "вручную"})
        monitor.clear_hold("disk")
        monitor.check_now(room)
        self.assertTrue(h.wait_until(lambda: monitor.status_for(room) == "пауза: вручную", 3), monitor.status_for(room))
        time.sleep(0.5)
        self.assertEqual(len(self.starts), 1, "one reason is gone, the other still holds")
        monitor.clear_hold("pause")
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2, 3), "the last one is gone")
        self.assertEqual(monitor.hold_snapshot(), {})

    def test_the_reasons_are_named_in_a_fixed_order_whichever_came_first(self) -> None:
        monitor, (room,) = self.make(poll_seconds=30)
        monitor.set_hold("pause", "вручную")
        monitor.set_hold("disk", "мало места")
        monitor.start()
        self.assertTrue(h.wait_until(lambda: monitor.status_for(room).startswith("пауза"), 3))
        self.assertEqual(monitor.status_for(room), "пауза: мало места, вручную")
        self.assertLessEqual(len(monitor.status_for(room)), 26, "fits the status column")

    def test_a_room_that_goes_live_during_a_hold_is_not_recorded_until_it_ends(self) -> None:
        monitor, (room,) = self.make()
        monitor.set_hold("pause", "вручную")
        monitor.start()
        self.assertTrue(h.wait_until(lambda: monitor.status_for(room) == "пауза: вручную", 3), monitor.status_for(room))
        time.sleep(0.5)
        self.assertEqual(self.starts, [])
        monitor.clear_hold("pause")
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 1, 3))

    def test_the_feed_has_no_line_per_room_for_a_hold(self) -> None:
        self.closing_delay = 0.6  # long enough for the status «закрываю запись…» to be set (it is, for a user's stop)
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.set_hold("disk", "мало места")
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: мало места"), 3))
        monitor.clear_hold("disk")
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2, 3))
        texts = self.texts(monitor)
        # (Changed on purpose with the fix of the silent resumption: the hold itself has no line per room, but the recording
        # that comes back is announced ONCE, so that the owner learns which rooms are recorded again.)
        self.assertEqual(texts, ["ЗАПИСЬ", "ЗАПИСЬ"], "neither «закрываю запись…», nor «пауза…», nor «эфир завершён»; the resumption once")

    def test_a_recording_that_resumes_after_a_hold_reaches_the_bot_as_one_started_line(self) -> None:
        from live_recorder.bot.notifications import NotificationFeed
        from live_recorder.bot.timing import BotTiming

        self.closing_delay = 0.6
        monitor, (room,) = self.make()
        feed = NotificationFeed(monitor)
        time.sleep(0.05)  # (the feed tells the events that are NEWER than its creation; the clock of Python 3.12 on Windows ticks every 15.6 ms)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        first = feed.next_message(True, BotTiming())
        self.assertEqual(first, f"🔴 <b>{room.folder_name}</b>: запись началась", "the first recording is told as always")
        monitor.set_hold("disk", "мало места")
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: мало места"), 3))
        self.assertIsNone(feed.next_message(True, BotTiming()), "the hold itself tells nothing per room")
        monitor.clear_hold("disk")
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2 and self.recording(monitor, room), 3), self.starts)
        self.assertEqual(feed.next_message(True, BotTiming()), f"🔴 <b>{room.folder_name}</b>: запись началась")
        time.sleep(0.5)  # (the room goes on being recorded: nothing more to tell)
        self.assertIsNone(feed.next_message(True, BotTiming()))

    def test_a_recording_that_ends_by_itself_while_a_hold_closes_it_is_not_announced_as_finished(self) -> None:
        # The accepted trade-off: the hold wins, the room shows the hold (the broadcast may well go on) and is looked at later.
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.set_hold("pause", "вручную")
        self.ends_by_itself.set()
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: вручную"), 3), monitor.status_for(room))
        self.assertNotIn("эфир завершён", self.texts(monitor))

    def test_without_a_hold_a_finished_recording_is_announced_as_before(self) -> None:
        monitor, (room,) = self.make()
        self.ends_by_itself.set()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: "эфир завершён" in self.texts(monitor), 3), self.texts(monitor))

    def test_start_room_while_a_hold_closes_the_recording_changes_nothing(self) -> None:
        self.closing_delay = 0.8
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.set_hold("disk", "мало места")
        self.assertEqual(monitor.start_room(room), "running", "not «closing»: nothing is restarted, the thread goes on by itself")
        self.assertNotIn(room.key, monitor._restart_wanted)
        self.assertTrue(h.wait_until(lambda: self.held(monitor, room, "пауза: мало места"), 5))
        self.assertEqual(len(monitor.active()), 1)

    def test_a_users_stop_during_the_closing_of_a_hold_ends_the_thread(self) -> None:
        self.closing_delay = 0.8
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.set_hold("disk", "мало места")
        monitor.stop_room(room)  # the room is switched off while its recording is closing for the hold
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5), monitor.status_for(room))
        self.assertEqual(monitor.status_for(room), "остановлена")

    def test_a_hold_that_arrives_while_a_users_stop_closes_the_recording_does_not_take_the_stop_over(self) -> None:
        self.closing_delay = 0.8
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.stop_room(room)
        self.assertEqual(monitor.set_hold("pause", "вручную"), 0, "that recording is already being stopped, for a stronger reason")
        self.assertFalse(monitor.runtimes[room.key].hold_stop)
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5), "the thread ends: the room is switched off")
        self.assertEqual(monitor.status_for(room), "остановлена")

    def test_a_hold_during_the_removal_of_a_room_does_not_keep_its_thread(self) -> None:
        self.closing_delay = 0.8
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        self.store.remove(room)  # what Backend.remove_room does: out of the list first, then the stop
        monitor.stop_room(room)
        monitor.set_hold("disk", "мало места")
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5))
        self.assertTrue(h.wait_until(lambda: room.key not in monitor.runtimes, 3), "a removed room leaves nothing behind")

    def test_the_exit_during_the_closing_of_a_hold_ends_the_thread(self) -> None:
        self.closing_delay = 0.8
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.set_hold("disk", "мало места")
        self.assertTrue(monitor.stop(5))
        self.assertEqual(monitor.active(), [])

    def test_a_hold_during_the_exit_closes_nothing(self) -> None:
        monitor, (room,) = self.make()
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, room), 5))
        monitor.global_stop.set()
        self.assertEqual(monitor.set_hold("disk", "мало места"), 0)

    def test_the_held_rooms_wake_one_after_the_other(self) -> None:
        # (A sleeping room notices a wake at its next half-second tick, so the check is coarse: the last of three, woken
        # two staggers after the first, cannot begin less than two staggers minus one tick after it.)
        monitor, rooms = self.make(3, poll_seconds=30, release_stagger_seconds=1.0)
        monitor.set_hold("disk", "мало места")
        monitor.start()
        self.assertTrue(h.wait_until(lambda: all(monitor.status_for(room) == "пауза: мало места" for room in rooms), 3))
        monitor.clear_hold("disk")
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 3, 8), self.starts)
        stamps = sorted(when for _key, when in self.starts)
        self.assertGreaterEqual(stamps[2] - stamps[0], 1.2, stamps)

    def test_a_hold_that_comes_back_stops_the_waking(self) -> None:
        def releasing() -> bool:
            return any(thread.name == "release-holds" and thread.is_alive() for thread in threading.enumerate())

        monitor, rooms = self.make(3, poll_seconds=30, release_stagger_seconds=2.0)
        monitor.set_hold("disk", "мало места")
        monitor.start()
        self.assertTrue(h.wait_until(lambda: all(monitor.status_for(room) == "пауза: мало места" for room in rooms), 3))
        looks = len(self.probed)
        monitor.clear_hold("disk")
        self.assertTrue(h.wait_until(lambda: len(self.probed) == looks + 1, 3), "the first room is woken at once")
        monitor.set_hold("disk", "мало места")
        # The observable end of the waking: the thread that wakes the rooms has returned (it asks again before each one, after its
        # stagger). Only then are the numbers exact, whatever the load: nothing is left that could wake another room.
        self.assertTrue(h.wait_until(lambda: not releasing(), 10), "the waking ends when the reason is back")
        self.assertEqual(len(self.probed), looks + 1, "the others stay asleep: the reason is back")
        self.assertLessEqual(len(self.starts), 1, "(the first room may have begun before the reason came back)")


    # --- a hold that spares the favorite rooms (the early stage of the disk guard): it holds only the rooms without a star,
    # and the star is read from the room list at each decision ---
    FAV = "disk_favorites"

    def start_three(self, **timing) -> tuple[Monitor, Room, Room, Room]:
        """hold0 is a favorite, hold1 and hold2 are not; all three are on air and recorded."""
        monitor, rooms = self.make(3, favorites=(0,), **timing)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: all(self.recording(monitor, room) for room in rooms), 5))
        return monitor, rooms[0], rooms[1], rooms[2]

    def set_early(self, monitor: Monitor) -> int:
        return monitor.set_hold(self.FAV, "только избранные", spare_favorites=True)

    def test_a_hold_that_spares_favorites_closes_only_the_other_recordings(self) -> None:
        monitor, star, plain1, plain2 = self.start_three()
        self.assertEqual(self.set_early(monitor), 2, "two recordings were closed, the favorite's was not")
        self.assertTrue(h.wait_until(lambda: self.held(monitor, plain1, "пауза: только избранные") and self.held(monitor, plain2, "пауза: только избранные"), 3))
        self.assertTrue(self.recording(monitor, star))
        self.assertEqual(monitor.status_for(star), "ЗАПИСЬ")
        self.assertEqual(len(self.starts), 3, "nobody restarted")
        self.assertEqual(monitor.hold_snapshot(), {self.FAV: "только избранные"})

    def test_a_room_that_goes_live_under_the_early_stage_is_recorded_only_with_a_star(self) -> None:
        monitor, rooms = self.make(2, favorites=(1,), poll_seconds=30)
        self.set_early(monitor)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, rooms[1]), 5))
        self.assertTrue(h.wait_until(lambda: monitor.status_for(rooms[0]) == "пауза: только избранные", 3), monitor.status_for(rooms[0]))
        self.assertEqual([key for key, _when in self.starts], [rooms[1].key])

    def test_the_reserve_holds_the_favorites_too_and_names_itself_once(self) -> None:
        monitor, star, plain1, plain2 = self.start_three(poll_seconds=0.2)
        self.set_early(monitor)
        self.assertTrue(h.wait_until(lambda: self.held(monitor, plain1, "пауза: только избранные"), 3))
        self.assertEqual(monitor.set_hold("disk", "мало места"), 1, "now the favorite's recording is closed as well")
        self.assertTrue(h.wait_until(lambda: self.held(monitor, star, "пауза: мало места"), 3), monitor.status_for(star))
        self.assertTrue(h.wait_until(lambda: monitor.status_for(plain1) == "пауза: мало места", 3), "the reserve says it all: no «только избранные» beside it")
        self.assertEqual(monitor.hold_snapshot(), {"disk": "мало места", self.FAV: "только избранные"})

    def test_when_the_reserve_ends_the_favorites_go_on_and_the_others_wait_for_the_early_stage(self) -> None:
        monitor, star, plain1, plain2 = self.start_three()
        self.set_early(monitor)
        monitor.set_hold("disk", "мало места")
        self.assertTrue(h.wait_until(lambda: all(self.held(monitor, room, "пауза: мало места") for room in (star, plain1, plain2)), 3))
        before = {room.key: sum(key == room.key for key, _when in self.starts) for room in (star, plain1, plain2)}
        monitor.clear_hold("disk")
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, star), 3), "the favorite is recorded again")
        time.sleep(0.6)
        self.assertEqual(sum(key == plain1.key for key, _when in self.starts), before[plain1.key], "the others are still held by the early stage")
        self.assertEqual(sum(key == plain2.key for key, _when in self.starts), before[plain2.key])
        self.assertTrue(h.wait_until(lambda: monitor.status_for(plain1) == "пауза: только избранные", 3), monitor.status_for(plain1))

    def test_the_end_of_the_early_stage_wakes_the_others_one_after_the_other(self) -> None:
        monitor, star, plain1, plain2 = self.start_three(poll_seconds=30, release_stagger_seconds=1.0)
        self.set_early(monitor)
        self.assertTrue(h.wait_until(lambda: self.held(monitor, plain1, "пауза: только избранные") and self.held(monitor, plain2, "пауза: только избранные"), 3))
        monitor.clear_hold(self.FAV)
        self.assertTrue(h.wait_until(lambda: sum(key != star.key for key, _when in self.starts) == 4, 8), self.starts)
        woken = sorted(when for key, when in self.starts[3:] if key != star.key)
        self.assertGreaterEqual(woken[1] - woken[0], 0.4, "a stagger apart, not together")
        self.assertEqual(sum(key == star.key for key, _when in self.starts), 1, "the favorite was never closed")

    def test_taking_a_star_off_during_the_stage_closes_the_recording(self) -> None:
        monitor, star, plain1, plain2 = self.start_three()
        self.set_early(monitor)
        self.assertTrue(h.wait_until(lambda: self.held(monitor, plain1, "пауза: только избранные"), 3))
        self.store.set_favorite([star], False)
        monitor.refresh_holds()
        self.assertTrue(h.wait_until(lambda: self.held(monitor, star, "пауза: только избранные"), 3), monitor.status_for(star))
        self.assertEqual(len(monitor.active()), 3, "the thread goes on polling")
        self.assertFalse(monitor.runtimes[star.key].hold_stop)

    def test_giving_a_star_during_the_stage_wakes_the_held_room_whose_thread_is_older_than_the_star(self) -> None:
        monitor, star, plain1, plain2 = self.start_three(poll_seconds=30)
        self.set_early(monitor)
        self.assertTrue(h.wait_until(lambda: self.held(monitor, plain1, "пауза: только избранные"), 3))
        self.store.set_favorite([plain1], True)  # (the room object in plain1's thread still says «no star»)
        self.assertFalse(plain1.favorite)
        monitor.refresh_holds()
        self.assertTrue(h.wait_until(lambda: self.recording(monitor, plain1), 3), monitor.status_for(plain1))
        time.sleep(0.4)
        self.assertFalse(self.recording(monitor, plain2), "the other one is still held")
        self.assertEqual(monitor.status_for(plain2), "пауза: только избранные")

    def test_a_changed_star_changes_nothing_when_nothing_is_on_or_the_hold_spares_nobody(self) -> None:
        monitor, star, plain1, plain2 = self.start_three(poll_seconds=30)
        self.store.set_favorite([star], False)
        monitor.refresh_holds()
        time.sleep(0.4)
        self.assertEqual(sum(self.recording(monitor, room) for room in (star, plain1, plain2)), 3, "no hold: nobody is touched")
        monitor.set_hold("pause", "вручную")  # a hold that spares nobody
        self.assertTrue(h.wait_until(lambda: all(self.held(monitor, room, "пауза: вручную") for room in (star, plain1, plain2)), 3))
        self.store.set_favorite([plain1], True)
        monitor.refresh_holds()
        time.sleep(0.4)
        self.assertEqual(len(self.starts), 3, "the star does not help against the pause")

    def test_a_room_stopped_by_the_user_is_not_closed_again_and_does_not_come_back(self) -> None:
        self.closing_delay = 0.8
        monitor, star, plain1, plain2 = self.start_three(poll_seconds=0.2)
        monitor.stop_room(plain1)  # the user switches the room off: its recording is closing
        self.assertEqual(self.set_early(monitor), 1, "only plain2: plain1 is being stopped for a stronger reason")
        self.assertFalse(monitor.runtimes[plain1.key].hold_stop)
        self.store.set_favorite([star], False)
        self.store.set_favorite([plain1], False)
        monitor.refresh_holds()
        self.assertFalse(monitor.runtimes[plain1.key].hold_stop, "refresh does not take over a stop either")
        self.assertTrue(h.wait_until(lambda: not any(name == plain1.folder_name for name, _status in monitor.active()), 5), "its thread ends")
        monitor.clear_hold(self.FAV)
        time.sleep(0.8)
        self.assertEqual(sum(key == plain1.key for key, _when in self.starts), 1, "the end of the stage does not bring it back")
        self.assertEqual(monitor.status_for(plain1), "остановлена")

    def test_the_exit_and_a_stop_during_the_waking_are_not_held_up(self) -> None:
        monitor, star, plain1, plain2 = self.start_three(poll_seconds=30, release_stagger_seconds=5.0)
        self.set_early(monitor)
        self.assertTrue(h.wait_until(lambda: self.held(monitor, plain1, "пауза: только избранные") and self.held(monitor, plain2, "пауза: только избранные"), 3))

        def releasing() -> bool:
            return any(thread.name == "release-holds" and thread.is_alive() for thread in threading.enumerate())

        monitor.clear_hold(self.FAV)
        self.assertTrue(h.wait_until(releasing, 3))
        began = time.monotonic()
        monitor.stop_room(plain2)  # (the second room is switched off while it waits for its turn)
        self.assertLess(time.monotonic() - began, 0.2, "a stop does not wait for the stagger")
        monitor.request_stop()
        self.assertTrue(h.wait_until(lambda: not releasing(), 2), "the exit ends the waking at once, not after the stagger of 5 s")
        self.assertLess(time.monotonic() - began, 2.5)
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5))


class FakeClock:
    """A clock for the monitor's `clock`: it only moves when a test (or a stub recorder) moves it."""

    def __init__(self) -> None:
        self.now = 5000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class MonitorLoopCase(unittest.TestCase):
    """One room whose looks are scripted; the waits are recorded and skipped, the clock is a fake one."""

    ROOM = Room("loop1", "Loop")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = h.paths(Path(self.tmp.name))
        self.store = RoomStore(Path(self.tmp.name) / "rooms.json")
        self.store.add(self.ROOM)
        self.clock = FakeClock()
        self.monitors: list[Monitor] = []

    def tearDown(self) -> None:
        for monitor in self.monitors:
            h.stop_monitor(monitor)
        self.tmp.cleanup()

    def make(self, probe, recorder=NO_RECORDING, **timing) -> Monitor:
        monitor = Monitor(
            self.store, self.paths, probe, recorder, Activity(self.paths),
            timing=h.quiet_monitor_timing(**timing), clock=self.clock.monotonic,
        )
        self.monitors.append(monitor)
        return monitor

    def run_waits(self, monitor: Monitor, looks: int, between=None) -> list[float]:
        """Starts the room and returns the lengths of its first `looks` waits. `between(n)` runs inside the n-th wait."""
        waits: list[float] = []
        done = threading.Event()

        def fake_wait(runtime, seconds: float) -> bool:
            waits.append(seconds)
            if between is not None:
                between(len(waits))
            if len(waits) >= looks:
                done.set()
                return True
            return False

        monitor._wait = fake_wait  # type: ignore[method-assign]
        monitor.start()
        self.assertTrue(done.wait(10), waits)
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5))
        return waits


class MonitorShortRecordingTests(MonitorLoopCase):
    """Recordings that end within a minute, again and again: the wait before the next look grows."""

    def waits_for(self, script: list, **timing) -> list[float]:
        """`script` has one item per look: a number (the room is live and the recording lasts that many seconds) or None (offline)."""
        steps = iter(script)
        current: list = [None]

        def probe(room):
            current[0] = next(steps)
            return ProbeResult(False, None) if current[0] is None else ProbeResult(True, object())

        def record(room, stream, stop, room_dir) -> int:
            self.clock.advance(current[0])
            return 1  # a file was written

        return self.run_waits(self.make(h.StubProbe(probe), h.StubRecorder(record), **timing), len(script))

    def test_the_first_short_recording_is_rechecked_at_once_as_before_and_each_next_waits_longer(self) -> None:
        self.assertEqual(self.waits_for([10]), [5])
        self.assertEqual(self.waits_for([10, 10]), [5, 30])
        self.assertEqual(self.waits_for([10] * 7), [5, 30, 60, 90, 120, 150, 180])

    def test_the_wait_stops_growing_at_five_minutes(self) -> None:
        waits = self.waits_for([10] * 14)
        self.assertEqual(waits[:2], [5, 30])
        self.assertEqual(waits[10:], [300, 300, 300, 300], "30 * 10 is 300: the limit")
        self.assertEqual(max(waits), 300)

    def test_a_recording_that_lasted_a_minute_starts_the_count_afresh(self) -> None:
        self.assertEqual(self.waits_for([10, 10, 60, 10, 10]), [5, 30, 5, 5, 30], "60 s is not short; the next short one is the first again")
        self.assertEqual(self.waits_for([10, 10, 59.9, 10]), [5, 30, 60, 90], "59.9 s still is")

    def test_the_room_going_offline_starts_the_count_afresh(self) -> None:
        self.assertEqual(self.waits_for([10, 10, None, 10, 10], poll_seconds=7), [5, 30, 7, 5, 30])

    def test_a_recording_that_a_hold_closed_does_not_count_and_starts_the_count_afresh(self) -> None:
        monitor_box: list[Monitor] = []
        steps = iter(["short", "hold", "short", "short"])
        current: list = [None]

        def probe(room):
            current[0] = next(steps)
            return ProbeResult(True, object())

        def record(room, stream, stop, room_dir) -> int:
            self.clock.advance(10)
            if current[0] == "hold":
                monitor_box[0].set_hold("pause", "вручную")  # closes this recording, as the pause button does
                self.assertTrue(stop.is_set())
            return 1

        monitor = self.make(h.StubProbe(probe), h.StubRecorder(record), poll_seconds=7)
        monitor_box.append(monitor)
        waits = self.run_waits(monitor, 4, between=lambda n: monitor.clear_hold("pause") if n == 2 else None)
        self.assertEqual(waits, [5, 7, 5, 30], "short, hold (a normal pause), short (the first again), short")

    def test_the_wait_is_read_from_the_timing_when_it_is_needed(self) -> None:
        waits = self.waits_for([10, 10, 10], short_recording_step_seconds=11, short_recording_max_seconds=15)
        self.assertEqual(waits, [5, 11, 15])
        self.assertEqual(self.waits_for([10, 10], short_recording_seconds=5), [5, 5], "10 s is not short when short means 5")

    def test_a_dropped_reader_of_a_live_broadcast_is_still_looked_at_again_after_five_seconds(self) -> None:
        # the scenario the first wait is for: the recording ends because the reader timed out, the broadcast goes on
        self.assertEqual(self.waits_for([21]), [5])

    def test_the_default_limits(self) -> None:
        timing = MonitorTiming()
        self.assertEqual((timing.short_recording_seconds, timing.short_recording_step_seconds, timing.short_recording_max_seconds), (60, 30, 300))
        self.assertEqual(
            (timing.throttle_pause_max_seconds, timing.throttle_window_seconds, timing.throttle_log_seconds), (600, 3600, 600)
        )


def throttled(status: int = 429, retry_after: float | None = None, site: str = "bigo") -> SiteThrottled:
    return SiteThrottled(site, status, retry_after)


class MonitorThrottleTests(MonitorLoopCase):
    """A site that pushes back: the room rests at least as long as asked, says why, and the refusals are counted."""

    def waits_for(self, answers: list, **timing) -> tuple[list[float], Monitor]:
        steps = iter(answers)

        def probe(room):
            answer = next(steps)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monitor = self.make(h.StubProbe(probe), **timing)
        return self.run_waits(monitor, len(answers)), monitor

    def test_the_wait_is_the_larger_of_the_backoff_and_retry_after_but_never_over_ten_minutes(self) -> None:
        waits, _ = self.waits_for([throttled(retry_after=100), throttled(retry_after=100), throttled(retry_after=5000), throttled()])
        self.assertEqual(waits, [100, 100, 600, 120], "backoff 30, 60, 120, 120; retry-after 100, 100, 5000 (cut to 600), none")

    def test_without_retry_after_the_usual_backoff_applies(self) -> None:
        waits, _ = self.waits_for([throttled(403), throttled(403), throttled(403)])
        self.assertEqual(waits, [30, 60, 120])

    def test_a_success_ends_the_series_and_the_backoff_starts_over(self) -> None:
        waits, _ = self.waits_for([throttled(retry_after=10), throttled(retry_after=10), ProbeResult(False, None), throttled(retry_after=10)])
        self.assertEqual(waits, [30, 60, 30, 30])

    def test_the_status_of_the_room_is_an_error_with_the_text_of_the_refusal(self) -> None:
        from live_recorder.state import classify

        monitor = self.make(h.StubProbe(lambda room: (_ for _ in ()).throw(throttled(429, retry_after=5))))
        seen: list[str] = []
        self.run_waits(monitor, 1, between=lambda n: seen.append(monitor.status_for(self.ROOM)))  # (the status during the rest)
        status = seen[0]
        self.assertEqual(status, "ошибка: сайт ограничил запросы (HTTP 429)")
        self.assertEqual(classify(self.ROOM, status), "error")

    def test_the_refusals_are_counted_per_site_over_the_last_hour(self) -> None:
        waits, monitor = self.waits_for([throttled(), throttled(), throttled(site="other")])
        self.assertEqual(monitor.throttled_last_hour(), {"bigo": 2, "other": 1})
        self.clock.advance(1800)
        monitor._note_throttled(self.ROOM, throttled())
        self.assertEqual(monitor.throttled_last_hour(), {"bigo": 3, "other": 1})
        self.clock.advance(1801)  # the first three are older than an hour now
        self.assertEqual(monitor.throttled_last_hour(), {"bigo": 1})
        self.clock.advance(3601)
        self.assertEqual(monitor.throttled_last_hour(), {}, "nothing is reported for a site that has been quiet")

    def test_the_log_tells_the_first_refusal_and_then_once_per_ten_minutes_for_the_site(self) -> None:
        room = self.ROOM
        monitor = self.make(h.offline_probe())
        with self.assertLogs("live_recorder", "DEBUG") as logged:
            monitor._note_throttled(room, throttled(429, retry_after=60))
            for _ in range(5):
                self.clock.advance(100)
                monitor._note_throttled(room, throttled())
            monitor._note_throttled(room, throttled(site="other"))  # another site has its own line
            self.clock.advance(101)  # 601 s after the first line
            monitor._note_throttled(room, throttled(403))
        told = [record for record in logged.records if record.levelno == logging.WARNING]
        self.assertEqual(len(told), 3, [record.getMessage() for record in logged.records])
        self.assertIn("HTTP 429", told[0].getMessage())
        self.assertIn("Retry-After: 60", told[0].getMessage())
        self.assertIn("refusals in the last hour: 1", told[0].getMessage())
        self.assertIn("other", told[1].getMessage())
        self.assertIn("HTTP 403", told[2].getMessage())
        self.assertIn("refusals in the last hour: 7", told[2].getMessage())
        self.assertFalse([record for record in logged.records if record.levelno >= logging.ERROR])

    def test_a_refusal_in_the_loop_is_one_line_without_a_traceback(self) -> None:
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.waits_for([throttled(), throttled(), throttled()])
        self.assertEqual([record.levelno for record in logged.records], [logging.WARNING], "three refusals, one line, no exception record")
        self.assertIsNone(logged.records[0].exc_info)

    def test_stopping_a_room_that_rests_after_a_refusal_is_as_prompt_as_ever(self) -> None:
        monitor = Monitor(
            self.store, self.paths, h.StubProbe(lambda room: (_ for _ in ()).throw(throttled(429, retry_after=600))), NO_RECORDING,
            Activity(self.paths), timing=h.quiet_monitor_timing(),
        )
        self.monitors.append(monitor)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: monitor.status_for(self.ROOM).startswith("ошибка"), 5))
        time.sleep(0.2)  # it is in its ten-minute wait now
        started = time.monotonic()
        monitor.stop_room(self.ROOM)
        self.assertTrue(h.wait_until(lambda: monitor.active() == [], 5))
        self.assertLess(time.monotonic() - started, 1.5, "the usual half a second, not the ten minutes")
        self.assertEqual(monitor.status_for(self.ROOM), "остановлена")

    def test_the_exit_is_as_prompt_too(self) -> None:
        monitor = Monitor(
            self.store, self.paths, h.StubProbe(lambda room: (_ for _ in ()).throw(throttled(429, retry_after=600))), NO_RECORDING,
            Activity(self.paths), timing=h.quiet_monitor_timing(),
        )
        monitor.start()
        self.assertTrue(h.wait_until(lambda: monitor.status_for(self.ROOM).startswith("ошибка"), 5))
        started = time.monotonic()
        self.assertTrue(monitor.stop(5))
        self.assertLess(time.monotonic() - started, 1.5)

    def test_check_now_still_ends_the_rest(self) -> None:
        looks: list[float] = []

        def probe(room):
            looks.append(time.monotonic())
            raise throttled(429, retry_after=600)

        monitor = Monitor(self.store, self.paths, h.StubProbe(probe), NO_RECORDING, Activity(self.paths), timing=h.quiet_monitor_timing())
        self.monitors.append(monitor)
        monitor.start()
        self.assertTrue(h.wait_until(lambda: len(looks) == 1, 5))
        time.sleep(0.2)
        monitor.check_now(self.ROOM)
        self.assertTrue(h.wait_until(lambda: len(looks) == 2, 3), "the user's «check now» is not a request to the site that is refused")


class StreamlinkErrors:
    """What streamlink's `HTTPSession` raises for an error status: a `PluginError` whose `.err` is the `requests` error."""

    @staticmethod
    def response(status: int, **headers: str) -> requests.Response:
        answer = requests.Response()
        answer.status_code = status
        answer.headers.update(headers)
        return answer

    @classmethod
    def error(cls, status: int, **headers: str) -> PluginError:
        response = cls.response(status, **headers)
        inner = requests.HTTPError(f"{status} Client Error: x for url: https://www.bigo.tv/x", response=response)
        outer = PluginError(f"Unable to open URL: https://www.bigo.tv/x ({inner})")
        outer.err = inner  # type: ignore[attr-defined]
        return outer


class BigoThrottleTests(unittest.TestCase):
    ROOM = Room("probe3", "Probe")
    LIVE_PAGE = BigoProbeTests.LIVE_PAGE

    def run_probe(self, session: FakeSession) -> ProbeResult:
        probe = BigoProbe(SpyCookies([]), SpyTokens())  # type: ignore[arg-type]
        probe.new_streamlink_session = lambda: session  # type: ignore[method-assign,assignment]
        log = logging.getLogger("live_recorder")
        level = log.level
        log.setLevel(logging.CRITICAL + 10)
        try:
            return probe.probe(self.ROOM)
        finally:
            log.setLevel(level)

    def failing_page(self, error: BaseException) -> FakeSession:
        session = FakeSession("", {})
        session.http.get = lambda url, timeout=0: (_ for _ in ()).throw(error)  # type: ignore[method-assign]
        return session

    def failing_api(self, error: BaseException) -> FakeSession:
        session = FakeSession(self.LIVE_PAGE, {})
        session.http.post = lambda url, data, headers, timeout=0: (_ for _ in ()).throw(error)  # type: ignore[method-assign]
        return session

    def test_429_with_retry_after_on_the_page_is_a_throttle_with_the_time_asked(self) -> None:
        session = self.failing_page(StreamlinkErrors.error(429, **{"Retry-After": "120"}))
        with self.assertRaises(SiteThrottled) as caught:
            self.run_probe(session)
        self.assertEqual((caught.exception.site, caught.exception.status, caught.exception.retry_after), ("bigo", 429, 120.0))
        self.assertEqual(str(caught.exception), "сайт ограничил запросы (HTTP 429)")
        self.assertTrue(session.http.closed, "its connections are let go")

    def test_403_is_a_block_at_bigo(self) -> None:
        with self.assertRaises(SiteThrottled) as caught:
            self.run_probe(self.failing_page(StreamlinkErrors.error(403)))
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (403, None))

    def test_a_challenge_is_known_by_the_header_alone_whatever_the_status(self) -> None:
        for status in (403, 503, 200):
            with self.subTest(status):
                error = StreamlinkErrors.error(status, **{"cf-mitigated": "challenge"})
                with self.assertRaises(SiteThrottled) as caught:
                    self.run_probe(self.failing_page(error))
                self.assertEqual(caught.exception.status, status)

    def test_a_challenge_in_an_answer_that_came_back_is_a_throttle_too(self) -> None:
        session = FakeSession(self.LIVE_PAGE, {})
        challenge = StreamlinkErrors.response(200, **{"CF-Mitigated": "challenge"})
        session.http.get = lambda url, timeout=0: challenge  # type: ignore[method-assign]
        with self.assertRaises(SiteThrottled):
            self.run_probe(session)

    def test_other_errors_and_odd_headers_are_not_throttles(self) -> None:
        for status, headers in ((404, {}), (500, {}), (502, {"cf-mitigated": "something-else"}), (404, {"Retry-After": "30"})):
            with self.subTest(status=status, headers=headers):
                error = StreamlinkErrors.error(status, **headers)
                with self.assertRaises(PluginError) as caught:
                    self.run_probe(self.failing_page(error))
                self.assertIs(caught.exception, error, "the old behaviour: the error goes on as it was")
        with self.assertRaises(OSError):
            self.run_probe(self.failing_page(OSError("network down")))

    def test_a_refusal_of_the_api_is_not_taken_for_a_live_room_without_a_stream(self) -> None:
        for status in (429, 403):
            with self.subTest(status):
                session = self.failing_api(StreamlinkErrors.error(status, **{"Retry-After": "45"} if status == 429 else {}))
                with self.assertRaises(SiteThrottled) as caught:
                    self.run_probe(session)
                self.assertEqual(caught.exception.status, status)
                self.assertTrue(session.http.closed)

    def test_another_failure_of_the_api_is_what_it_was(self) -> None:
        session = self.failing_api(StreamlinkErrors.error(500))
        result = self.run_probe(session)
        self.assertEqual((result.is_live, result.stream), (True, None))
        self.assertTrue(session.http.closed)

    def test_retry_after_is_seconds_or_a_date_and_anything_else_is_nothing(self) -> None:
        from datetime import datetime, timezone

        from live_recorder.streaming.probe import retry_after_seconds

        self.assertEqual(retry_after_seconds("120"), 120.0)
        self.assertEqual(retry_after_seconds(" 7.5 "), 7.5)
        now = datetime(2026, 10, 30, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("Fri, 30 Oct 2026 12:05:00 GMT", now), 300.0)
        for nothing in (None, "", "soon", "0", "-5", "nan", "inf", "Fri, 30 Oct 2026 11:00:00 GMT"):
            with self.subTest(nothing):
                self.assertIsNone(retry_after_seconds(nothing, now))

    def test_a_probe_through_the_site_probe_passes_the_refusal_on(self) -> None:
        from live_recorder.streaming.probe import SiteProbe

        probe = BigoProbe(SpyCookies([]), SpyTokens())  # type: ignore[arg-type]
        probe.new_streamlink_session = lambda: self.failing_page(StreamlinkErrors.error(429))  # type: ignore[method-assign,assignment]
        with self.assertRaises(SiteThrottled):
            SiteProbe({"bigo": probe}).probe(self.ROOM)


class MonitorThreadNameTests(MonitorLoopCase):
    def test_the_thread_of_a_room_is_named_after_its_key(self) -> None:
        names: list[str] = []
        monitor = self.make(h.StubProbe(lambda room: (names.append(threading.current_thread().name), ProbeResult(False, None))[1]))
        monitor.start()
        self.assertTrue(h.wait_until(lambda: names, 5))
        self.assertEqual(names[0], "room-loop1")
        self.assertEqual(monitor.runtimes["loop1"].thread.name, "room-loop1")


class RoomIdTests(unittest.TestCase):
    def test_an_id_needs_a_letter_or_a_digit(self) -> None:
        from live_recorder.rooms import room_id_from

        for bad in ("...", "---", "___", ".-_", "...."):
            with self.subTest(bad), self.assertRaises(ValueError) as caught:
                room_id_from(bad)
            self.assertIn("Некорректный BIGO ID", str(caught.exception))
        for good in ("demo03", "demo02", "a.b", "_a_", "com10", "console", "nulla", "lpt0", "a-1", "https://www.bigo.tv/demo03/"):
            self.assertTrue(room_id_from(good), good)

    def test_a_device_name_of_windows_is_a_good_id_and_its_folder_is_a_real_folder(self) -> None:
        # The file of a live installation may hold such an id: it must load and save, and the folder must not be the device.
        from live_recorder.rooms import room_id_from

        for device in ("nul", "NUL", "con", "aux", "prn", "com1", "COM9", "lpt1", "Lpt9", "nul.txt", "https://www.bigo.tv/nul"):
            with self.subTest(device):
                self.assertTrue(room_id_from(device))
        with tempfile.TemporaryDirectory() as tmp:
            recordings = Path(tmp) / "rec"
            paths = h.paths(Path(tmp), recordings)
            rooms = [Room(room_id, name) for room_id in ("nul", "con", "com1", "aux") for name in ("", "Ana")]
            path = Path(tmp) / "rooms.json"
            path.write_text(json.dumps([room.to_dict() for room in rooms]), encoding="utf-8")
            store = RoomStore(path)  # loads: it is not refused
            self.assertEqual(store.snapshot(), rooms)
            store.save()
            self.assertEqual(RoomStore(path).snapshot(), rooms)
            for room in rooms:
                folder = paths.room_dir(room)
                self.assertEqual(folder.parent, recordings)
                self.assertNotIn(folder.name.split(".")[0].lower(), {"nul", "con", "com1", "aux"}, folder)
                self.assertNotIn(folder.name, ("", ".", ".."))
                folder.mkdir(parents=True)  # a real directory, which a device name would not allow
                self.assertTrue(folder.is_dir())
            self.assertEqual(paths.room_dir(Room("nul", "")).name, "_nul")
            self.assertEqual(paths.room_dir(Room("nul", "Ana")).name, "Ana nul")
            self.assertEqual(paths.room_dir(Room("com1", "")).name, "_com1")
            self.assertEqual(paths.room_dir(Room("nul", "nul")).name, "_nul")  # a name that is a device name too

    def test_a_rooms_file_with_an_id_that_is_not_text_is_the_intended_error(self) -> None:
        for content in ('[{"id": 5}]', '[{"id": null}]', '[{"id": ["a"]}]', '[{"id": {"a": 1}}]', '[{"id": "..."}]', '["demo03"]'):
            with self.subTest(content), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "rooms.json"
                path.write_text(content, encoding="utf-8")
                with self.assertRaises(RuntimeError) as caught:
                    RoomStore(path)
                self.assertIn("rooms.json", str(caught.exception))


class AuthNoteTests(unittest.TestCase):
    def test_a_switch_that_is_not_a_boolean_is_reported_when_the_program_is_built(self) -> None:
        from live_recorder.app import Application

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text('{"auth": {"chrome_cookies": "false"}}', encoding="utf-8")
            settings = AppSettings.load(config)
            self.assertFalse(settings.auth.chrome_cookies)
            with self.assertLogs("live_recorder", "WARNING") as logged:
                app = Application(h.paths(Path(tmp)), settings, RoomStore(Path(tmp) / "rooms.json"))
            self.assertFalse(app.cookies.enabled)
            self.assertTrue(any("auth.chrome_cookies" in line for line in logged.output), logged.output)


class RegistryTests(unittest.TestCase):
    def test_two_registries_do_not_know_each_other(self) -> None:
        first, second = RecordingRegistry(), RecordingRegistry()
        first.add(Path("a"))
        self.assertEqual(first.snapshot(), {Path("a")})
        self.assertEqual(second.snapshot(), set())

    def test_two_tail_registries_do_not_know_each_other(self) -> None:
        first, second = StreamTails(), StreamTails()
        first.begin("room")
        self.assertEqual((first.keys(), second.keys()), (["room"], []))


class FakeFfmpeg:
    """A stand-in for the ffmpeg process: it takes data, can take its time over a write, writes parts into the session folder
    when it is started and ends with `exit_code` once its input is closed."""

    def __init__(self, exit_code: int = 0, stderr: bytes = b"", parts: int = 0, write_seconds: float = 0.0) -> None:
        self.exit_code, self.stderr_bytes, self.parts, self.write_seconds = exit_code, stderr, parts, write_seconds
        self.returncode: int | None = None
        self.pid = 4343
        self.kills = 0
        self.input_closed = False
        self.writes = 0
        outer = self

        class Stdin:
            def write(self, chunk: bytes) -> int:
                outer.writes += 1
                if outer.write_seconds:
                    time.sleep(outer.write_seconds)
                return len(chunk)

            def close(self) -> None:
                outer.input_closed = True
                if outer.returncode is None:
                    outer.returncode = outer.exit_code

        class Stderr:
            def __init__(self) -> None:
                self.data = outer.stderr_bytes

            def read1(self, size: int) -> bytes:
                data, self.data = self.data, b""
                return data

            def close(self) -> None:
                pass

        self.stdin = Stdin()
        self.stderr = Stderr()

    def started(self, command: list) -> "FakeFfmpeg":
        pattern = Path(command[-1])
        for number in range(1, self.parts + 1):
            (pattern.parent / pattern.name.replace("%03d", f"{number:03d}")).write_bytes(b"mp4" * 100)
        return self

    def kill(self) -> None:
        self.kills += 1
        self.returncode = -9

    def terminate(self) -> None:
        self.returncode = -15

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout or 0)
        return self.returncode


class ChunkStream:
    """A stream of `count` chunks; `read_pause` is the time a read takes (the stream has nothing to give for a while)."""

    def __init__(self, count: int = 3, read_pause: float = 0.0) -> None:
        self.count, self.read_pause = count, read_pause

    def open(self):
        outer = self
        left = [self.count]

        class Source:
            def read(self, size: int) -> bytes:
                if outer.read_pause:
                    time.sleep(outer.read_pause)
                if left[0] <= 0:
                    return b""
                left[0] -= 1
                return b"x" * 100

            def close(self) -> None:
                pass

        return Source()


class RecorderEndTests(unittest.TestCase):
    """How a recording ends: the error of ffmpeg is told, whatever fails on the way leaves nothing registered and no ffmpeg behind."""

    def setUp(self) -> None:
        from live_recorder.streaming import recorder as recorder_module

        self.module = recorder_module
        recorder_module.recording_command(Path("x"), 1)  # finds ffmpeg now: the fake Popen below must not see that
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.room = Room("end1", "End")
        self.registry, self.tails = RecordingRegistry(), StreamTails()
        self.recorder = StreamRecorder(self.registry, self.tails)

    def record(self, process: FakeFfmpeg | None, stream=None, stop: threading.Event | None = None, popen=None) -> int:
        def start(command, *args, **kwargs):
            return process.started(command)

        with mock.patch.object(self.module.subprocess, "Popen", popen or start):
            return self.recorder.record(self.room, stream or ChunkStream(), stop or threading.Event(), Path(self.tmp.name))

    def test_an_ffmpeg_that_fails_after_some_parts_were_written_is_not_reported_as_a_normal_end(self) -> None:
        process = FakeFfmpeg(exit_code=1, stderr=b"[mp4 @ 0] Error writing trailer: No space left on device\n", parts=1)
        with self.assertLogs("live_recorder", "WARNING") as logged:
            produced = self.record(process)
        self.assertEqual(produced, 1, "the part that was written is kept and counted")
        self.assertTrue(any("No space left on device" in line and "End" in line for line in logged.output), logged.output)

    def test_a_clean_end_logs_no_warning(self) -> None:
        process = FakeFfmpeg(parts=1)
        with self.assertNoLogs("live_recorder", "WARNING"):
            self.assertEqual(self.record(process), 1)

    def test_a_stop_is_not_an_error_even_when_ffmpeg_was_cut_short(self) -> None:
        stop = threading.Event()
        stop.set()
        process = FakeFfmpeg(exit_code=1, stderr=b"Exiting normally, received signal 2.\n", parts=1)
        with self.assertNoLogs("live_recorder", "WARNING"):
            self.assertEqual(self.record(process, stop=stop), 1)

    def test_when_ffmpeg_cannot_be_started_nothing_is_left_registered(self) -> None:
        def broken(*args, **kwargs):
            raise FileNotFoundError("ffmpeg.exe")

        with self.assertRaises(FileNotFoundError):
            self.record(None, popen=broken)
        self.assertEqual((self.registry.snapshot(), self.tails.keys()), (set(), []))
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [], "no empty session folder either")

    def test_an_ffmpeg_that_was_started_is_finished_when_the_stderr_reader_cannot_be_started(self) -> None:
        process = FakeFfmpeg()

        def no_thread(stream):
            raise RuntimeError("can't start new thread")

        with mock.patch.object(self.module, "_StderrTail", no_thread), self.assertRaises(RuntimeError):
            self.record(process)
        self.assertTrue(process.input_closed, "ffmpeg is told that its input is over, it does not wait for ever")
        self.assertEqual((self.registry.snapshot(), self.tails.keys()), (set(), []))

    def test_an_ffmpeg_that_was_started_is_finished_when_the_stream_cannot_be_opened(self) -> None:
        process = FakeFfmpeg()

        class Unopenable:
            def open(self):
                raise ValueError("no stream")

        with self.assertRaises(RuntimeError):
            self.record(process, stream=Unopenable())
        self.assertTrue(process.input_closed)
        self.assertEqual((self.registry.snapshot(), self.tails.keys()), (set(), []))


class RecorderWriteWatchdogTests(unittest.TestCase):
    """ffmpeg that takes no data while nobody asked for a stop: one blocked write is measured, a pause of the stream is not."""

    def setUp(self) -> None:
        from live_recorder.streaming import recorder as recorder_module

        self.module = recorder_module
        recorder_module.recording_command(Path("x"), 1)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.room = Room("dog1", "Dog")

    def record(self, process, stream, **recorder_options) -> tuple[StreamRecorder, list]:
        recorder = StreamRecorder(RecordingRegistry(), StreamTails(), **recorder_options)
        results: list = []

        def run() -> None:
            try:
                results.append(recorder.record(self.room, stream, threading.Event(), Path(self.tmp.name)))
            except BaseException as exc:
                results.append(exc)

        with mock.patch.object(self.module.subprocess, "Popen", lambda command, *args, **kwargs: process):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            thread.join(15)
            if thread.is_alive():
                getattr(process, "killed", threading.Event()).set()
                thread.join(5)
        return recorder, results

    def test_the_default_is_three_minutes_for_one_write(self) -> None:
        recorder = StreamRecorder(RecordingRegistry(), StreamTails())
        self.assertEqual((recorder.write_stall_seconds, recorder.stall_kill_seconds), (180.0, 10.0))

    def test_a_write_that_takes_two_seconds_is_not_a_stall(self) -> None:
        process = FakeFfmpeg(write_seconds=2.0)
        recorder, results = self.record(process, ChunkStream(count=1), write_stall_seconds=3.0)
        self.assertEqual((results, process.kills), ([0], 0))

    def test_many_slow_writes_are_not_a_stall_because_each_one_is_measured_alone(self) -> None:
        process = FakeFfmpeg(write_seconds=0.4)
        recorder, results = self.record(process, ChunkStream(count=8), write_stall_seconds=1.0)  # 3.2 s of writing in all
        self.assertEqual((results, process.kills, process.writes), ([0], 0, 8))

    def test_a_stream_that_pauses_is_not_a_stall(self) -> None:
        process = FakeFfmpeg()
        recorder, results = self.record(process, ChunkStream(count=2, read_pause=1.5), write_stall_seconds=0.5)
        self.assertEqual((results, process.kills), ([0], 0), "the pump waits in a read, not in a write")

    def test_a_write_that_never_returns_gets_ffmpeg_killed_and_the_monitor_hears_of_it(self) -> None:
        jam = threading.Event()
        jam.set()
        process = StallingFfmpeg(jam)
        told: list = []
        recorder = StreamRecorder(RecordingRegistry(), StreamTails(), write_stall_seconds=0.6)
        recorder.on_stall = told.append
        results: list = []

        def run() -> None:
            try:
                results.append(recorder.record(self.room, StallingStream(), threading.Event(), Path(self.tmp.name)))
            except BaseException as exc:
                results.append(exc)

        with mock.patch.object(self.module.subprocess, "Popen", lambda command, *args, **kwargs: process):
            thread = threading.Thread(target=run, daemon=True)
            started = time.monotonic()
            thread.start()
            try:
                thread.join(10)
                self.assertFalse(thread.is_alive(), "the pump is stuck in a write to a stalled ffmpeg")
            finally:
                process.killed.set()
                thread.join(5)
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(process.kills, 1)
        self.assertEqual(told, [self.room])
        self.assertIsInstance(results[0], RuntimeError)
        self.assertIn("перестал принимать данные", str(results[0]))

    def test_the_monitor_puts_a_line_in_the_feed_and_looks_at_the_room_again(self) -> None:
        from live_recorder.i18n import localize

        tmp = Path(self.tmp.name)
        store = RoomStore(tmp / "rooms.json")
        store.add(self.room)
        jam = threading.Event()
        jam.set()
        processes: list[StallingFfmpeg] = []
        looks: list[int] = []

        def make_process(command, *args, **kwargs):
            processes.append(StallingFfmpeg(jam))
            return processes[-1]

        def probe(room):
            looks.append(1)
            return ProbeResult(True, StallingStream())

        recorder = StreamRecorder(RecordingRegistry(), StreamTails(), write_stall_seconds=0.5)
        monitor = Monitor(
            store, h.paths(tmp), h.StubProbe(probe), recorder, Activity(h.paths(tmp)),
            timing=h.quiet_monitor_timing(poll_seconds=0.2, error_backoff_max_seconds=0.4),
        )
        with mock.patch.object(self.module.subprocess, "Popen", make_process):
            monitor.start()
            try:
                self.assertTrue(h.wait_until(lambda: len(looks) >= 2, 20), "the room is looked at again after the recording was ended")
                self.assertTrue(
                    any("ffmpeg stopped taking data" in localize(text, "en") for _when, _room, text in monitor.events_since(None)),
                    [localize(text, "en") for _when, _room, text in monitor.events_since(None)],
                )
            finally:
                for process in processes:
                    process.killed.set()
                h.stop_monitor(monitor)


class MonitorFailureLogTests(MonitorLoopCase):
    """The traceback of a failure is in the log when it begins and again when its kind changes, not at every repeat."""

    def logged_failures(self, failures: list) -> list[tuple[bool, str]]:
        steps = iter(failures)

        def probe(room):
            raise next(steps)

        monitor = self.make(h.StubProbe(probe))
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.run_waits(monitor, len(failures))
        return [(record.exc_info is not None, record.getMessage()) for record in logged.records if "Monitoring error" in record.getMessage()]

    def test_a_new_kind_of_failure_gets_its_traceback(self) -> None:
        records = self.logged_failures([ValueError("a"), ValueError("a"), KeyError("b"), KeyError("b"), ValueError("c")])
        self.assertEqual([with_traceback for with_traceback, _text in records], [True, False, True, False, True])

    def test_a_long_run_of_one_failure_has_one_traceback(self) -> None:
        records = self.logged_failures([RuntimeError("down")] * 6)
        self.assertEqual([with_traceback for with_traceback, _text in records], [True] + [False] * 5)
        self.assertIn("in a row: 6", records[-1][1])

    def test_a_success_between_failures_begins_the_count_afresh(self) -> None:
        steps = iter([RuntimeError("x"), None, RuntimeError("x")])

        def probe(room):
            step = next(steps)
            if step is not None:
                raise step
            return ProbeResult(False, None)

        monitor = self.make(h.StubProbe(probe))
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.run_waits(monitor, 3)
        tracebacks = [record for record in logged.records if "Monitoring error" in record.getMessage() and record.exc_info]
        self.assertEqual(len(tracebacks), 2)


class SnapshotClockTests(unittest.TestCase):
    """The pause after a failed job is measured on the monotonic clock: a change of the wall clock neither shortens nor lengthens it."""

    def make(self, rooms: list[str]):
        from live_recorder.snapshots import SnapshotService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.known_calls = 0

        def known() -> list[str]:
            self.known_calls += 1
            return list(rooms)

        tails = StreamTails()
        return SnapshotService(Path(self.tmp.name), tails, known, clip_seconds=0, refresh_seconds=30), tails

    def test_a_jump_of_the_wall_clock_does_not_end_the_pause_after_a_failure(self) -> None:
        service, tails = self.make(["room"])
        tail = tails.begin("room")
        tail.feed((b"\x47" + b"\x00" * 187) * 4000)
        calls: list[int] = []
        service._ffmpeg_ok = lambda command: calls.append(1) or False  # type: ignore[method-assign]
        service._round()
        self.assertEqual(len(calls), 1, "the first job failed")
        real = time.time
        with mock.patch("live_recorder.snapshots.time.time", lambda: real() + 3600):
            service._round()
        self.assertEqual(len(calls), 1, "an hour on the wall clock is not two minutes of waiting")

    def test_the_scan_asks_for_the_list_of_rooms_a_few_times_not_once_per_room(self) -> None:
        keys = [f"room{number}" for number in range(12)]
        service, _tails = self.make(keys)
        service.directory.mkdir(parents=True, exist_ok=True)
        for key in keys:
            service.still_path(key).write_bytes(b"jpeg")
        service._scan()
        self.assertEqual(sorted(service._index), sorted(keys))
        self.assertLessEqual(self.known_calls, 3, self.known_calls)

    def test_a_room_that_was_removed_while_the_scan_ran_is_not_kept(self) -> None:
        keys = ["a", "b", "c"]
        service, _tails = self.make(keys)
        service.directory.mkdir(parents=True, exist_ok=True)
        for key in keys:
            service.still_path(key).write_bytes(b"jpeg")
        original = service._remove_strangers

        def remove_then_forget(known):
            original(known)
            keys.remove("b")  # the room is removed from the list after the folders were looked at

        service._remove_strangers = remove_then_forget  # type: ignore[method-assign]
        service._scan()
        self.assertEqual(sorted(service._index), ["a", "c"])


class LiveViewPipeTests(unittest.TestCase):
    def test_the_output_pipe_of_a_closed_view_is_closed_too(self) -> None:
        from live_recorder import live_view

        closed: list[str] = []

        class Pipe:
            def __init__(self, name: str) -> None:
                self.name = name

            def write(self, chunk: bytes) -> int:
                return len(chunk)

            def read1(self, size: int) -> bytes:
                return b""

            def close(self) -> None:
                closed.append(self.name)

        class Process:
            stdin, stdout = Pipe("stdin"), Pipe("stdout")

            def kill(self) -> None:
                pass

            def wait(self, timeout=None) -> int:
                return 0

            def poll(self) -> int:
                return 0

        class Source:
            def read(self, size: int) -> bytes:
                return b""

            def close(self) -> None:
                pass

        manager = live_view.LiveViewManager(lambda room: None)
        with mock.patch.object(live_view.subprocess, "Popen", lambda *args, **kwargs: Process()):
            view = live_view.LiveView("room", Source(), "copy", manager)
        view.close()
        self.assertTrue(h.wait_until(lambda: "stdout" in closed, 5), closed)


class HlsOptionsTests(unittest.TestCase):
    def test_both_sites_read_a_stream_with_the_same_timeouts_and_each_adds_its_own_headers(self) -> None:
        from live_recorder.streaming.probe import HlsTiming
        from live_recorder.streaming.tango.stream import StreamTiming

        bigo = BigoProbe(SpyCookies([]), SpyTokens()).new_streamlink_session()  # type: ignore[arg-type]
        defaults = HlsTiming()
        self.assertEqual((defaults.stream_timeout, defaults.segment_timeout, defaults.segment_attempts), (20, 20, 3))
        self.assertEqual(
            (bigo.options.get("stream-timeout"), bigo.options.get("stream-segment-timeout"), bigo.options.get("stream-segment-attempts")),
            (20, 20, 3),
        )
        self.assertTrue(issubclass(StreamTiming, HlsTiming))
        self.assertEqual((StreamTiming().stream_timeout, StreamTiming().segment_attempts, StreamTiming().token_max_age), (20, 3, 3.0))
        self.assertEqual(bigo.options.get("http-headers")["Referer"], "https://www.bigo.tv/")

    def test_a_failed_page_request_closes_the_session_too(self) -> None:
        session = FakeSession("", {})

        def refuse(url, timeout=0):
            raise requests.ConnectionError("no route")

        session.http.get = refuse  # type: ignore[method-assign]
        probe = BigoProbe(SpyCookies([]), SpyTokens())  # type: ignore[arg-type]
        probe.new_streamlink_session = lambda: session  # type: ignore[method-assign,assignment]
        with self.assertRaises(requests.ConnectionError):
            probe.probe(Room("probe3", "Probe"))
        self.assertTrue(session.http.closed, "the connections of a failed check do not pile up")

    def test_the_text_of_a_refusal_of_the_api_is_translated(self) -> None:
        from live_recorder.i18n import Msg, localize

        session = FakeSession(ProbeSessionTests.LIVE_PAGE, {"code": 7, "msg": "bad token"})
        probe = BigoProbe(SpyCookies([]), SpyTokens())  # type: ignore[arg-type]
        with self.assertRaises(RuntimeError) as caught:
            probe._fetch_room_info(session, FakePlugin(session, ""), Room("probe4", "Probe"))
        self.assertIsInstance(caught.exception.args[0], Msg)
        self.assertEqual(localize(caught.exception.args[0], "en"), "Bigo API: bad token")
        self.assertEqual(localize(caught.exception.args[0], "ru"), "Bigo API: bad token")


if __name__ == "__main__":
    unittest.main(verbosity=2)
