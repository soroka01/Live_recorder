"""TangoResolver (live_recorder/streaming/tango/resolve.py) and RoomResolver (live_recorder/resolver.py): from what a user types to a
room. TangoResolver runs against the fake Tango server (a profile name, a stream link, an ended stream link, an account id, the
fallbacks, the time budget), RoomResolver also against stub site resolvers (Bigo never touches the network, the cap of ten Tango
inputs, the deadline of the whole add). No real network."""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

h.build_sandbox()

import tango_fake as tf  # noqa: E402
from tango_support import Factory, SleepClock, fast_fake, make_api  # noqa: E402

from live_recorder.i18n import tr  # noqa: E402
from live_recorder.resolver import (  # noqa: E402
    BIGO_NAME_LIMIT, NOT_IN_TIME, DisabledSiteResolver, ResolveError, ResolvedRoom, ResolverTiming, ResolveTimeout, RoomResolver,
)
from live_recorder.rooms import Candidate, Room, parse_input  # noqa: E402
from live_recorder.sites import SITE_BIGO, SITE_TANGO, TANGO_NAME_LIMIT  # noqa: E402
from live_recorder.streaming.tango.resolve import ENDED_STREAM, TangoResolver, page_handle  # noqa: E402

ACCOUNT = "DemoAccount01XXXXXXXXX"
OTHER = "B" * 22
THIRD = "C" * 22
ROOM_ID = "tango-" + ACCOUNT


def handle_of(text: str) -> Candidate:
    return parse_input(text)


class ResolveCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = fast_fake()
        self.addCleanup(self.fake.stop)
        self.fake.add_streamer(ACCOUNT, ["demostreamer01", "old-name"], "Storm Tiger")
        self.clock = SleepClock()
        self.factory = Factory(self.clock, 0.0)
        self.api = make_api(self.fake, factory=self.factory, clock=self.clock)
        self.addCleanup(self.api.close)
        self.resolver = TangoResolver(self.api)

    def stream_candidate(self, account: str = ACCOUNT) -> Candidate:
        return parse_input(f"https://www.tango.me/stream/{self.fake.stream_id(account)}")


class HandleTests(ResolveCase):
    def test_a_profile_name_gives_the_room_and_keeps_the_name_that_was_typed(self) -> None:
        found = self.resolver.resolve(handle_of("tango:old-name"))
        self.assertEqual(found, ResolvedRoom(ROOM_ID, "Storm Tiger", "old-name", SITE_TANGO))
        again = self.resolver.resolve(handle_of("https://www.tango.me/demostreamer01"))
        self.assertEqual((again.room_id, again.handle), (ROOM_ID, "demostreamer01"))

    def test_a_streamer_that_is_not_live_is_resolved_as_well(self) -> None:
        self.fake.set_live(ACCOUNT, False)
        self.assertEqual(self.resolver.resolve(handle_of("tango:old-name")).room_id, ROOM_ID)
        self.assertEqual(self.fake.watches(ACCOUNT), 0, "a viewer is not joined to resolve a name")

    def test_the_calls_are_the_alias_and_the_profile_only(self) -> None:
        self.resolver.resolve(handle_of("tango:old-name"))
        self.assertEqual(
            (self.fake.hits(tf.CHECK_IN), self.fake.hits(tf.ALIAS), self.fake.hits(tf.PROFILE), self.fake.hits(tf.WATCH), self.fake.hits(tf.PAGE)),
            (1, 1, 1, 0, 0),
        )

    def test_the_name_is_cleaned_and_cut(self) -> None:
        for shown, expected in (
            ("Storm Tiger \U0001F42F\U0001F1FA\U0001F1E6", "Storm Tiger"),
            ("  Анна   ❤️  Иванова ", "Анна Иванова"),
            ("N" * 50, "N" * TANGO_NAME_LIMIT),
            ("\U0001F42F\U0001F42F", "old-name"),  # nothing is left of it: the handle
        ):
            with self.subTest(shown):
                self.fake.update_streamer(ACCOUNT, name=shown)
                self.assertEqual(self.resolver.resolve(handle_of("tango:old-name")).name, expected)

    def test_without_a_name_the_handle_and_then_tango_name_the_room(self) -> None:
        self.fake.update_streamer(ACCOUNT, name="")
        self.assertEqual(self.resolver.resolve(handle_of("tango:old-name")).name, "old-name")
        self.fake.add_streamer(OTHER, [], "", live=False)
        self.assertEqual(self.resolver.resolve(handle_of(f"tango-{OTHER}")).name, "tango")
        self.assertEqual(self.resolver.resolve(handle_of(f"tango-{OTHER}")).handle, "")

    def test_a_long_handle_gives_a_name_within_the_limit(self) -> None:
        long = "h" * 50
        self.fake.update_streamer(ACCOUNT, name="", aliases=[long])
        found = self.resolver.resolve(handle_of(f"tango:{long}"))
        self.assertEqual((found.name, found.handle), ("h" * TANGO_NAME_LIMIT, long))

    def test_a_profile_that_fails_still_gives_a_room(self) -> None:
        self.fake.fail(tf.PROFILE, status=503)
        found = self.resolver.resolve(handle_of("tango:old-name"))
        self.assertEqual(found, ResolvedRoom(ROOM_ID, "old-name", "old-name"))

    def test_the_case_of_a_name_is_tried_as_typed_and_then_in_lower_case(self) -> None:
        self.assertEqual(self.resolver.resolve(handle_of("tango:DemoStreamer01")).handle, "demostreamer01")
        self.assertEqual(self.fake.hits(tf.ALIAS), 2)
        self.fake.reset_stats()
        self.fake.update_streamer(ACCOUNT, aliases=["MixedCase"])
        self.assertEqual(self.resolver.resolve(handle_of("tango:MixedCase")).handle, "MixedCase")
        self.assertEqual(self.fake.hits(tf.ALIAS), 1, "a name that resolves as typed is not asked twice")

    def test_a_name_that_does_not_exist(self) -> None:
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(handle_of("tango:nobody-here"))
        self.assertEqual(str(caught.exception), "Такого имени в Tango нет: «nobody-here»")
        self.assertEqual(self.fake.hits(tf.PROFILE), 0)

    def test_an_account_id_typed_after_tango_colon_is_found_by_its_profile(self) -> None:
        found = self.resolver.resolve(handle_of(f"tango:{ACCOUNT}"))
        self.assertEqual((found.room_id, found.handle, found.name), (ROOM_ID, "demostreamer01", "Storm Tiger"))
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(handle_of(f"tango:{THIRD}"))
        self.assertIn("Такого имени в Tango нет", str(caught.exception))

    def test_an_account_id(self) -> None:
        found = self.resolver.resolve(handle_of(ROOM_ID))
        self.assertEqual(found, ResolvedRoom(ROOM_ID, "Storm Tiger", "demostreamer01", SITE_TANGO))
        self.assertEqual(self.fake.hits(tf.ALIAS), 0)

    def test_an_account_that_tango_does_not_know(self) -> None:
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(handle_of(f"tango-{THIRD}"))
        self.assertEqual(str(caught.exception), "Стримера с таким идентификатором в Tango нет")

    def test_tango_down_is_said_as_such(self) -> None:
        self.fake.fail(tf.ALIAS, status=503)
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(handle_of("tango:old-name"))
        self.assertIn("Tango ответил ошибкой 503", str(caught.exception))
        self.fake.stop()
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(handle_of("tango:old-name"))
        self.assertIn("Не удалось связаться с Tango", str(caught.exception))

    def test_a_site_that_is_not_tango_is_refused(self) -> None:
        with self.assertRaises(ResolveError):
            self.resolver.resolve(parse_input("demo03"))


class StreamLinkTests(ResolveCase):
    def test_the_page_names_the_streamer_without_joining_the_broadcast(self) -> None:
        found = self.resolver.resolve(self.stream_candidate())
        self.assertEqual(found, ResolvedRoom(ROOM_ID, "Storm Tiger", "demostreamer01", SITE_TANGO), "aliases[0] is the handle")
        self.assertEqual((self.fake.hits(tf.PAGE), self.fake.hits(tf.WATCH), self.fake.hits(tf.ALIAS), self.fake.hits(tf.PROFILE)), (1, 0, 1, 1))
        self.assertEqual(self.fake.watches(ACCOUNT), 0)

    def test_the_handle_is_the_first_alias_of_the_profile_not_a_later_one(self) -> None:
        self.fake.update_streamer(ACCOUNT, aliases=["first-one", "second-one", "third-one"])
        self.assertEqual(self.resolver.resolve(self.stream_candidate()).handle, "first-one")

    def test_when_the_page_does_not_help_watch_names_the_account(self) -> None:
        self.fake.fail(tf.PAGE, status=404)
        found = self.resolver.resolve(self.stream_candidate())
        self.assertEqual((found.room_id, found.name, found.handle), (ROOM_ID, "Storm Tiger", "demostreamer01"))
        self.assertEqual((self.fake.hits(tf.WATCH), self.fake.watches(ACCOUNT)), (1, 1), "one brief viewer join, once")

    def test_when_the_name_of_the_page_does_not_convert_watch_names_the_account(self) -> None:
        self.fake.fail(tf.ALIAS, status=404, count=1)
        found = self.resolver.resolve(self.stream_candidate())
        self.assertEqual(found.room_id, ROOM_ID)
        self.assertEqual(self.fake.hits(tf.WATCH), 1)

    def test_when_the_profile_fails_the_handle_of_the_page_is_used(self) -> None:
        self.fake.fail(tf.PROFILE, status=500)
        found = self.resolver.resolve(self.stream_candidate())
        self.assertEqual((found.room_id, found.name, found.handle), (ROOM_ID, "demostreamer01", "demostreamer01"))

    def test_page_handle_reads_only_the_title_of_a_live_broadcast(self) -> None:
        self.assertEqual(page_handle("<title>Tango - Live Video Chat</title>"), "")
        self.assertEqual(page_handle('<meta content="Анна &amp; Co (@anna.co) is Live on Tango" property="og:title">'), "anna.co")
        self.assertEqual(page_handle('<meta property="og:title" content="Tango - Live Video Chat">'), "")
        self.assertEqual(page_handle(""), "")

    def test_the_link_of_an_ended_broadcast_cannot_be_resolved(self) -> None:
        old = self.stream_candidate()
        self.fake.end_stream(ACCOUNT)
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(old)
        self.assertNotIsInstance(caught.exception, ResolveTimeout)
        self.assertEqual(str(caught.exception), tr(ENDED_STREAM))
        self.assertEqual(
            tr(ENDED_STREAM),
            "Эфир по этой ссылке уже закончился, а стримера определить не удалось. Вставьте ссылку на профиль (tango.me/имя) или tango:имя",
        )
        self.assertEqual((self.fake.hits(tf.PAGE), self.fake.hits(tf.WATCH), self.fake.hits(tf.PROFILE)), (1, 1, 0))

    def test_a_link_to_a_broadcast_that_never_existed_says_the_same(self) -> None:
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(parse_input(f"https://www.tango.me/stream/{THIRD}"))
        self.assertEqual(str(caught.exception), tr(ENDED_STREAM))

    def test_tango_that_cannot_be_asked_is_not_reported_as_an_ended_broadcast(self) -> None:
        old = self.stream_candidate()
        self.fake.end_stream(ACCOUNT)
        self.fake.fail(tf.WATCH, status=503)  # the generic page came, the check of the broadcast did not
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(old)
        self.assertIn("503", str(caught.exception))
        self.assertNotEqual(str(caught.exception), tr(ENDED_STREAM))

    def test_a_page_that_cannot_be_loaded_falls_back_to_watch(self) -> None:
        self.fake.fail(tf.PAGE, status=503)
        self.assertEqual(self.resolver.resolve(self.stream_candidate()).room_id, ROOM_ID)

    def test_page_and_watch_both_down_is_a_network_error(self) -> None:
        self.fake.fail((tf.PAGE, tf.WATCH), status=503)
        with self.assertRaises(ResolveError) as caught:
            self.resolver.resolve(self.stream_candidate())
        self.assertIn("503", str(caught.exception))

    def test_a_private_broadcast_is_resolved_like_any_other(self) -> None:
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        self.fake.fail(tf.PAGE, status=404)
        self.assertEqual(self.resolver.resolve(self.stream_candidate()).room_id, ROOM_ID, "watch answers OK with the account id")


class TimeBudgetTests(ResolveCase):
    def test_every_call_of_a_resolve_has_the_short_timeout(self) -> None:
        self.fake.fail(tf.PAGE, status=404)
        self.resolver.resolve(self.stream_candidate())  # page, check-in, watch, alias?, profile: a mix of the calls
        self.assertGreaterEqual(len(self.factory.log), 4)
        self.assertEqual({timeout for _, _, timeout in self.factory.log}, {8.0})

    def test_a_passed_deadline_stops_before_the_first_call(self) -> None:
        with self.assertRaises(ResolveTimeout):
            self.resolver.resolve(handle_of("tango:old-name"), deadline=self.clock() - 1)
        self.assertEqual(self.fake.hits(), 0)

    def test_the_deadline_is_checked_before_every_call_of_one_stream_resolve(self) -> None:
        self.factory.step = 4.0  # every request takes 4 s
        self.fake.fail(tf.PAGE, status=404)
        for budget, calls in ((3.0, 1), (7.0, 2), (11.0, 3)):
            with self.subTest(budget):
                self.fake.reset_stats()
                self.api.close()
                self.api = make_api(self.fake, factory=self.factory, clock=self.clock)  # a new process: checks in again
                self.resolver = TangoResolver(self.api)
                with self.assertRaises(ResolveTimeout):
                    self.resolver.resolve(self.stream_candidate(), deadline=self.clock() + budget)
                self.assertEqual(self.fake.hits(), calls, f"the {calls + 1}th request was not sent after {budget} s")

    def test_a_resolve_that_finishes_in_time_is_not_cut(self) -> None:
        self.factory.step = 1.0
        found = self.resolver.resolve(self.stream_candidate(), deadline=self.clock() + 30)
        self.assertEqual(found.room_id, ROOM_ID)


class RoomResolverCase(unittest.TestCase):
    """RoomResolver with a stub site resolver that counts what it is asked."""

    def setUp(self) -> None:
        self.clock = SleepClock()
        self.asked: list[tuple[Candidate, float | None]] = []
        self.cost = 0.0
        self.fail: dict[str, Exception] = {}
        outer = self

        class Stub:
            def release_thread(self) -> None:
                pass

            def resolve(self, candidate: Candidate, deadline: float | None = None) -> ResolvedRoom:
                outer.asked.append((candidate, deadline))
                outer.clock.advance(outer.cost)
                error = outer.fail.get(candidate.value)
                if error is not None:
                    raise error
                account = candidate.value if candidate.kind == "account" else (candidate.value + "x" * 22)[:22]
                return ResolvedRoom("tango-" + account, f"Name {candidate.value}", f"h-{candidate.value}")

        self.resolver = RoomResolver({SITE_TANGO: Stub()}, ResolverTiming(), self.clock)


class RoomResolverTests(RoomResolverCase):
    def test_a_bigo_id_never_asks_a_site_and_keeps_todays_rules(self) -> None:
        room = self.resolver.resolve_one("demo03", "  My    name ")
        self.assertEqual((room, room.site_name), (Room("demo03", "My name"), SITE_BIGO))
        self.assertEqual(self.resolver.resolve_one("https://www.bigo.tv/demo02", "").room_id, "demo02")
        long = "n" * 100
        self.assertEqual(self.resolver.resolve_one("demo03", long).name, " ".join(long.split())[:BIGO_NAME_LIMIT])
        self.assertEqual(self.asked, [])

    def test_without_any_resolver_bigo_is_as_before_and_tango_is_not_connected(self) -> None:
        bare = RoomResolver()
        self.assertEqual(bare.resolve_one("demo03", "x"), Room("demo03", "x"))
        with self.assertRaises(ResolveError) as caught:
            bare.resolve_one("tango:someone", "")
        self.assertEqual(str(caught.exception), "Tango не подключён")
        rooms, problems = bare.resolve_many(["demo03", "tango:someone"])
        self.assertEqual(([room.room_id for room in rooms], problems), (["demo03"], ["tango:someone: Tango не подключён"]))

    def test_a_wrong_input_is_a_value_error_with_the_old_text(self) -> None:
        with self.assertRaises(ValueError) as caught:
            self.resolver.resolve_one("https://example.com/x", "")
        self.assertEqual(str(caught.exception), "Нужна ссылка на bigo.tv")
        with self.assertRaises(ValueError):
            self.resolver.resolve_one("https://www.tango.me/live", "")
        self.assertEqual(self.asked, [])

    def test_a_tango_input_becomes_a_room_of_the_site_with_the_found_name(self) -> None:
        room = self.resolver.resolve_one("tango:annie", "")
        self.assertEqual((room.room_id[:6], room.site_name, room.name, room.handle), ("tango-", SITE_TANGO, "Name annie", "h-annie"))
        self.assertEqual(room.site, SITE_TANGO)
        self.assertEqual(len(self.asked), 1)

    def test_the_users_own_name_wins_and_is_cut_to_the_limit_for_tango(self) -> None:
        self.assertEqual(self.resolver.resolve_one("tango:annie", "  Моя   Анна ").name, "Моя Анна")
        long = self.resolver.resolve_one("tango:annie", "L" * 80)
        self.assertEqual(long.name, "L" * TANGO_NAME_LIMIT)
        self.assertEqual(self.resolver.resolve_one("demo03", "L" * 80).name, "L" * BIGO_NAME_LIMIT)

    def test_to_room_of_a_resolved_room(self) -> None:
        resolved = ResolvedRoom(ROOM_ID, "Found", "handle")
        self.assertEqual(resolved.to_room(), Room(ROOM_ID, "Found", site=SITE_TANGO, handle="handle"))
        self.assertEqual(resolved.to_room("Mine").name, "Mine")
        self.assertEqual(resolved.to_room("   ").name, "Found")

    def test_an_account_id_is_a_room_at_once_without_the_network(self) -> None:
        room = self.resolver.resolve_one(ROOM_ID, "Anna")
        self.assertEqual((room.room_id, room.name, room.site_name, room.handle), (ROOM_ID, "Anna", SITE_TANGO, ""))
        self.assertEqual(self.asked, [])

    def test_needs_network(self) -> None:
        cases = {
            "demo03": False, "https://www.bigo.tv/demo03": False, ROOM_ID: False, "": False, "https://example.com/x": False,
            "tango:annie": True, "https://www.tango.me/annie": True, "https://www.tango.me/stream/" + ACCOUNT: True,
            "demo03\ntango:annie": True, "demo03, demo02": False, f"demo03 {ROOM_ID}": False, "https://www.tango.me/live": False,
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(self.resolver.needs_network(text), expected)
        self.assertEqual(self.asked, [])

    def test_the_deadline_goes_to_the_site_resolver_in_one_piece(self) -> None:
        self.clock.advance(5)
        self.resolver.resolve_one("tango:annie", "")
        self.assertEqual(self.asked[0][1], 1005.0 + 40.0)


class ResolveManyTests(RoomResolverCase):
    def test_a_mixed_list_in_the_order_typed_with_the_problems_listed(self) -> None:
        rooms, problems = self.resolver.resolve_many(["demo03", "tango:annie", "demo02", "https://example.com/x", "tango:bob", ROOM_ID])
        self.assertEqual([room.room_id for room in rooms][:3], ["demo03", rooms[1].room_id, "demo02"])
        self.assertEqual([room.site_name for room in rooms], [SITE_BIGO, SITE_TANGO, SITE_BIGO, SITE_TANGO, SITE_TANGO])
        self.assertEqual(rooms[1].name, "Name annie")
        self.assertEqual(problems, ["https://example.com/x: Нужна ссылка на bigo.tv"])
        self.assertEqual([candidate.value for candidate, _ in self.asked], ["annie", "bob"], "Bigo and the account id were not asked")

    def test_bigo_names_stay_empty_as_in_todays_add_of_several(self) -> None:
        rooms, problems = self.resolver.resolve_many(["demo03", "demo02"])
        self.assertEqual((rooms, problems), ([Room("demo03", ""), Room("demo02", "")], []))

    def test_the_same_input_is_asked_once_and_equal_rooms_are_one(self) -> None:
        rooms, problems = self.resolver.resolve_many(["tango:annie", "https://www.tango.me/annie", "tango:Annie", f"{ROOM_ID}", f"{ROOM_ID}"])
        self.assertEqual(len(self.asked), 1, "the same name in three forms is one question")
        self.assertEqual(len(rooms), 2)
        self.assertEqual(problems, [])

    def test_blank_tokens_are_skipped(self) -> None:
        self.assertEqual(self.resolver.resolve_many(["", "  ", "demo03"]), ([Room("demo03", "")], []))

    def test_a_site_error_is_the_problem_of_that_input_only(self) -> None:
        self.fail["bob"] = ResolveError("Такого имени в Tango нет: «bob»")
        rooms, problems = self.resolver.resolve_many(["tango:annie", "tango:bob", "tango:cora"])
        self.assertEqual(len(rooms), 2)
        self.assertEqual(problems, ["tango:bob: Такого имени в Tango нет: «bob»"])

    def test_at_most_ten_tango_inputs_per_call_the_rest_must_be_repeated(self) -> None:
        tokens = [f"tango:s{number:02d}" for number in range(13)] + ["demo03"]
        rooms, problems = self.resolver.resolve_many(tokens)
        self.assertEqual(len(self.asked), 10)
        self.assertEqual(len(rooms), 11, "ten from Tango and the Bigo id, which is not counted")
        self.assertEqual([problem.split(":")[0] + ":" + problem.split(":")[1] for problem in problems], ["tango:s10", "tango:s11", "tango:s12"])
        self.assertTrue(all(tr(NOT_IN_TIME) in problem and "не больше 10" in problem for problem in problems))

    def test_the_cap_is_read_when_needed(self) -> None:
        self.resolver.timing = ResolverTiming(tango_at_once=2)
        rooms, problems = self.resolver.resolve_many(["tango:a1", "tango:a2", "tango:a3"])
        self.assertEqual((len(rooms), len(problems)), (2, 1))

    def test_the_deadline_of_the_whole_add_leaves_the_rest_for_a_repeat(self) -> None:
        self.cost = 15.0  # every Tango input takes 15 s
        rooms, problems = self.resolver.resolve_many([f"tango:s{number}" for number in range(6)])
        # started at 0, 15, 30 (< 40); at 45 the time is over
        self.assertEqual(len(self.asked), 3)
        self.assertEqual(len(rooms), 3)
        self.assertEqual(problems, [f"tango:s{number}: {tr(NOT_IN_TIME)}" for number in (3, 4, 5)])
        self.assertEqual({deadline for _, deadline in self.asked}, {1040.0}, "ONE deadline for the whole add")

    def test_the_deadline_is_checked_before_a_candidate_not_after_the_list(self) -> None:
        self.cost = 40.0
        rooms, problems = self.resolver.resolve_many(["tango:one", "demo03", "tango:two"])
        self.assertEqual([room.room_id for room in rooms][-1], "demo03", "a Bigo id needs no time and is added")
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(problems, [f"tango:two: {tr(NOT_IN_TIME)}"])

    def test_a_site_resolver_that_runs_out_of_time_is_reported_as_not_in_time(self) -> None:
        self.fail["slow"] = ResolveTimeout("Не успели: время на обращение к Tango вышло")
        rooms, problems = self.resolver.resolve_many(["tango:slow", "tango:ok"])
        self.assertEqual((len(rooms), problems), (1, [f"tango:slow: {tr(NOT_IN_TIME)}"]))

    def test_a_single_add_has_the_same_deadline_and_reports_its_error(self) -> None:
        self.fail["slow"] = ResolveTimeout("Не успели: время на обращение к Tango вышло")
        with self.assertRaises(ResolveTimeout):
            self.resolver.resolve_one("tango:slow", "")


class RealResolverFlowTests(ResolveCase):
    """RoomResolver with the real TangoResolver against the fake server."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.add_streamer(OTHER, ["other-one"], "Other \U0001F42F", live=False)
        self.rooms = RoomResolver({SITE_TANGO: self.resolver}, ResolverTiming(), self.clock)

    def test_a_single_stream_link_a_profile_link_and_a_prefixed_name(self) -> None:
        by_stream = self.rooms.resolve_one(f"https://www.tango.me/stream/{self.fake.stream_id(ACCOUNT)}", "")
        by_profile = self.rooms.resolve_one("https://www.tango.me/demostreamer01", "")
        by_name = self.rooms.resolve_one("tango:old-name", "")
        self.assertEqual(by_stream.room_id, ROOM_ID)
        self.assertEqual(by_profile, Room(ROOM_ID, "Storm Tiger", site=SITE_TANGO, handle="demostreamer01"))
        self.assertEqual(by_name, Room(ROOM_ID, "Storm Tiger", site=SITE_TANGO, handle="old-name"))
        self.assertEqual(by_stream.key, "tango-demoaccount01xxxxxxxxx")

    def test_the_lookup_thread_frees_the_session_it_made_through_the_resolver_chain(self) -> None:
        closed: list[object] = []
        seen: list[object] = []

        def lookup() -> None:
            self.rooms.resolve_one("tango:old-name", "")
            session = self.api._local.session
            seen.append(session)
            real_close = session.close
            session.close = lambda: (closed.append(session), real_close())  # type: ignore[method-assign]
            self.rooms.release_thread()
            seen.append(getattr(self.api._local, "session", "gone"))

        thread = threading.Thread(target=lookup)
        thread.start()
        thread.join(10)
        self.assertEqual(closed, seen[:1])
        self.assertIsNone(seen[1])
        RoomResolver().release_thread()  # no sites: nothing to do
        DisabledSiteResolver("off").release_thread()

    def test_a_list_with_a_dead_stream_link_and_a_wrong_name(self) -> None:
        old = f"https://www.tango.me/stream/{self.fake.stream_id(OTHER) or 'D' * 22}"
        rooms, problems = self.rooms.resolve_many(["tango:other-one", "demo03", old, "tango:nobody", "https://www.tango.me/demostreamer01"])
        self.assertEqual([room.room_id for room in rooms], ["tango-" + OTHER, "demo03", ROOM_ID])
        self.assertEqual(rooms[0].name, "Other", "the emoji of the name is dropped")
        self.assertEqual(len(problems), 2)
        self.assertTrue(problems[0].endswith(tr(ENDED_STREAM)))
        self.assertEqual(problems[1], "tango:nobody: Такого имени в Tango нет: «nobody»")

    def test_the_whole_add_stops_at_the_deadline_with_the_real_client(self) -> None:
        self.factory.step = 12.0  # every request takes 12 s of the clock
        self.fake.add_streamer(THIRD, ["third-one"], "Third")
        rooms, problems = self.rooms.resolve_many(["tango:old-name", "tango:other-one", "tango:third-one"])
        # old-name: check-in (12) + alias (24) + profile (36): in time; the next one starts at 36 and is cut by the deadline of 40
        self.assertEqual([room.room_id for room in rooms], [ROOM_ID])
        self.assertEqual(len(problems), 2)
        self.assertTrue(all(tr(NOT_IN_TIME) in problem for problem in problems), problems)
        self.assertLessEqual(self.fake.hits(), 5, "no request was started after the time was over")


if __name__ == "__main__":
    unittest.main()
