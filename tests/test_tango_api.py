"""TangoApi (live_recorder/streaming/tango/api.py) against the fake Tango server: the visitor check-in (once per process, one
renewal per generation after a 401 and one retry), per-thread sessions, the empty-body POSTs, the global minimum gap between polls,
the timeouts and the deadline checked before every request, the renewal of a visitor that the gateway refuses (403) with its minimum
interval, and each call's answer. No real network."""
from __future__ import annotations

import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

h.build_sandbox()

import requests  # noqa: E402
import tango_fake as tf  # noqa: E402
from tango_support import Factory, SleepClock, fast_fake, make_api, plain_session  # noqa: E402

from live_recorder.streaming.tango.api import (  # noqa: E402
    TangoApi, TangoBudgetError, TangoError, TangoProfile, TangoTiming, TokenData, WatchResult,
)

ACCOUNT = "DemoAccount01XXXXXXXXX"
OTHER = "B" * 22


class ApiCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = fast_fake()
        self.addCleanup(self.fake.stop)
        self.fake.add_streamer(ACCOUNT, ["demostreamer01", "old-name"], "Storm Tiger")
        self.clock = SleepClock()
        self.api = make_api(self.fake, clock=self.clock)
        self.addCleanup(self.api.close)


class CheckInTests(ApiCase):
    def test_nothing_is_asked_until_the_first_call(self) -> None:
        self.assertEqual(self.fake.hits(), 0)
        self.assertEqual(self.api.check_ins, 0)

    def test_one_check_in_per_process_for_any_number_of_calls(self) -> None:
        self.api.alias_to_account("demostreamer01")
        self.api.live_stream_id(ACCOUNT)
        self.api.profile(ACCOUNT)
        self.api.token()
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 1)
        self.assertEqual(self.api.check_ins, 1)

    def test_the_check_in_post_has_a_length_and_is_not_answered_with_411(self) -> None:
        self.api.alias_to_account("x")
        self.assertEqual(self.fake.statuses(tf.CHECK_IN), {200: 1})
        self.assertEqual(self.fake.requests(tf.CHECK_IN)[0].headers.get("content-length"), "0")
        self.assertEqual(self.fake.requests(tf.CHECK_IN)[0].query, {"appId": "tango"})

    def test_a_401_renews_the_session_once_and_the_call_goes_through(self) -> None:
        self.api.alias_to_account("old-name")
        self.fake.invalidate_visitors()
        self.assertEqual(self.api.alias_to_account("old-name"), ACCOUNT)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)
        self.assertEqual(self.fake.statuses(tf.ALIAS), {200: 2, 401: 1})
        self.api.live_stream_id(ACCOUNT)  # the new cookies serve the next calls: no third check-in
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)

    def test_a_401_that_stays_is_an_error_after_one_renewal_and_one_retry(self) -> None:
        self.api.alias_to_account("x")
        self.fake.fail(tf.ALIAS, status=401)
        with self.assertRaises(TangoError) as caught:
            self.api.alias_to_account("x")
        self.assertEqual(caught.exception.status, 401)
        self.assertIn("401", str(caught.exception))
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2, "one renewal, not a loop")
        self.assertEqual(self.fake.hits(tf.ALIAS), 3, "the first call of the warm-up, the failed one and ONE retry")

    def test_threads_that_meet_the_same_dead_session_renew_it_once(self) -> None:
        self.api.alias_to_account("x")
        self.fake.invalidate_visitors()
        gate = threading.Barrier(8)

        def call(_: int) -> str | None:
            gate.wait(5)
            return self.api.alias_to_account("old-name")

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(call, range(8)))
        self.assertEqual(results, [ACCOUNT] * 8)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2, "the warm-up check-in and ONE renewal for all eight threads")

    def test_threads_of_a_fresh_process_check_in_once(self) -> None:
        gate = threading.Barrier(8)

        def call(_: int) -> str | None:
            gate.wait(5)
            return self.api.alias_to_account("old-name")

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(call, range(8))), [ACCOUNT] * 8)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 1)

    def test_a_failed_check_in_is_an_error_and_the_next_call_tries_again(self) -> None:
        self.fake.fail(tf.CHECK_IN, count=1, status=503)
        with self.assertRaises(TangoError) as caught:
            self.api.alias_to_account("x")
        self.assertEqual(caught.exception.status, 503)
        self.assertIn("сессию посетителя", str(caught.exception))
        self.assertEqual(self.api.alias_to_account("old-name"), ACCOUNT)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)


class VisitorRenewalTests(ApiCase):
    """A 403 renews the visitor like a 401 does (the token endpoint refuses a long-lived visitor, a fresh one is served), but at most
    once per `renew_min_interval`: a refusal that a new visitor does not cure (a region block) must not become a stream of check-ins."""

    LOG_LINE = "the visitor session was renewed (code 403)"

    def test_a_403_renews_the_visitor_once_and_the_call_goes_through(self) -> None:
        first = self.api.token()
        self.fake.block_visitor()
        with self.assertLogs("live_recorder", "INFO") as logged:
            second = self.api.token()
        self.assertTrue(second.token)
        self.assertNotEqual(second.username, first.username, "the token belongs to the new visitor")
        self.assertEqual(self.fake.requests(tf.TOKEN)[-1].headers.get("username"), second.username, "and the retry carries the NEW analytics key")
        self.assertEqual(self.fake.statuses(tf.TOKEN), {200: 2, 403: 1})
        self.assertEqual((self.fake.hits(tf.CHECK_IN), self.api.check_ins), (2, 2))
        self.assertEqual(len([line for line in logged.output if self.LOG_LINE in line]), 1, logged.output)
        self.assertEqual(len(logged.output), 1, "one line about the recovery and nothing else")
        with self.assertNoLogs("live_recorder", "INFO"):
            for _ in range(3):
                self.api.token()  # the new visitor serves the next calls: no more check-ins, no more lines
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)

    def test_the_polling_calls_of_a_visitor_that_is_refused_by_the_token_endpoint_do_not_renew_it(self) -> None:
        self.api.token()
        self.fake.block_visitor()  # only the token endpoint refuses
        self.api.alias_to_account("old-name")
        self.api.live_stream_id(ACCOUNT)
        self.api.profile(ACCOUNT)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 1)

    def test_any_gateway_call_is_renewed_after_a_403(self) -> None:
        self.api.alias_to_account("x")
        self.fake.block_visitor("*")
        self.assertEqual(self.api.alias_to_account("old-name"), ACCOUNT)
        self.assertEqual((self.fake.statuses(tf.ALIAS), self.fake.hits(tf.CHECK_IN)), ({200: 2, 403: 1}, 2))

    def test_a_second_403_in_the_same_call_is_the_error(self) -> None:
        self.api.token()
        self.fake.fail(tf.TOKEN, status=403)  # a new visitor is refused too
        with self.assertNoLogs("live_recorder", "INFO"):
            with self.assertRaises(TangoError) as caught:
                self.api.token()
        self.assertEqual((caught.exception.status, str(caught.exception)), (403, "Tango отказал в доступе (403)"))
        self.assertFalse(caught.exception.transient)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2, "one renewal, not a loop")
        self.assertEqual(self.fake.hits(tf.TOKEN), 3, "the warm-up, the refused call and ONE retry")

    def test_the_first_check_in_of_the_process_is_not_a_renewal(self) -> None:
        self.fake.fail(tf.TOKEN, status=403)
        with self.assertRaises(TangoError):
            self.api.token()
        self.assertEqual((self.fake.hits(tf.CHECK_IN), self.fake.hits(tf.TOKEN)), (2, 2))

    def test_a_403_inside_the_minimum_interval_raises_at_once_without_a_check_in(self) -> None:
        self.api.token()
        self.fake.fail(tf.TOKEN, status=403)
        with self.assertRaises(TangoError):
            self.api.token()  # the renewal that did not help
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)
        hits = self.fake.hits(tf.TOKEN)
        for waited in (0.0, 10.0, 19.9):  # 29.9 s after the renewal
            self.clock.advance(waited)
            with self.assertRaises(TangoError) as caught:
                self.api.token()
            self.assertEqual(caught.exception.status, 403)
            hits += 1
            self.assertEqual((self.fake.hits(tf.CHECK_IN), self.fake.hits(tf.TOKEN)), (2, hits), "no check-in, no retry: one request")
        self.clock.advance(0.2)  # 30.1 s
        with self.assertRaises(TangoError):
            self.api.token()
        self.assertEqual((self.fake.hits(tf.CHECK_IN), self.fake.hits(tf.TOKEN)), (3, hits + 2), "after the interval: a renewal and a retry again")

    def test_after_the_interval_a_blocked_visitor_is_renewed_again_and_the_call_succeeds(self) -> None:
        self.api.token()
        self.fake.block_visitor()
        self.api.token()  # renewal 1
        self.fake.block_visitor()  # the new visitor is refused as well, later
        with self.assertRaises(TangoError):
            self.api.token()  # too soon
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)
        self.clock.advance(31)
        with self.assertLogs("live_recorder", "INFO") as logged:
            self.assertTrue(self.api.token().token)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 3)
        self.assertEqual(len([line for line in logged.output if self.LOG_LINE in line]), 1)

    def test_the_minimum_interval_is_read_when_it_is_needed(self) -> None:
        self.assertEqual(TangoTiming().renew_min_interval, 30.0)
        self.api.token()
        self.fake.block_visitor()
        self.api.token()
        self.fake.block_visitor()
        self.api.timing = replace(self.api.timing, renew_min_interval=5.0)
        self.clock.advance(5.1)
        self.assertTrue(self.api.token().token)

    def test_threads_that_meet_a_403_together_make_one_check_in(self) -> None:
        self.api.token()
        self.fake.block_visitor()
        gate = threading.Barrier(8)

        def call(_: int) -> str:
            gate.wait(5)
            return self.api.token().token

        with self.assertLogs("live_recorder", "INFO") as logged:
            with ThreadPoolExecutor(8) as pool:
                tokens = list(pool.map(call, range(8)))
        self.assertTrue(all(tokens))
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2, "the warm-up and ONE renewal for all eight threads")
        self.assertEqual(self.api.check_ins, 2)
        self.assertEqual(len([line for line in logged.output if self.LOG_LINE in line]), 1, "only the thread that checked in tells about it")

    def test_a_thread_that_finds_the_visitor_already_renewed_is_not_held_by_the_interval(self) -> None:
        # the 403 of thread "late" comes from the OLD session, but the renewal of the main thread is younger than the interval:
        # "late" must reuse that renewal instead of failing on the interval
        self.api.token()
        self.fake.block_visitor()
        started = threading.Event()
        release = threading.Event()
        real_send = self.api._send

        def slow_send(session, method, url, timeout, deadline, **kwargs):  # noqa: ANN001, ANN003
            response = real_send(session, method, url, timeout, deadline, **kwargs)
            if threading.current_thread().name == "late" and response.status_code == 403:
                started.set()
                release.wait(5)  # the answer has come; this thread has not asked for a renewal yet
            return response

        self.api._send = slow_send  # type: ignore[method-assign]
        result: list = []
        late = threading.Thread(target=lambda: result.append(self.api.token().token), name="late")
        late.start()
        self.assertTrue(started.wait(5))
        self.assertTrue(self.api.token().token)  # the main thread renews
        release.set()
        late.join(10)
        self.assertEqual(len(result), 1, "the late thread got its token")
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)

    def test_a_401_is_renewed_every_time_whatever_the_interval(self) -> None:
        self.api.alias_to_account("x")
        for expected in (2, 3):
            self.fake.invalidate_visitors()
            with self.assertLogs("live_recorder", "INFO") as logged:
                self.assertEqual(self.api.alias_to_account("old-name"), ACCOUNT)
            self.assertEqual(self.fake.hits(tf.CHECK_IN), expected, "no minimum interval for a 401")
            self.assertEqual(len([line for line in logged.output if "the visitor session was renewed (code 401)" in line]), 1)

    def test_a_403_that_follows_a_renewal_by_a_401_is_throttled(self) -> None:
        self.api.alias_to_account("x")
        self.fake.invalidate_visitors()
        self.api.alias_to_account("x")  # renewed by a 401 at the same moment
        self.fake.fail(tf.ALIAS, status=403)
        with self.assertRaises(TangoError):
            self.api.alias_to_account("x")
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)

    def test_the_deadline_is_checked_before_the_renewal_and_the_retry_of_a_403(self) -> None:
        factory = Factory(self.clock, 5.0)
        api = make_api(self.fake, factory=factory, clock=self.clock)
        self.addCleanup(api.close)
        api.token()  # a check-in and a call: 10 s of the fake clock
        self.fake.block_visitor()
        started = self.clock()
        hits = self.fake.hits(tf.TOKEN)
        with self.assertRaises(TangoBudgetError):
            api.token(deadline=started + 9.9)  # the call (403) takes 5 s, the renewal 5 s
        self.assertEqual(self.fake.hits(tf.TOKEN), hits + 1, "the retry was not sent")
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2, "the renewal was sent: it was still in time")


class ThreadSessionTests(ApiCase):
    def test_every_thread_has_its_own_session_with_the_visitor_cookies(self) -> None:
        factory = Factory()
        api = make_api(self.fake, factory=factory, clock=self.clock)
        self.addCleanup(api.close)
        gate = threading.Barrier(4)

        def call(_: int) -> int:
            api.alias_to_account("old-name")
            gate.wait(5)  # all four are inside at the same time: four threads, four sessions
            api.live_stream_id(ACCOUNT)
            return threading.get_ident()

        with ThreadPoolExecutor(4) as pool:
            idents = set(pool.map(call, range(4)))
        self.assertEqual(len(idents), 4)
        # one session of the check-in plus one per thread; no session is shared between threads
        self.assertEqual(len(factory.sessions), 5)
        self.assertTrue(all(session.cookies.get("Tango-VT") for session in factory.sessions), "every session carries the visitor cookie")
        self.assertEqual(len({id(session.cookies) for session in factory.sessions}), 5)
        self.assertEqual(len(set(factory.threads)), 4)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 1)
        self.assertEqual(self.fake.statuses(tf.STREAM_ID), {200: 4})

    def test_a_session_picks_up_the_new_cookies_after_a_renewal_made_by_another_thread(self) -> None:
        self.api.alias_to_account("x")
        self.fake.invalidate_visitors()
        with ThreadPoolExecutor(1) as pool:
            pool.submit(self.api.alias_to_account, "x").result(5)  # another thread renews
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)
        self.assertEqual(self.api.alias_to_account("old-name"), ACCOUNT)  # this thread: 401 -> sees the new generation -> no 3rd check-in
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2)

    def test_the_headers_of_a_browser_visitor(self) -> None:
        self.api.alias_to_account("x")
        gateway = self.fake.requests(tf.ALIAS)[0].headers
        self.assertTrue(gateway["user-agent"].startswith("Mozilla/5.0"))
        self.assertEqual(gateway["origin"], self.fake.web_url)
        self.assertEqual(gateway["referer"], self.fake.web_url + "/")

    def test_a_thread_can_release_its_own_session_and_gets_a_new_one_if_it_calls_again(self) -> None:
        factory = Factory()
        api = make_api(self.fake, factory=factory, clock=self.clock)
        self.addCleanup(api.close)
        closed: list[requests.Session] = []
        seen: dict[str, object] = {}

        def work() -> None:
            api.alias_to_account("old-name")
            session = api._local.session
            real_close = session.close
            session.close = lambda: (closed.append(session), real_close())  # type: ignore[method-assign]
            api.release_thread_session()
            seen["after"] = getattr(api._local, "session", None)
            seen["registered"] = session in api._sessions
            api.release_thread_session()  # nothing left to release: harmless
            api.alias_to_account("old-name")  # the same thread, later: a new session, seeded again, works
            seen["again"] = api._local.session is not session
            seen["session"] = session

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(10)
        self.assertEqual(closed, [seen["session"]], "the session of the thread was closed, once")
        self.assertIsNone(seen["after"])
        self.assertFalse(seen["registered"])
        self.assertTrue(seen["again"])
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 1, "no new check-in: the new session is seeded from the visitor cookies")
        api.release_thread_session()  # a thread that never called: harmless

    def test_one_thread_does_not_release_the_session_of_another(self) -> None:
        factory = Factory()
        api = make_api(self.fake, factory=factory, clock=self.clock)
        self.addCleanup(api.close)
        api.alias_to_account("old-name")
        mine = api._local.session
        thread = threading.Thread(target=lambda: (api.alias_to_account("old-name"), api.release_thread_session()))
        thread.start()
        thread.join(10)
        self.assertIs(api._local.session, mine)
        self.assertIn(mine, api._sessions)

    def test_close_is_harmless(self) -> None:
        self.api.alias_to_account("x")
        self.api.close()
        self.api.close()


class PollGapTests(ApiCase):
    def test_polls_follow_each_other_at_the_minimum_gap(self) -> None:
        for _ in range(5):
            self.api.live_stream_id(ACCOUNT)
        self.assertEqual(len(self.clock.sleeps), 4)
        for waited in self.clock.sleeps:
            self.assertAlmostEqual(waited, self.api.timing.poll_gap, places=6)

    def test_a_poll_after_a_pause_does_not_wait(self) -> None:
        self.api.live_stream_id(ACCOUNT)
        self.clock.advance(60)
        self.api.live_stream_id(ACCOUNT)
        self.assertEqual(self.clock.sleeps, [])

    def test_other_calls_are_not_paced(self) -> None:
        self.api.alias_to_account("old-name")
        self.api.profile(ACCOUNT)
        self.api.token()
        self.api.stream_page("x" * 22)
        self.api.alias_to_account("old-name")
        self.assertEqual(self.clock.sleeps, [])

    def test_threads_share_one_schedule(self) -> None:
        clock = SleepClock()
        clock.sleep = lambda seconds: clock.sleeps.append(seconds)  # the clock stands still: only the reserved waits are seen
        api = TangoApi(self.fake.gateway_url, self.fake.web_url, plain_session, TangoTiming(poll_gap=0.5), clock, clock.sleep)
        self.addCleanup(api.close)
        api.alias_to_account("x")  # check in first: the polls below only meet the gap
        gate = threading.Barrier(4)

        def poll(_: int) -> None:
            gate.wait(5)
            api.live_stream_id(ACCOUNT)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(poll, range(4)))
        for waited, expected in zip(sorted(clock.sleeps), [0.5, 1.0, 1.5], strict=True):
            self.assertAlmostEqual(waited, expected, places=6)

    def test_the_gap_is_read_when_it_is_needed(self) -> None:
        self.api.timing = replace(self.api.timing, poll_gap=3.0)
        self.api.live_stream_id(ACCOUNT)
        self.api.live_stream_id(ACCOUNT)
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertAlmostEqual(self.clock.sleeps[0], 3.0, places=6)


class AnswerTests(ApiCase):
    def test_alias_to_account(self) -> None:
        self.assertEqual(self.api.alias_to_account("demostreamer01"), ACCOUNT)
        self.assertEqual(self.api.alias_to_account("old-name"), ACCOUNT, "every alias of a streamer is the same account")
        self.assertIsNone(self.api.alias_to_account("nobody"), "an unknown name is an empty answer, not an error")
        self.assertEqual(self.fake.requests(tf.ALIAS)[0].query, {"alias": "demostreamer01"})

    def test_a_name_with_odd_characters_is_encoded(self) -> None:
        self.assertIsNone(self.api.alias_to_account("a b&c=d/é"))
        self.assertEqual(self.fake.requests(tf.ALIAS)[0].query, {"alias": "a b&c=d/é"})

    def test_live_stream_id(self) -> None:
        self.assertEqual(self.api.live_stream_id(ACCOUNT), self.fake.stream_id(ACCOUNT))
        self.assertIsNone(self.api.live_stream_id(OTHER), "a streamer that is not live (404) is None")
        self.fake.set_live(ACCOUNT, False)
        self.assertIsNone(self.api.live_stream_id(ACCOUNT))
        self.fake.set_live(ACCOUNT, True)
        self.assertEqual(self.api.live_stream_id(ACCOUNT), self.fake.stream_id(ACCOUNT))
        self.assertEqual(self.fake.watches(ACCOUNT), 0, "the poll does not join the broadcast as a viewer")

    def test_watch_of_a_live_broadcast(self) -> None:
        result = self.api.watch(self.fake.stream_id(ACCOUNT))
        self.assertEqual(
            result,
            WatchResult(
                "OK", self.fake.stream_id(ACCOUNT), "LIVING", "PUBLIC", ACCOUNT, result.thumbnail, self.fake.master_url(ACCOUNT),
                result.viewer_count,
            ),
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.thumbnail.startswith("http"))
        self.assertEqual(self.fake.watches(ACCOUNT), 1)
        record = self.fake.requests(tf.WATCH)[0]
        self.assertEqual((record.method, record.headers.get("content-length")), ("POST", "0"))

    def test_watch_of_a_private_broadcast_has_no_master_url(self) -> None:
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        result = self.api.watch(self.fake.stream_id(ACCOUNT))
        self.assertTrue(result.ok)
        self.assertEqual((result.kind, result.master_url), ("PRIVATE", ""))

    def test_watch_of_an_ended_or_unknown_broadcast_is_an_answer_not_an_error(self) -> None:
        old = self.fake.stream_id(ACCOUNT)
        self.fake.end_stream(ACCOUNT)
        ended = self.api.watch(old)
        self.assertEqual((ended.code, ended.ok, ended.account_id, ended.master_url), ("FAILED_TERMINATED", False, "", ""))
        unknown = self.api.watch("Z" * 22)
        self.assertEqual((unknown.code, unknown.ok), ("FAILED_EXPIRED", False))

    def test_profile(self) -> None:
        profile = self.api.profile(ACCOUNT)
        self.assertEqual(profile, TangoProfile(ACCOUNT, "Storm Tiger", ("demostreamer01", "old-name"), profile.picture_url, profile.thumbnail_url))
        self.assertEqual(profile.handle, "demostreamer01")
        self.assertTrue(profile.picture_url.startswith("http"))
        self.assertIsNone(self.api.profile(OTHER), "an unknown account is None")
        self.fake.add_streamer(OTHER, [], "", live=False)
        self.assertEqual(self.api.profile(OTHER).handle, "", "no alias: an empty handle")

    def test_token(self) -> None:
        token = self.api.token()
        self.assertIsInstance(token, TokenData)
        self.assertTrue(token.token)
        self.assertEqual(token.ttl_seconds, 10.0)
        self.assertTrue(token.username)
        self.assertEqual(self.fake.requests(tf.TOKEN)[0].headers.get("username"), token.username, "the player sends the analytics key too")
        self.assertEqual(self.fake.tokens_issued, 1)

    def test_stream_page_needs_no_check_in(self) -> None:
        page = self.api.stream_page(self.fake.stream_id(ACCOUNT))
        self.assertIn("Storm Tiger (@demostreamer01) is Live on Tango", page)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 0)
        self.assertEqual(self.fake.requests(tf.PAGE)[0].headers.get("accept-language"), "en")
        self.assertEqual(self.fake.watches(ACCOUNT), 0)

    def test_stream_page_of_a_missing_page_is_none(self) -> None:
        self.fake.fail(tf.PAGE, status=404)
        self.assertIsNone(self.api.stream_page("x" * 22))


class ErrorTests(ApiCase):
    def test_a_server_error_is_a_russian_transient_error(self) -> None:
        self.api.alias_to_account("x")
        self.fake.fail(tf.ALIAS, status=503)
        with self.assertRaises(TangoError) as caught:
            self.api.alias_to_account("x")
        self.assertEqual(caught.exception.status, 503)
        self.assertTrue(caught.exception.transient)
        self.assertIn("ошибкой 503", str(caught.exception))

    def test_the_http_statuses_get_their_own_texts(self) -> None:
        self.api.alias_to_account("x")
        for status, word, transient in ((403, "отказал в доступе (403)", False), (429, "частоту", True), (400, "кодом 400", False)):
            with self.subTest(status):
                self.fake.fail(tf.ALIAS, status=status)
                with self.assertRaises(TangoError) as caught:
                    self.api.alias_to_account("x")
                self.assertIn(word, str(caught.exception))
                self.assertEqual((caught.exception.status, caught.exception.transient), (status, transient))

    def test_the_403_text_does_not_guess_at_a_cause(self) -> None:
        self.api.alias_to_account("x")
        self.fake.fail(tf.ALIAS, status=403)
        with self.assertRaises(TangoError) as caught:
            self.api.alias_to_account("x")
        self.assertEqual(str(caught.exception), "Tango отказал в доступе (403)")

    def test_a_dropped_connection_is_a_network_error_without_status(self) -> None:
        self.api.alias_to_account("x")
        self.fake.fail(tf.ALIAS, drop=True)
        with self.assertRaises(TangoError) as caught:
            self.api.alias_to_account("x")
        self.assertIsNone(caught.exception.status)
        self.assertTrue(caught.exception.transient)
        self.assertIn("Не удалось связаться с Tango", str(caught.exception))

    def test_a_server_that_is_gone_is_a_network_error(self) -> None:
        self.api.alias_to_account("x")
        self.fake.stop()
        with self.assertRaises(TangoError) as caught:
            self.api.profile(ACCOUNT)
        self.assertIsNone(caught.exception.status)
        self.assertIn("Не удалось связаться с Tango", str(caught.exception))

    def test_a_timeout_is_an_error_that_names_the_time(self) -> None:
        class Slow(requests.Session):
            def request(self, *args, **kwargs):  # noqa: ANN002, ANN003
                raise requests.ReadTimeout("slow")

        api = TangoApi(self.fake.gateway_url, self.fake.web_url, Slow, TangoTiming(request_timeout=7), self.clock, self.clock.sleep)
        with self.assertRaises(TangoError) as caught:
            api.alias_to_account("x")
        self.assertIn("не ответил за 7 с", str(caught.exception))
        self.assertTrue(caught.exception.transient)

    def test_an_answer_that_is_not_json_is_an_error(self) -> None:
        class Garbage(requests.Session):
            def request(self, method, url, **kwargs):  # noqa: ANN001
                response = requests.Response()
                response.status_code = 200
                response._content = b"<html>maintenance</html>"
                return response

        api = TangoApi(self.fake.gateway_url, self.fake.web_url, Garbage, None, self.clock, self.clock.sleep)
        api._snapshot, api._generation = [], 1  # skip the check-in: only the answer of watch is under test
        with self.assertRaises(TangoError) as caught:
            api.watch("x" * 22)
        self.assertIn("непонятный ответ", str(caught.exception))
        with self.assertRaises(TangoError):
            api.alias_to_account("x")  # an HTML page is not an account id

    def test_a_watch_answer_without_details_is_read(self) -> None:
        class Failed(requests.Session):
            def request(self, method, url, **kwargs):  # noqa: ANN001
                response = requests.Response()
                response.status_code = 200
                response._content = b'{"code": "FAILED_TERMINATED"}'
                return response

        api = TangoApi(self.fake.gateway_url, self.fake.web_url, Failed, None, self.clock, self.clock.sleep)
        api._snapshot, api._generation = [], 1
        self.assertEqual(api.watch("x" * 22), WatchResult("FAILED_TERMINATED", "x" * 22))


class TimeoutAndDeadlineTests(ApiCase):
    def api_with(self, step: float = 0.0, timing: TangoTiming | None = None) -> tuple[TangoApi, Factory]:
        factory = Factory(self.clock, step)
        api = make_api(self.fake, factory=factory, clock=self.clock, timing=timing)
        self.addCleanup(api.close)
        return api, factory

    def test_the_default_timeouts(self) -> None:
        api, factory = self.api_with()
        api.alias_to_account("x")
        api.alias_to_account("x", timeout=api.timing.resolve_timeout)
        self.assertEqual([timeout for _, _, timeout in factory.log], [20.0, 20.0, 8.0], "check-in and a plain call 20 s, a resolve call 8 s")

    def test_the_timeout_is_cut_to_what_is_left_of_the_deadline(self) -> None:
        api, factory = self.api_with()
        api.alias_to_account("x")
        factory.log.clear()
        api.alias_to_account("x", timeout=8.0, deadline=self.clock() + 3.0)
        self.assertEqual([timeout for _, _, timeout in factory.log], [3.0])

    def test_a_passed_deadline_makes_no_request_at_all(self) -> None:
        api, _ = self.api_with()
        with self.assertRaises(TangoBudgetError) as caught:
            api.alias_to_account("x", deadline=self.clock() - 1)
        self.assertIsInstance(caught.exception, TangoError)
        self.assertEqual(self.fake.hits(), 0, "not even the check-in")
        api.alias_to_account("x")
        for call in (lambda: api.profile(ACCOUNT, deadline=0), lambda: api.watch("x" * 22, deadline=0), lambda: api.token(deadline=0),
                     lambda: api.stream_page("x" * 22, deadline=0), lambda: api.live_stream_id(ACCOUNT, deadline=0)):
            before = self.fake.hits()
            with self.assertRaises(TangoBudgetError):
                call()
            self.assertEqual(self.fake.hits(), before)

    def test_the_deadline_is_checked_before_the_check_in_and_before_the_retry(self) -> None:
        api, factory = self.api_with(step=5.0)
        api.alias_to_account("x")  # a check-in and a call: 10 s of the fake clock
        self.fake.invalidate_visitors()
        started = self.clock()
        hits = self.fake.hits(tf.ALIAS)
        # the call (401) takes 5 s, the renewal 5 s: at the retry the 9.9 s are gone
        with self.assertRaises(TangoBudgetError):
            api.alias_to_account("x", deadline=started + 9.9)
        self.assertEqual(self.fake.hits(tf.ALIAS), hits + 1, "the retry was not sent")
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 2, "the renewal was sent: it was still in time")

    def test_the_deadline_that_ends_during_the_first_request_stops_the_next_one(self) -> None:
        api, _ = self.api_with(step=6.0)
        started = self.clock()
        with self.assertRaises(TangoBudgetError):
            api.alias_to_account("x", deadline=started + 5.0)  # the check-in takes 6 s: the call itself is not made
        self.assertEqual(self.fake.hits(tf.ALIAS), 0)
        self.assertEqual(self.fake.hits(tf.CHECK_IN), 1)

    def test_a_waiting_thread_gives_up_at_the_deadline_instead_of_hanging(self) -> None:
        api, _ = self.api_with()
        self.assertTrue(api._check_in_lock.acquire(timeout=1))  # somebody else is checking in (and never finishes)
        self.addCleanup(api._check_in_lock.release)

        def attempt() -> BaseException | None:
            try:
                api.alias_to_account("x", timeout=0.2)
            except TangoError as exc:
                return exc
            return None

        with ThreadPoolExecutor(1) as pool:
            error = pool.submit(attempt).result(5)
        self.assertIsInstance(error, TangoError)
        self.assertIn("идёт вход", str(error))


if __name__ == "__main__":
    unittest.main()
