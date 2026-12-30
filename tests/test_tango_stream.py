"""The video side of Tango (live_recorder/streaming/tango/tokens.py and stream.py) against the fake Tango server: the CDN token service
(one refresher thread for all readers, cadence, jars of both cookie domains, failures, the end of the thread), TangoStream.open (the
fresh token in the jar before the master playlist, the best variant, independent readers, the re-watch after 45 s, the ended
broadcast, a refused master, a token that cannot be fetched) and, with the real Monitor + StreamRecorder + ffmpeg, whole recordings:
an MP4 with moov and the length of the broadcast, the token cadence against the CDN's 10 s rule, a second open() during the recording,
a broadcast that ends and comes back, and the token-failure path (the reader times out, the MP4 is valid, the room is looked at again);
also a visitor that the token endpoint starts to refuse (403): the service renews it by itself and the recording goes on. No real network."""
from __future__ import annotations

import logging
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

h.build_sandbox()

import tango_fake as tf  # noqa: E402
from requests.cookies import RequestsCookieJar  # noqa: E402
from tango_support import SleepClock, fast_fake, make_api  # noqa: E402

from live_recorder.activity import Activity  # noqa: E402
from live_recorder.core.registry import RecordingRegistry  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.sites import SITE_TANGO  # noqa: E402
from live_recorder.i18n import status_key  # noqa: E402
from live_recorder.streaming.monitor import STATUS_ERROR, STATUS_FINISHED, STATUS_OFFLINE, STATUS_RECORDING, Monitor  # noqa: E402
from live_recorder.streaming.probe import SiteProbe  # noqa: E402
from live_recorder.streaming.recorder import StreamRecorder  # noqa: E402
from live_recorder.streaming.tails import StreamTails  # noqa: E402
from live_recorder.streaming.tango.api import TangoError, TangoTiming, TokenData  # noqa: E402
from live_recorder.streaming.tango.probe import TangoProbe  # noqa: E402
from live_recorder.streaming.tango.stream import StreamTiming, TangoReader, TangoStream, Verdict, best_variant  # noqa: E402
from live_recorder.streaming.tango.tokens import CdnTokenService, TokenTiming, cookie_domain, write_cookies  # noqa: E402

ACCOUNT = "DemoAccount01XXXXXXXXX"
ROOM = Room("tango-" + ACCOUNT, "Storm Tiger", handle="demostreamer01")


def mp4_info(path: Path) -> tuple[bool, float]:
    """(the file has its index = moov, its duration in seconds) as ffmpeg reads it."""
    out = subprocess.run([h.ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace").stderr
    found = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    seconds = int(found.group(1)) * 3600 + int(found.group(2)) * 60 + float(found.group(3)) if found else 0.0
    return found is not None and "moov atom not found" not in out, seconds


class StubTokenApi:
    """What CdnTokenService needs of TangoApi: a clock and `token()`. Each answer is "tok<N>"; `failing` makes the next calls raise,
    `gate` (an Event) holds a call until it is set."""

    def __init__(self) -> None:
        self.clock = time.monotonic
        self.calls = 0
        self.failing = 0
        self.gate: threading.Event | None = None
        self.entered = threading.Event()
        self.lock = threading.Lock()

    def token(self, *, timeout=None, deadline=None) -> TokenData:
        with self.lock:
            self.calls += 1
            number = self.calls
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10)
        with self.lock:
            if self.failing > 0:
                self.failing -= 1
                raise TangoError("Не удалось связаться с Tango (нет сети или сайт недоступен)")
        return TokenData(f"tok{number}", 1_800_000_000 + number, 10.0, "visitor")


def cookie(jar: RequestsCookieJar, name: str, domain: str) -> str | None:
    try:
        return jar.get(name, domain=domain, path="/")
    except Exception:  # an ambiguous or absent cookie
        return None


class CookieDomainTests(unittest.TestCase):
    def test_the_domain_of_the_cdn_cookies(self) -> None:
        table = {
            "https://cinema-de41.tango.me/v2/abc/master.m3u8": ".tango.me",
            "https://tango.me/x": ".tango.me",
            "http://127.0.0.1:8080/v2/abc/master.m3u8": "127.0.0.1",
            "http://[::1]:8080/v2/abc/master.m3u8": "::1",
            "http://localhost:8080/x": "localhost",
            "https://cdn.example.com/x": "cdn.example.com",
            "https://nottango.me/x": "nottango.me",
        }
        for url, domain in table.items():
            self.assertEqual(cookie_domain(url), domain, url)

    def test_the_cookies_are_the_three_the_web_player_sets(self) -> None:
        jar = RequestsCookieJar()
        write_cookies(jar, ".tango.me", TokenData("a=b==", 1_800_000_010, 10.0, "visitor-key"))
        self.assertEqual(
            (cookie(jar, "ttu", ".tango.me"), cookie(jar, "tt", ".tango.me"), cookie(jar, "tte", ".tango.me")),
            ("visitor-key", "a=b==", "1800000010"),
        )
        write_cookies(jar, ".tango.me", TokenData("newer", 1_800_000_020, 10.0, "visitor-key"))
        self.assertEqual(cookie(jar, "tt", ".tango.me"), "newer", "a new token replaces the old one, it is not added next to it")
        self.assertEqual(len(jar), 3)


class TokenServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = StubTokenApi()
        self.fast = TokenTiming(interval=0.2, retry=0.05, fresh_age=0.1, fetch_timeout=2.0)
        self.services: list[CdnTokenService] = []

    def tearDown(self) -> None:
        for service in self.services:
            service.close()

    def make(self, timing: TokenTiming | None = None) -> CdnTokenService:
        service = CdnTokenService(self.api, timing or self.fast)  # type: ignore[arg-type]
        self.services.append(service)
        return service

    def test_the_defaults(self) -> None:
        timing = TokenTiming()
        self.assertEqual((timing.interval, timing.retry, timing.fresh_age, timing.fetch_timeout), (4.5, 1.5, 3.0, 8.0))

    def test_nothing_runs_until_a_jar_is_registered(self) -> None:
        service = self.make()
        time.sleep(0.3)
        self.assertEqual((self.api.calls, service.running, service.registered), (0, False, 0))

    def test_one_thread_serves_every_jar_at_the_cadence(self) -> None:
        service = self.make()
        jars = [RequestsCookieJar() for _ in range(3)]
        for jar in jars:
            service.register(jar, ".tango.me")
        time.sleep(1.1)
        self.assertEqual(sum(thread.name == "tango-token" for thread in threading.enumerate()), 1)
        self.assertTrue(4 <= self.api.calls <= 7, f"every 0.2 s for 1.1 s, not once per jar: {self.api.calls}")
        latest = f"tok{self.api.calls}"
        self.assertTrue(all(cookie(jar, "tt", ".tango.me") in (latest, f"tok{self.api.calls - 1}") for jar in jars), "every jar has the newest token")

    def test_the_default_cadence_is_not_a_fetch_per_poll_of_a_jar(self) -> None:
        service = self.make(TokenTiming())  # 4.5 s
        service.register(RequestsCookieJar(), ".tango.me")
        time.sleep(0.5)
        self.assertEqual(self.api.calls, 1, "one fetch at the start, the next one in 4.5 s")

    def test_each_jar_gets_the_token_on_its_own_domain(self) -> None:
        service = self.make()
        real, local = RequestsCookieJar(), RequestsCookieJar()
        service.register(real, ".tango.me")
        service.register(local, "127.0.0.1")
        self.assertTrue(h.wait_until(lambda: cookie(real, "tt", ".tango.me") and cookie(local, "tt", "127.0.0.1"), 2))
        self.assertIsNone(cookie(real, "tt", "127.0.0.1"))
        self.assertIsNone(cookie(local, "tt", ".tango.me"))
        self.assertTrue(cookie(local, "ttu", "127.0.0.1") == "visitor" and cookie(local, "tte", "127.0.0.1"))

    def test_the_thread_ends_with_the_last_jar_and_starts_again(self) -> None:
        service = self.make(TokenTiming(interval=30, retry=0.05, fresh_age=0.1))  # a long wait: only the wake can end it quickly
        first, second = RequestsCookieJar(), RequestsCookieJar()
        service.register(first, ".tango.me")
        service.register(second, ".tango.me")
        self.assertTrue(service.running)
        service.unregister(first)
        self.assertEqual(service.registered, 1)
        time.sleep(0.2)
        self.assertTrue(service.running, "one jar is left: the refresher goes on")
        service.unregister(second)
        self.assertTrue(h.wait_until(lambda: not service.running, 2), "the refresher does not outlive its last reader")
        service.register(first, ".tango.me")
        self.assertTrue(service.running, "registering again starts a new thread")
        self.assertEqual(service.registered, 1)

    def test_register_and_unregister_in_a_loop_never_leave_a_jar_without_a_thread(self) -> None:
        service = self.make(TokenTiming(interval=0.05, retry=0.02, fresh_age=0.01))
        jar = RequestsCookieJar()
        for _ in range(300):
            service.register(jar, ".tango.me")
            service.unregister(jar)
        service.register(jar, ".tango.me")
        time.sleep(0.05)
        self.assertTrue(service.running, "the jar is registered: a thread serves it")
        calls = self.api.calls
        self.assertTrue(h.wait_until(lambda: self.api.calls > calls + 1, 2))

    def test_a_failed_fetch_is_retried_soon_and_nothing_is_raised(self) -> None:
        service = self.make()
        self.api.failing = 3
        jar = RequestsCookieJar()
        with self.assertLogs("live_recorder", "WARNING") as logged:
            service.register(jar, ".tango.me")
            self.assertTrue(h.wait_until(lambda: cookie(jar, "tt", ".tango.me") is not None, 2), "the retries (0.05 s) got a token")
        self.assertTrue(service.running)
        self.assertEqual(self.api.calls >= 4, True)
        self.assertEqual(len([line for line in logged.output if "CDN token" in line]), 1, "one warning, not one per retry")

    def test_fresh_reuses_a_young_token_and_fetches_an_old_one(self) -> None:
        service = self.make()
        first = service.fresh(5)
        self.assertIs(service.fresh(5), first)
        self.assertEqual(self.api.calls, 1)
        time.sleep(0.15)
        self.assertNotEqual(service.fresh(0.1).token, first.token)
        self.assertEqual(self.api.calls, 2)

    def test_fresh_raises_when_the_fetch_fails(self) -> None:
        service = self.make()
        self.api.failing = 1
        with self.assertRaises(TangoError):
            service.fresh()
        self.assertEqual(service.fresh().token, "tok2")

    def test_readers_that_open_together_make_one_fetch(self) -> None:
        service = self.make(TokenTiming(interval=30, retry=1, fresh_age=5))
        self.api.gate = threading.Event()
        gate = threading.Barrier(8)

        def open_one(_: int) -> str:
            gate.wait(5)
            return service.fresh().token

        with ThreadPoolExecutor(8) as pool:
            futures = [pool.submit(open_one, number) for number in range(8)]
            self.assertTrue(self.api.entered.wait(5))
            time.sleep(0.2)
            self.api.gate.set()
            tokens = {future.result(5) for future in futures}
        self.assertEqual((tokens, self.api.calls), ({"tok1"}, 1))

    def test_close_never_waits_for_a_fetch_that_hangs(self) -> None:
        service = self.make()
        self.api.gate = threading.Event()
        service.register(RequestsCookieJar(), ".tango.me")
        self.assertTrue(self.api.entered.wait(2), "the refresher is inside a fetch that does not return")
        started = time.monotonic()
        service.close()
        service.unregister(RequestsCookieJar())
        self.assertLess(time.monotonic() - started, 0.2)
        self.api.gate.set()
        self.assertTrue(h.wait_until(lambda: not service.running, 2), "the thread ends when the fetch comes back")
        service.register(RequestsCookieJar(), ".tango.me")
        self.assertEqual((service.registered, service.running), (0, False), "a closed service takes no more jars")

    def test_the_thread_is_a_daemon(self) -> None:
        service = self.make()
        service.register(RequestsCookieJar(), ".tango.me")
        thread = next(thread for thread in threading.enumerate() if thread.name == "tango-token")
        self.assertTrue(thread.daemon)


class TokenServiceRecoveryTests(unittest.TestCase):
    """CdnTokenService over the real TangoApi against a fake whose token endpoint refuses the long-lived visitor (403), as the real one
    did ~20 minutes after the start, while a new check-in works."""

    def setUp(self) -> None:
        self.fake = fast_fake()
        self.addCleanup(self.fake.stop)
        self.api = make_api(self.fake, clock=time.monotonic)
        self.addCleanup(self.api.close)
        self.fast = TokenTiming(interval=0.2, retry=0.15, fresh_age=0.1, fetch_timeout=2.0)
        self.service = CdnTokenService(self.api, self.fast)
        self.addCleanup(self.service.close)
        self.jar = RequestsCookieJar()

    def test_the_refresher_renews_the_visitor_by_itself_and_the_tokens_keep_flowing(self) -> None:
        self.service.register(self.jar, "127.0.0.1")
        self.assertTrue(h.wait_until(lambda: cookie(self.jar, "tt", "127.0.0.1") is not None, 3))
        before = cookie(self.jar, "ttu", "127.0.0.1")
        self.fake.block_visitor()
        with self.assertLogs("live_recorder", "DEBUG") as logged:
            self.assertTrue(h.wait_until(lambda: self.api.check_ins == 2, 3), "one renewal")
            self.assertTrue(h.wait_until(lambda: cookie(self.jar, "ttu", "127.0.0.1") != before, 3), "the jar got a token of the new visitor")
            fetches = self.service.fetches
            self.assertTrue(h.wait_until(lambda: self.service.fetches >= fetches + 3, 3), "and the cadence goes on")
        self.assertTrue(self.service.running)
        self.assertEqual(self.fake.statuses(tf.TOKEN).get(403), 1, "one refused request in all, not one per cycle")
        self.assertEqual(self.api.check_ins, 2)
        self.assertEqual(len([line for line in logged.output if "the visitor session was renewed (code 403)" in line]), 1)
        self.assertFalse([line for line in logged.output if "CDN token" in line], "a recovery inside one fetch is not a failure of the refresher")
        self.assertEqual(cookie(self.jar, "ttu", "127.0.0.1"), self.fake.requests(tf.TOKEN)[-1].headers.get("username"))

    def test_fresh_of_a_reader_recovers_in_the_same_call(self) -> None:
        first = self.service.fresh()
        self.fake.block_visitor()
        time.sleep(0.12)  # older than fresh_age
        second = self.service.fresh()
        self.assertNotEqual(second.username, first.username)
        self.assertEqual((self.service.fetches, self.api.check_ins), (2, 2))

    def test_a_refusal_that_a_new_visitor_does_not_cure_never_kills_the_thread_nor_hammers_the_check_in(self) -> None:
        self.fake.fail(tf.TOKEN, status=403)  # every visitor is refused
        self.service.register(self.jar, "127.0.0.1")
        with self.assertLogs("live_recorder", "DEBUG") as logged:
            self.assertTrue(h.wait_until(lambda: self.fake.hits(tf.TOKEN) >= 7, 6))
        self.assertTrue(self.service.running)
        self.assertEqual(self.api.check_ins, 2, "the first visitor and ONE renewal: the other refusals are inside the minimum interval")
        warnings = [record.getMessage() for record in logged.records if record.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1, "the first failure is a warning, the next ones are debug lines")
        self.assertIn("Tango denied access (403)", warnings[0])
        self.assertIsNone(cookie(self.jar, "tt", "127.0.0.1"))
        self.fake.clear_failures(tf.TOKEN)  # Tango lets the visitor in again
        self.assertTrue(h.wait_until(lambda: cookie(self.jar, "tt", "127.0.0.1") is not None, 3), "the same thread recovers")
        self.assertEqual(self.api.check_ins, 2)


class VerdictTests(unittest.TestCase):
    def verdict(self, **fields) -> Verdict:
        base = dict(stream_id="s" * 22, account_id=ACCOUNT, kind="PUBLIC", status="LIVING", master_url="https://x/master.m3u8", thumbnail="", watched_at=0.0)
        return Verdict(**{**base, **fields})

    def test_what_can_be_recorded_and_what_cannot(self) -> None:
        self.assertEqual(self.verdict().problem, "")
        self.assertEqual(self.verdict(kind="PRIVATE").problem, "закрытый эфир (PRIVATE)")
        self.assertEqual(self.verdict(kind="").problem, "закрытый эфир (вид неизвестен)")
        self.assertEqual(self.verdict(status="PAUSED").problem, "эфир не идёт (PAUSED)")
        self.assertEqual(self.verdict(master_url="").problem, "Tango не дал ссылку на поток")
        self.assertEqual(self.verdict(status="FAILED_TERMINATED", kind="").problem, "эфир недоступен (FAILED_TERMINATED)")
        self.assertEqual(self.verdict(status="FAILED_UNAUTHORIZED", kind="").problem, "эфир только для вошедших в Tango (анонимно не записать)")

    def test_the_best_variant_is_the_one_with_the_most_pixels_then_bandwidth(self) -> None:
        def playlist(uri, width, height, bandwidth):
            return SimpleNamespace(uri=uri, stream_info=SimpleNamespace(resolution=SimpleNamespace(width=width, height=height), bandwidth=bandwidth))

        playlists = [playlist("sd", 640, 360, 900), playlist("hd", 1280, 720, 2300), playlist("hd2", 1280, 720, 3000), playlist("none", 0, 0, 5000)]
        playlists[3].stream_info.resolution = None
        multivariant = SimpleNamespace(playlists=playlists)
        streams = {name: SimpleNamespace(url=name, multivariant=multivariant) for name in ("sd", "hd", "hd2", "none")}
        self.assertEqual(best_variant(streams).url, "hd2")
        self.assertEqual(best_variant({"a": SimpleNamespace(url="a"), "b": SimpleNamespace(url="b")}).url, "a", "nothing tells them apart: the first")


class StreamCase(unittest.TestCase):
    """A TangoStream made by the probe, against the fast fake (a stub video: the bytes are not video, streamlink does not mind)."""

    def build(self, clock=None, token_timing: TokenTiming | None = None, stream_timing: StreamTiming | None = None, token_visitor: bool = False, **fake_kwargs) -> TangoStream:
        self.fake = fast_fake(**fake_kwargs)
        self.addCleanup(self.fake.stop)
        self.fake.add_streamer(ACCOUNT, ["demostreamer01"], "Storm Tiger")
        self.clock = clock if clock is not None else time.monotonic
        self.api = make_api(self.fake, clock=self.clock)
        self.addCleanup(self.api.close)
        token_api = make_api(self.fake, clock=self.clock) if token_visitor else self.api  # (a visitor of its own for the tokens, or the same one)
        if token_visitor:
            self.addCleanup(token_api.close)
        self.tokens = CdnTokenService(token_api, token_timing)
        self.addCleanup(self.tokens.close)
        self.probe = TangoProbe(self.api, self.tokens, stream_timing=stream_timing, https_only_covers=False)
        self.readers: list = []
        self.addCleanup(lambda: [reader.close() for reader in self.readers])
        result = self.probe.probe(ROOM)
        assert isinstance(result.stream, TangoStream), result
        return result.stream

    def open(self, stream: TangoStream):
        reader = stream.open()
        self.readers.append(reader)
        return reader

    def read_some(self, reader, minimum: int = 300) -> int:
        """Reads until `minimum` bytes came (one segment of the stub video is 376 bytes) or 8 s passed."""
        total, deadline = 0, time.monotonic() + 8
        while total < minimum and time.monotonic() < deadline:
            total += len(reader.read(65536))
        return total


class TangoStreamTests(StreamCase):
    def test_open_gives_video_and_the_master_playlist_is_fetched_with_a_fresh_token(self) -> None:
        reader = self.open(self.build())
        self.assertGreater(self.read_some(reader), 300)
        master = self.fake.requests(tf.MASTER)
        self.assertEqual([record.status for record in master], [200], "the master got its token on the first try, not after a 401")
        self.assertEqual(set(master[0].cookies) >= {"ttu", "tt", "tte"}, True)
        self.assertLess(master[0].token_age, 3.0)
        self.assertNotIn(401, self.fake.statuses(tf.PLAYLIST))

    def test_the_session_speaks_like_the_web_player(self) -> None:
        stream = self.build(stream_timing=StreamTiming(stream_timeout=7, segment_timeout=9, segment_attempts=2))
        self.read_some(self.open(stream))
        headers = self.fake.requests(tf.MASTER)[0].headers
        self.assertEqual((headers["referer"], headers["origin"]), ("https://www.tango.me/", "https://www.tango.me"))
        self.assertIn("Mozilla", headers["user-agent"])
        session = stream.new_streamlink_session()
        self.addCleanup(session.http.close)
        self.assertEqual((session.options.get("stream-timeout"), session.options.get("stream-segment-timeout"), session.options.get("stream-segment-attempts")), (7, 9, 2))
        stream.timing = StreamTiming(stream_timeout=11)  # read when a stream is opened, not captured
        again = stream.new_streamlink_session()
        self.addCleanup(again.http.close)
        self.assertEqual(again.options.get("stream-timeout"), 11)

    def test_the_best_variant_is_played(self) -> None:
        stream = self.build()
        self.read_some(self.open(stream))
        hashes = self.fake.streamer(ACCOUNT).broadcast.variant_hashes
        paths = {record.path for record in self.fake.requests(tf.PLAYLIST)}
        self.assertEqual(len(paths), 1)
        self.assertIn(hashes["hd"], next(iter(paths)))

    def test_close_takes_the_jar_away_before_the_inner_reader_is_closed(self) -> None:
        reader = self.open(self.build())
        self.read_some(reader)
        self.assertEqual(self.tokens.registered, 1)
        seen: list[int] = []
        inner_close = reader._inner.close

        def closing() -> None:
            seen.append(self.tokens.registered)
            inner_close()

        reader._inner.close = closing
        reader.close()
        self.assertTrue(seen and set(seen) == {0}, f"unregistered first: no refresher outlives its readers {seen}")
        reader.close()  # closing twice is harmless
        self.assertEqual(self.tokens.registered, 0)
        self.assertTrue(h.wait_until(lambda: not self.tokens.running, 2))

    def test_every_open_is_a_reader_of_its_own_and_one_refresher_serves_both(self) -> None:
        stream = self.build(token_timing=TokenTiming(interval=0.3, retry=0.1, fresh_age=0.2))
        first, second = self.open(stream), self.open(stream)
        self.assertIsNot(first, second)
        self.assertEqual(self.tokens.registered, 2)
        self.assertGreater(self.read_some(first), 300)
        self.assertGreater(self.read_some(second), 300)
        first.close()
        self.assertEqual((self.tokens.registered, self.tokens.running), (1, True))
        issued = self.fake.tokens_issued
        self.assertGreater(self.read_some(second, 1000), 300, "the other reader keeps its data")
        self.assertGreater(self.fake.tokens_issued, issued, "the refresher goes on for the reader that is left")
        second.close()
        self.assertTrue(h.wait_until(lambda: not self.tokens.running, 2))
        issued = self.fake.tokens_issued
        time.sleep(0.7)
        self.assertEqual(self.fake.tokens_issued, issued, "no more token requests once the last reader is closed")
        self.assertNotIn(401, self.fake.statuses(tf.PLAYLIST))
        self.assertNotIn(401, self.fake.statuses(tf.MASTER))
        third = self.open(stream)  # a stream can be opened again after all its readers were closed
        self.assertGreater(self.read_some(third), 300)
        self.assertTrue(self.tokens.running)

    def test_open_after_the_token_endpoint_refused_the_visitor_renews_it_and_the_recording_can_start(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock, token_timing=TokenTiming(interval=60))
        self.assertGreater(self.read_some(self.open(stream)), 300)
        self.fake.block_visitor()
        clock.advance(50)  # the cached token is old, the verdict is asked again
        reader = self.open(stream)
        self.assertGreater(self.read_some(reader), 300)
        self.assertEqual(self.fake.statuses(tf.TOKEN), {200: 2, 403: 1}, "the refused request was repeated by the client, not by the stream")
        self.assertEqual(self.api.check_ins, 2)
        self.assertEqual(clock.sleeps, [], "no retry pause of the stream: the api healed the call inside")
        self.assertEqual([record.status for record in self.fake.requests(tf.MASTER)], [200, 200])

    def test_the_tokens_are_fetched_by_a_visitor_of_their_own_and_the_recording_does_not_mind(self) -> None:
        stream = self.build(token_visitor=True)
        self.assertGreater(self.read_some(self.open(stream)), 300)
        self.assertIsNot(self.tokens.api, self.api)
        self.assertEqual((self.api.check_ins, self.tokens.api.check_ins), (1, 1))
        visitor_of = lambda endpoint: {record.cookies.get("Tango-VT") for record in self.fake.requests(endpoint)}  # noqa: E731
        self.assertEqual(len(visitor_of(tf.TOKEN)), 1)
        self.assertEqual(len(visitor_of(tf.WATCH)), 1)
        self.assertTrue(visitor_of(tf.TOKEN).isdisjoint(visitor_of(tf.WATCH)), "the token was asked for by another visitor than the one that watched")
        self.assertEqual([record.status for record in self.fake.requests(tf.MASTER)], [200])
        self.assertNotIn(401, self.fake.statuses(tf.PLAYLIST))

    def test_a_verdict_older_than_45_s_is_asked_again_when_a_stream_is_opened(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock)
        self.assertEqual(self.fake.watches(ACCOUNT), 1)
        self.open(stream)
        clock.advance(30)
        self.open(stream)
        self.assertEqual(self.fake.watches(ACCOUNT), 1, "30 s: the verdict is good")
        clock.advance(20)  # 50 s since the watch
        self.open(stream)
        self.assertEqual(self.fake.watches(ACCOUNT), 2, "older than 45 s: watch again")
        self.assertEqual(stream.entry.verdict.watched_at, clock())
        self.open(stream)
        self.assertEqual(self.fake.watches(ACCOUNT), 2)
        self.assertEqual(self.probe.probe(ROOM).stream.entry, stream.entry, "the probe and the stream share one verdict")
        self.assertEqual(self.fake.watches(ACCOUNT), 2)

    def test_the_rewatch_time_is_read_when_it_is_needed(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock)
        self.api.timing = TangoTiming(rewatch_after=5.0)
        clock.advance(6)
        self.open(stream)
        self.assertEqual(self.fake.watches(ACCOUNT), 2)

    def test_a_broadcast_that_has_ended_gives_a_reader_without_data(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock)
        self.fake.end_stream(ACCOUNT, stale_id=True)
        clock.advance(50)
        before = self.fake.hits(tf.MASTER)
        reader = stream.open()
        self.assertEqual(reader.read(1000), b"")
        reader.close()
        self.assertEqual((self.fake.hits(tf.MASTER), self.tokens.registered), (before, 0))
        self.assertIn("недоступен", stream.entry.verdict.problem)

    def test_a_broadcast_that_went_private_is_not_opened(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock)
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        clock.advance(50)
        self.assertEqual(stream.open().read(10), b"")
        self.assertEqual(stream.entry.verdict.problem, "закрытый эфир (PRIVATE)")
        self.assertEqual(self.tokens.registered, 0)

    def test_a_failed_watch_at_open_is_an_error_and_leaves_nothing_behind(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock)
        self.fake.fail(tf.WATCH, status=503)
        clock.advance(50)
        with self.assertRaises(TangoError) as caught:
            stream.open()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual((self.tokens.registered, self.tokens.running), (0, False))

    def test_a_token_that_cannot_be_fetched_stops_the_open_before_the_cdn_is_asked(self) -> None:
        stream = self.build()
        self.fake.fail(tf.TOKEN, status=503)
        before = self.fake.hits(tf.MASTER)
        with self.assertRaises(TangoError) as caught:
            stream.open()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual((self.fake.hits(tf.MASTER), self.tokens.registered), (before, 0))

    def test_one_failed_token_request_is_retried_once_and_the_open_goes_through(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock)
        self.fake.fail(tf.TOKEN, status=503, count=1)  # the endpoint hiccups once
        reader = self.open(stream)
        self.assertGreater(self.read_some(reader), 300)
        self.assertEqual(self.fake.statuses(tf.TOKEN), {503: 1, 200: 1}, "one failure, one retry")
        self.assertEqual(clock.sleeps, [TokenTiming().retry], "the retry came after the token service's retry pause")
        self.assertEqual([record.status for record in self.fake.requests(tf.MASTER)], [200])

    def test_two_failed_token_requests_in_a_row_are_an_error_after_exactly_one_retry(self) -> None:
        clock = SleepClock()
        stream = self.build(clock=clock)
        self.fake.fail(tf.TOKEN, status=503)
        with self.assertRaises(TangoError):
            stream.open()
        self.assertEqual(self.fake.hits(tf.TOKEN), 2)
        self.assertEqual(clock.sleeps, [TokenTiming().retry])

    def test_a_master_that_the_cdn_refuses_leaves_no_jar_and_no_thread(self) -> None:
        stream = self.build()
        self.fake.end_stream(ACCOUNT, mode="404")  # the verdict still says live; the CDN says 404
        with self.assertRaises(OSError):
            stream.open()
        self.assertEqual(self.tokens.registered, 0)
        self.assertTrue(h.wait_until(lambda: not self.tokens.running, 2))

    def test_a_reader_that_cannot_start_leaves_no_jar_and_no_thread(self) -> None:
        stream = self.build()
        with mock.patch("live_recorder.streaming.tango.stream.HLSStream.open", side_effect=OSError("cannot start")):
            with self.assertRaises(OSError):
                stream.open()
        self.assertEqual(self.tokens.registered, 0)
        self.assertTrue(h.wait_until(lambda: not self.tokens.running, 2))

    def test_a_read_that_fails_is_the_callers_to_handle(self) -> None:
        reader = TangoReader(SimpleNamespace(read=mock.Mock(side_effect=OSError("Read timeout")), close=mock.Mock()), SimpleNamespace(http=mock.Mock()), self.tokens_stub(), object())
        with self.assertRaises(OSError):
            reader.read(10)

    def tokens_stub(self):
        return SimpleNamespace(unregister=lambda jar: None)


class RecordingCase(unittest.TestCase):
    """Whole recordings: the real Monitor + StreamRecorder + ffmpeg against the fake Tango with real H.264/AAC in its segments."""

    def build(self, token_timing: TokenTiming | None = None, stream_timing: StreamTiming | None = None, poll: float = 0.4, **fake_kwargs) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = h.paths(Path(self.tmp.name), Path(self.tmp.name) / "recordings")  # (the sandbox's own folder is shared by the tests)
        self.fake = tf.TangoFake(**fake_kwargs).start()
        self.addCleanup(self.fake.stop)
        self.fake.add_streamer(ACCOUNT, ["demostreamer01"], "Storm Tiger")
        self.api = make_api(self.fake, clock=time.monotonic)
        self.addCleanup(self.api.close)
        self.tokens = CdnTokenService(self.api, token_timing)
        self.addCleanup(self.tokens.close)
        self.probe = TangoProbe(self.api, self.tokens, stream_timing=stream_timing, https_only_covers=False)
        self.store = RoomStore(Path(self.tmp.name) / "rooms.json")
        self.store.add(ROOM)
        self.monitor = Monitor(
            self.store, self.paths, SiteProbe({SITE_TANGO: self.probe}), StreamRecorder(RecordingRegistry(), StreamTails()), Activity(self.paths),
            timing=h.quiet_monitor_timing(poll_seconds=poll, recheck_after_recording_seconds=poll),
        )
        self.addCleanup(h.stop_monitor, self.monitor)

    def status(self) -> str:
        return status_key(self.monitor.status_for(ROOM))  # (the template: the same in every language)

    def wait_status(self, wanted: str, timeout: float = 12.0) -> bool:
        return h.wait_until(lambda: self.status() == wanted, timeout, 0.02)

    def recordings(self) -> list[Path]:
        return sorted(self.paths.room_dir(ROOM).rglob("*.mp4"))

    def statuses_told(self) -> list[str]:
        return [status_key(text) for _, _, text in self.monitor.recent_events(100)]


class RecordingTests(RecordingCase):
    def test_a_recording_is_a_valid_mp4_as_long_as_the_broadcast_and_the_token_keeps_up(self) -> None:
        self.build()  # the default token cadence (4.5 s) against the CDN's 10 s rule
        self.monitor.start()
        self.assertTrue(self.wait_status(STATUS_RECORDING), self.status())
        began = time.monotonic()
        time.sleep(3)
        viewer = self.monitor.stream_for(ROOM).open()  # a live view opens a second reader on the same stream
        self.assertGreater(len(viewer.read(65536)), 1000)
        viewer.close()
        self.assertEqual((self.tokens.registered, self.tokens.running), (1, True), "the recording's jar is still served after the view closed")
        time.sleep(max(0.0, 10.5 - (time.monotonic() - began)))
        self.assertEqual(self.status(), STATUS_RECORDING)
        self.assertTrue(h.stop_monitor(self.monitor, 10))
        elapsed = time.monotonic() - began
        files = self.recordings()
        self.assertEqual(len(files), 1)
        has_moov, duration = mp4_info(files[0])
        self.assertTrue(has_moov, "the MP4 has its index")
        self.assertGreater(duration, elapsed - 2.0)
        self.assertLess(duration, elapsed + 4.5, "it starts a few segments behind the live edge")
        self.assertGreaterEqual(self.fake.tokens_issued, 3, "more than the one token of the start")
        for endpoint in (tf.MASTER, tf.PLAYLIST, tf.SEGMENT):
            self.assertNotIn(401, self.fake.statuses(endpoint), endpoint)
        ages = [record.token_age for record in self.fake.cdn_requests() if record.endpoint in (tf.MASTER, tf.PLAYLIST)]
        self.assertLess(max(ages), 7.0, "every playlist request carried a token younger than the CDN's 10 s")
        print(f"[recording] {elapsed:.1f} s on air -> MP4 of {duration:.1f} s; {self.fake.tokens_issued} tokens; oldest token at a playlist request {max(ages):.1f} s", flush=True)
        self.assertTrue(h.wait_until(lambda: not self.tokens.running, 3), "the refresher stops with the last reader")
        issued = self.fake.tokens_issued
        time.sleep(1.0)
        self.assertEqual((self.tokens.registered, self.fake.tokens_issued), (0, issued))

    def test_a_broadcast_that_ends_is_finished_and_the_next_one_is_recorded(self) -> None:
        self.build(token_timing=TokenTiming(interval=1.0, retry=0.3))
        self.monitor.start()
        self.assertTrue(self.wait_status(STATUS_RECORDING), self.status())
        time.sleep(3)
        self.fake.end_stream(ACCOUNT)  # ENDLIST: the reader ends by itself
        self.assertTrue(self.wait_status(STATUS_FINISHED, 8), self.status())
        self.assertTrue(self.wait_status(STATUS_OFFLINE, 5), f"looked at again after a short pause: {self.status()}")
        self.fake.set_live(ACCOUNT, True)  # a new broadcast, a new stream id
        self.assertTrue(self.wait_status(STATUS_RECORDING, 8), self.status())
        time.sleep(2.5)
        self.assertTrue(h.stop_monitor(self.monitor, 10))
        files = self.recordings()
        self.assertEqual(len(files), 2, "one MP4 per broadcast")
        for path in files:
            self.assertTrue(mp4_info(path)[0], f"{path.name} has its index")
        told = self.statuses_told()
        self.assertEqual(
            [text for text in told if text in (STATUS_RECORDING, STATUS_FINISHED, STATUS_OFFLINE)][:4],
            [STATUS_RECORDING, STATUS_FINISHED, STATUS_OFFLINE, STATUS_RECORDING],
        )
        self.assertEqual(self.fake.hits(tf.WATCH), 2, "one watch per broadcast, not one per poll")
        self.assertTrue(h.wait_until(lambda: not self.tokens.running, 3))

    def test_a_recording_goes_on_when_the_token_endpoint_starts_to_refuse_the_visitor(self) -> None:
        # The real log: ~20 minutes after the start the token endpoint answered 403 to the visitor that had polled all that time.
        self.build(token_timing=TokenTiming(interval=1.0, retry=0.3))
        self.monitor.start()
        self.assertTrue(self.wait_status(STATUS_RECORDING), self.status())
        time.sleep(2.5)
        self.assertEqual(self.api.check_ins, 1)
        self.fake.block_visitor()
        began = time.monotonic()
        time.sleep(6.0)  # six refreshes after the block
        self.assertEqual(self.status(), STATUS_RECORDING)
        self.assertTrue(h.stop_monitor(self.monitor, 10))
        elapsed = time.monotonic() - began + 2.5
        self.assertEqual(self.fake.statuses(tf.TOKEN).get(403), 1, "one refused request, then the renewed visitor is served")
        self.assertEqual(self.api.check_ins, 2)
        for endpoint in (tf.MASTER, tf.PLAYLIST, tf.SEGMENT):
            self.assertNotIn(401, self.fake.statuses(endpoint), endpoint)
        self.assertEqual(len(self.recordings()), 1, "one unbroken recording")
        has_moov, duration = mp4_info(self.recordings()[0])
        self.assertTrue(has_moov)
        self.assertGreater(duration, elapsed - 2.0)
        self.assertGreaterEqual(self.fake.tokens_issued, 7)
        self.assertTrue(h.wait_until(lambda: not self.tokens.running, 3))

    def test_a_token_that_cannot_be_renewed_ends_the_recording_by_a_read_timeout_and_the_room_recovers(self) -> None:
        # Scaled down: the CDN refuses a playlist whose token is older than 2.5 s (10 s in reality) and the reader gives up after 4 s
        # without data (20 s in reality).
        self.build(
            token_timing=TokenTiming(interval=1.0, retry=0.3), stream_timing=StreamTiming(stream_timeout=4.0, segment_timeout=5.0),
            playlist_max_age=2.5,
        )
        outcomes: list[tuple[float, str]] = []
        original = TangoReader.read

        def spy(reader, size=-1):
            try:
                data = original(reader, size)
            except BaseException as exc:
                outcomes.append((time.monotonic(), f"{type(exc).__name__}: {exc}"))
                raise
            if not data:
                outcomes.append((time.monotonic(), "empty"))
            return data

        with mock.patch.object(TangoReader, "read", spy):
            self.monitor.start()
            self.assertTrue(self.wait_status(STATUS_RECORDING), self.status())
            time.sleep(2.5)
            self.assertNotIn(401, self.fake.statuses(tf.PLAYLIST), "healthy so far")
            failed_at = time.monotonic()
            failed_wall = time.time()  # (the fake stamps its records with the wall clock)
            self.fake.fail(tf.TOKEN, status=503)  # the token endpoint is down from now on
            self.assertTrue(self.wait_status(STATUS_FINISHED, 20), f"the reader gave up: {self.status()}")
            finished_after = time.monotonic() - failed_at
            first_401 = next(record.at for record in self.fake.requests(tf.PLAYLIST) if record.status == 401)
            self.assertTrue(h.wait_until(lambda: len(self.recordings()) == 1, 5))
            has_moov, duration = mp4_info(self.recordings()[0])
            self.assertTrue(has_moov, "ffmpeg closed the MP4 properly")
            self.assertGreater(duration, 2.0)
            # While the token endpoint stays down the room cannot be reopened: an error with the monitor's backoff, no recording.
            self.assertTrue(h.wait_until(lambda: self.status() == STATUS_ERROR, 6), self.status())
            self.assertIn("503", self.monitor.status_for(ROOM))  # (the words, not the template)
            self.fake.clear_failures(tf.TOKEN)
            self.assertTrue(self.wait_status(STATUS_RECORDING, 15), f"the room records again once the token is back: {self.status()}")
            time.sleep(1.5)
        timed_out = [text for _, text in outcomes if text.startswith("OSError")]
        self.assertTrue(timed_out and "Read timeout" in timed_out[0], f"the end was a read timeout, not an empty read: {outcomes}")
        self.assertNotEqual(outcomes[0][1], "empty")
        self.assertLess(finished_after, 16.0)
        self.assertGreater(first_401, failed_wall)
        self.assertTrue(h.stop_monitor(self.monitor, 10))
        self.assertEqual(len(self.recordings()), 2, "the second session after the recovery")
        for path in self.recordings():
            self.assertTrue(mp4_info(path)[0])
        print(f"[token failure] failed at +0.0 s; first playlist 401 at +{first_401 - failed_wall:.1f} s; room 'эфир завершён' at +{finished_after:.1f} s; reader outcome {outcomes[0][1]}", flush=True)


if __name__ == "__main__":
    unittest.main()
