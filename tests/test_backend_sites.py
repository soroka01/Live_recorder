"""What the Backend does with a second site (Tango): adding rooms through a resolver (a stub, no network), the settings section
`tango`, the Referer of the pictures, the wording about the site, and the import of Tango folders. Bigo input behaves as before."""
from __future__ import annotations

import dataclasses
import json
import shutil
import sys
import tempfile
import threading
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

h.build_sandbox()
from live_recorder import backend as backend_module, covers as covers_module  # noqa: E402
from live_recorder.backend import ActionError  # noqa: E402
from live_recorder.core.settings import AppSettings, TangoSettings  # noqa: E402
from live_recorder.live_view import LiveViewError  # noqa: E402
from live_recorder.i18n import tr  # noqa: E402
from live_recorder.resolver import NOT_IN_TIME, ResolveError, ResolvedRoom, ResolverTiming, ResolveTimeout, RoomResolver  # noqa: E402
from live_recorder.rooms import Candidate, Room, RoomStore  # noqa: E402
from live_recorder.sites import SITE_TANGO, TANGO_NAME_LIMIT  # noqa: E402
from live_recorder.streaming.probe import ProbeResult  # noqa: E402

ACCOUNT = "DemoAccount01XXXXXXXXX"
OTHER = "B" * 22


def account(letter: str) -> str:
    return letter * 22


def found(letter: str, name: str = "", handle: str = "") -> ResolvedRoom:
    return ResolvedRoom("tango-" + account(letter), name or f"Streamer {letter}", handle or f"handle-{letter}")


class StubSite:
    """A `SiteResolver` with canned answers (by the value of the candidate, lower case). `gate` holds every call until it is set;
    `on_call` runs inside a call (a test moves a clock with it)."""

    def __init__(self) -> None:
        self.answers: dict[str, ResolvedRoom | Exception] = {}
        self.gate: threading.Event | None = None
        self.on_call = None
        self.calls: list[tuple[str, str]] = []
        self.inside = 0
        self._lock = threading.Lock()

    def release_thread(self) -> None:
        pass

    def resolve(self, candidate: Candidate, deadline: float | None = None) -> ResolvedRoom:
        with self._lock:
            self.calls.append((candidate.kind, candidate.value))
            self.inside += 1
        try:
            if self.gate is not None:
                self.gate.wait(15)
            if self.on_call is not None:
                self.on_call(candidate)
            answer = self.answers.get(candidate.value.lower())
            if isinstance(answer, Exception):
                raise answer
            if answer is None:
                raise ResolveError(f"Такого имени в Tango нет: «{candidate.value}»")
            return answer
        finally:
            with self._lock:
                self.inside -= 1


class BackendCase(unittest.TestCase):
    def setUp(self) -> None:
        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        self.store = RoomStore(base / "rooms.json")
        self.site = StubSite()
        self.application = h.application(self.store, self.paths)
        self.backend = self.application.make_backend(resolver=RoomResolver({SITE_TANGO: self.site}))
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(h.stop_monitor, self.application.monitor)

    def keys(self) -> list[str]:
        return [room.key for room in self.store.snapshot()]

    def failure(self, text: str, name: str = "") -> ActionError:
        with self.assertRaises(ActionError) as caught:
            self.backend.add_room(text, name)
        return caught.exception


class SingleAddTests(BackendCase):
    def test_a_bigo_input_is_added_as_before(self) -> None:
        self.assertEqual(self.backend.add_room("https://www.bigo.tv/demo03", "  Bravo   Ivanova "), "Добавлено: Bravo Ivanova demo03")
        self.assertEqual(self.site.calls, [])
        room = self.store.snapshot()[0]
        self.assertEqual((room.room_id, room.name, room.site, room.handle), ("demo03", "Bravo Ivanova", "", ""))
        self.assertTrue(self.paths.room_dir(room).is_dir())
        self.assertIn("demo03", self.application.monitor.runtimes)

    def test_a_long_bigo_name_is_still_cut_at_sixty(self) -> None:
        self.backend.add_room("demo03", "N" * 80)
        self.assertEqual(self.store.snapshot()[0].name, "N" * 60)

    def test_bad_bigo_input_gives_the_old_messages_and_status(self) -> None:
        for text, message in (("", "Некорректный BIGO ID"), ("https://example.com/x", "Нужна ссылка на bigo.tv"), ("bad!id", "Некорректный BIGO ID")):
            with self.subTest(text):
                error = self.failure(text)
                self.assertEqual((str(error), error.status), (message, HTTPStatus.BAD_REQUEST))
        self.assertEqual(self.keys(), [])

    def test_a_tango_name_is_resolved_and_the_room_remembers_site_and_handle(self) -> None:
        self.site.answers["stormtiger"] = ResolvedRoom("tango-" + ACCOUNT, "Storm Tiger", "stormtiger")
        self.assertEqual(self.backend.add_room("https://www.tango.me/stormtiger", ""), f"Добавлено: Storm Tiger tango-{ACCOUNT}")
        room = self.store.snapshot()[0]
        self.assertEqual((room.room_id, room.site, room.handle, room.name), (f"tango-{ACCOUNT}", SITE_TANGO, "stormtiger", "Storm Tiger"))
        self.assertTrue(self.paths.room_dir(room).is_dir())
        self.assertIn(room.key, self.application.monitor.runtimes)
        saved = json.loads(self.store.path.read_text(encoding="utf-8"))
        self.assertEqual(saved, [{"id": f"tango-{ACCOUNT}", "name": "Storm Tiger", "site": "tango", "handle": "stormtiger"}])

    def test_a_name_typed_by_the_user_wins_and_is_cut_to_the_tango_limit(self) -> None:
        self.site.answers["stormtiger"] = ResolvedRoom("tango-" + ACCOUNT, "Storm Tiger", "stormtiger")
        self.backend.add_room("tango:stormtiger", "  " + "N" * 50 + "  ")
        self.assertEqual(self.store.snapshot()[0].name, "N" * TANGO_NAME_LIMIT)

    def test_a_tango_account_id_needs_no_resolver(self) -> None:
        self.assertEqual(self.backend.add_room(f"tango-{ACCOUNT}", "Anna"), f"Добавлено: Anna tango-{ACCOUNT}")
        self.assertEqual(self.site.calls, [])
        self.assertEqual(self.store.snapshot()[0].site, SITE_TANGO)

    def test_a_resolve_error_is_a_bad_request_and_nothing_is_added(self) -> None:
        self.site.answers["ghost"] = ResolveError("Такого имени в Tango нет: «ghost»")
        error = self.failure("tango:ghost")
        self.assertEqual((str(error), error.status), ("Такого имени в Tango нет: «ghost»", HTTPStatus.BAD_REQUEST))
        self.site.answers["slow"] = ResolveTimeout("Tango не ответил вовремя")
        error = self.failure("tango:slow")
        self.assertEqual((str(error), error.status), ("Tango не ответил вовремя", HTTPStatus.BAD_REQUEST))
        self.assertEqual(self.failure("https://www.tango.me/").status, HTTPStatus.BAD_REQUEST)  # does not even reach the site
        self.assertEqual((self.keys(), self.application.monitor.runtimes), ([], {}))

    def test_without_a_resolver_tango_is_not_connected_and_bigo_works(self) -> None:
        backend = self.application.make_backend()
        with self.assertRaises(ActionError) as caught:
            backend.add_room("tango:someone", "")
        self.assertEqual(str(caught.exception), "Tango не подключён")
        self.assertEqual(backend.add_room("demo03", ""), "Добавлено: demo03")

    def test_the_same_streamer_twice_is_a_conflict(self) -> None:
        self.site.answers["a"] = found("A")
        self.site.answers["a-old"] = found("A")
        self.backend.add_room("tango:a", "")
        error = self.failure("tango:a-old")  # another name of the same streamer
        self.assertEqual((str(error), error.status), ("Эта комната уже есть в списке", HTTPStatus.CONFLICT))
        self.assertEqual(self.keys(), ["tango-" + account("A").lower()])

    def test_needs_network_is_true_for_a_tango_name_or_link_only(self) -> None:
        for text, expected in (
            ("tango:stormtiger", True), ("https://www.tango.me/stormtiger", True), ("demo03\ntango:x", True),
            ("demo03", False), (f"tango-{ACCOUNT}", False), ("https://www.bigo.tv/demo03", False), ("", False), ("https://example.com", False),
        ):
            with self.subTest(text):
                self.assertEqual(self.backend.needs_network(text), expected)


class ReleaseTests(BackendCase):
    def test_letting_go_of_the_lookup_thread_is_never_an_error_of_the_add(self) -> None:
        released: list[str] = []
        self.site.release_thread = lambda: released.append("site")  # type: ignore[method-assign]
        self.backend.release_lookup_thread()
        self.assertEqual(released, ["site"])

        def broken() -> None:
            raise RuntimeError("the session is gone")

        self.site.release_thread = broken  # type: ignore[method-assign]
        with self.assertLogs("live_recorder", "ERROR") as logged:
            self.backend.release_lookup_thread()  # (the three front ends call it in a finally: it must not replace the add's own outcome)
        self.assertIn("Could not release the resources of the lookup thread", logged.output[0])


class LockTests(BackendCase):
    def release_later(self, gate: threading.Event) -> None:
        self.addCleanup(gate.set)

    def in_thread(self, call, *args) -> tuple[threading.Thread, list]:
        outcome: list = []

        def run() -> None:
            try:
                outcome.append(call(*args))
            except BaseException as exc:  # noqa: BLE001 - the test looks at it
                outcome.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, outcome

    def test_the_room_list_is_not_locked_while_the_site_answers(self) -> None:
        self.site.answers["slow"] = found("A")
        self.site.gate = threading.Event()
        self.release_later(self.site.gate)
        adding, added = self.in_thread(self.backend.add_room, "tango:slow", "")
        self.assertTrue(h.wait_until(lambda: self.site.inside == 1), "the resolver has been asked")
        self.assertTrue(self.backend._ops.acquire(timeout=1), "Backend._ops is free while the resolver blocks")
        self.backend._ops.release()
        other, outcome = self.in_thread(self.backend.add_room, "demo03", "")
        other.join(5)
        self.assertFalse(other.is_alive(), "another change of the room list went through")
        self.assertEqual(outcome, ["Добавлено: demo03"])
        self.assertEqual(self.backend.stop_room("demo03"), "Мониторинг выключен: demo03")
        self.assertEqual(self.keys(), ["demo03"], "the Tango room is not there yet")
        self.site.gate.set()
        adding.join(10)
        self.assertEqual(added, ["Добавлено: Streamer A tango-" + account("A")])
        self.assertEqual(sorted(self.keys()), sorted(["demo03", "tango-" + account("A").lower()]))

    def test_the_lists_of_several_inputs_are_not_locked_either(self) -> None:
        self.site.answers.update(a=found("A"), b=found("B"))
        self.site.gate = threading.Event()
        self.release_later(self.site.gate)
        adding, added = self.in_thread(self.backend.add_room, "tango:a\ntango:b\ndemo03", "")
        self.assertTrue(h.wait_until(lambda: self.site.inside == 1))
        self.assertTrue(self.backend._ops.acquire(timeout=1))
        self.backend._ops.release()
        self.assertEqual(self.backend.bulk("stop"), "Мониторинг выключен: комнат 0")
        self.site.gate.set()
        adding.join(10)
        self.assertEqual(added, ["Добавлено комнат: 3"])

    def test_two_adds_of_one_streamer_at_once_add_it_once(self) -> None:
        self.site.answers.update(a=found("A"), older=found("A"))
        self.site.gate = threading.Event()
        self.release_later(self.site.gate)
        first, one = self.in_thread(self.backend.add_room, "tango:a", "")
        second, two = self.in_thread(self.backend.add_room, "tango:older", "")
        self.assertTrue(h.wait_until(lambda: self.site.inside == 2), "both are inside the resolver at the same time")
        self.site.gate.set()
        first.join(10)
        second.join(10)
        results = [*one, *two]
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(isinstance(item, str) for item in results), 1, results)
        failed = next(item for item in results if isinstance(item, ActionError))
        self.assertEqual((str(failed), failed.status), ("Эта комната уже есть в списке", HTTPStatus.CONFLICT))
        self.assertEqual(self.keys(), ["tango-" + account("A").lower()])

    def test_an_exit_that_begins_while_the_site_answers_stops_the_add(self) -> None:
        self.site.answers["slow"] = found("A")
        self.site.gate = threading.Event()
        self.release_later(self.site.gate)
        adding, outcome = self.in_thread(self.backend.add_room, "tango:slow", "")
        self.assertTrue(h.wait_until(lambda: self.site.inside == 1))
        self.backend.begin_shutdown()
        self.site.gate.set()
        adding.join(10)
        self.assertIsInstance(outcome[0], ActionError)
        self.assertEqual(outcome[0].status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual((self.keys(), self.application.monitor.runtimes), ([], {}))


class SeveralInputsTests(BackendCase):
    def test_bigo_only_lines_give_the_old_messages(self) -> None:
        self.assertEqual(self.backend.add_room("demo03, demo02;\nbad!id https://example.com/x", ""),
                         "Добавлено комнат: 2. Не добавлены: bad!id: Некорректный BIGO ID; https://example.com/x: Нужна ссылка на bigo.tv")
        error = self.failure("demo03\nDEMO03")
        self.assertEqual((str(error), error.status), ("Все эти комнаты уже есть в списке", HTTPStatus.CONFLICT))
        self.assertEqual(self.site.calls, [])

    def test_a_mixed_list_adds_both_sites_and_reports_the_failures(self) -> None:
        self.site.answers.update(a=found("A", "Storm Tiger", "a"))
        message = self.backend.add_room(f"demo03\ntango:a\ntango:ghost\ntango-{OTHER}\nwhat?", "ignored")
        self.assertEqual(
            message,
            "Добавлено комнат: 3. Не добавлены: tango:ghost: Такого имени в Tango нет: «ghost»; what?: Некорректный BIGO ID",
        )
        self.assertEqual(self.keys(), ["demo03", "tango-" + account("A").lower(), "tango-" + OTHER.lower()])
        self.assertEqual(self.site.calls, [("handle", "a"), ("handle", "ghost")], "Bigo and a known account are not asked about")
        room = next(item for item in self.store.snapshot() if item.site == SITE_TANGO and item.handle)
        self.assertEqual((room.name, room.handle), ("Storm Tiger", "a"))
        for item in self.store.snapshot():
            self.assertTrue(self.paths.room_dir(item).is_dir(), item.key)

    def test_a_streamer_named_twice_is_resolved_and_added_once(self) -> None:
        self.site.answers.update(a=found("A"), older=found("A"))
        self.assertEqual(self.backend.add_room("tango:a tango:a tango:older", ""), "Добавлено комнат: 1")
        self.assertEqual(self.keys(), ["tango-" + account("A").lower()])
        self.assertEqual(len(self.site.calls), 2, "the same name is asked once")

    def test_a_streamer_that_is_listed_already_is_counted_as_such(self) -> None:
        self.site.answers.update(a=found("A"), b=found("B"))
        self.backend.add_room("tango:a", "")
        self.assertEqual(self.backend.add_room("tango:a tango:b", ""), "Добавлено комнат: 1. Уже были в списке: 1")
        error = self.failure("tango:a tango:b")
        self.assertEqual((str(error), error.status), ("Все эти комнаты уже есть в списке", HTTPStatus.CONFLICT))

    def test_only_failures_are_a_bad_request(self) -> None:
        error = self.failure("tango:x1 tango:x2")
        self.assertEqual(error.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(str(error), "tango:x1: Такого имени в Tango нет: «x1»; tango:x2: Такого имени в Tango нет: «x2»")

    def test_ten_streamers_at_a_time(self) -> None:
        letters = "ABCDEFGHIJKL"
        for letter in letters:
            self.site.answers[f"s{letter.lower()}"] = found(letter)
        message = self.backend.add_room(" ".join(f"tango:s{letter.lower()}" for letter in letters), "")
        self.assertEqual(
            message,
            "Добавлено комнат: 10. Не добавлены: "
            f"tango:sk: {tr(NOT_IN_TIME)} (за один раз не больше 10 ссылок Tango); tango:sl: {tr(NOT_IN_TIME)} (за один раз не больше 10 ссылок Tango)",
        )
        self.assertEqual(len(self.store.snapshot()), 10)
        self.assertEqual(len(self.site.calls), 10)

    def test_the_deadline_of_the_whole_add_is_reported(self) -> None:
        now = [100.0]
        resolver = RoomResolver({SITE_TANGO: self.site}, ResolverTiming(deadline=40.0), clock=lambda: now[0])
        backend = self.application.make_backend(resolver=resolver)
        self.site.answers.update(a=found("A"), b=found("B"), c=found("C"))
        self.site.on_call = lambda candidate: now.__setitem__(0, now[0] + 25)
        message = backend.add_room("tango:a tango:b tango:c", "")
        self.assertEqual(message, f"Добавлено комнат: 2. Не добавлены: tango:c: {tr(NOT_IN_TIME)}")
        self.assertEqual(len(self.site.calls), 2, "the third is not even asked")

    def test_too_many_inputs_are_refused_at_once(self) -> None:
        error = self.failure(" ".join(f"tango:x{n}" for n in range(backend_module.MAX_ADD_AT_ONCE + 1)))
        self.assertEqual(error.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.site.calls, [])


class FavoriteOnAddTests(BackendCase):
    """`add_room(…, favorite=True)` stars the rooms THIS call adds; the default, the bot and the console add as before."""

    def stars(self) -> dict[str, bool]:
        return {room.key: room.favorite for room in self.store.snapshot()}

    def test_the_default_marks_nothing(self) -> None:
        self.backend.add_room("demo03", "")
        self.backend.add_room("a1b2c3 d4e5f6", "")
        self.assertEqual(self.stars(), {"demo03": False, "a1b2c3": False, "d4e5f6": False})
        self.assertNotIn("favorite", self.store.path.read_text(encoding="utf-8"))

    def test_one_room_is_added_with_a_star_and_it_is_saved(self) -> None:
        self.assertEqual(self.backend.add_room("demo03", "Anna", True), "Добавлено: Anna demo03")
        self.assertEqual(self.stars(), {"demo03": True})
        self.assertEqual(json.loads(self.store.path.read_text(encoding="utf-8")), [{"id": "demo03", "name": "Anna", "favorite": True}])
        self.assertEqual(self.backend.add_room("demo02", "", favorite=False), "Добавлено: demo02")
        self.assertEqual(self.stars(), {"demo03": True, "demo02": False})

    def test_a_tango_room_added_by_name_gets_the_star_too(self) -> None:
        self.site.answers["a"] = found("A", "Storm Tiger", "a")
        self.backend.add_room("tango:a", "", True)
        room = self.store.snapshot()[0]
        self.assertEqual((room.site, room.handle, room.favorite), (SITE_TANGO, "a", True))

    def test_several_rooms_get_the_star_but_the_ones_that_were_in_the_list_keep_theirs(self) -> None:
        self.site.answers["b"] = found("B")
        self.backend.add_room("demo03", "")  # in the list, without a star
        self.backend.add_room("demo02", "", True)  # in the list, with a star
        message = self.backend.add_room("demo03 demo02 555111222 tango:b", "", True)
        self.assertEqual(message, "Добавлено комнат: 2. Уже были в списке: 2")
        self.assertEqual(self.stars(), {"demo03": False, "demo02": True, "555111222": True, "tango-" + account("B").lower(): True})
        self.backend.add_room("777000111 888000222", "")
        self.assertEqual((self.stars()["777000111"], self.stars()["888000222"]), (False, False))

    def test_a_refused_add_marks_nothing(self) -> None:
        self.backend.add_room("demo03", "")
        error = self.failure("demo03")
        self.assertEqual(error.status, HTTPStatus.CONFLICT)
        with self.assertRaises(ActionError):
            self.backend.add_room("bad!id", "", True)
        self.assertEqual(self.stars(), {"demo03": False})


class SiteWordingTests(BackendCase):
    def test_a_stream_that_is_not_public_is_named_after_its_site(self) -> None:
        for room, label in ((Room("demo03", ""), "Bigo"), (Room("tango-" + ACCOUNT, "", site=SITE_TANGO), "Tango")):
            with self.subTest(label), self.assertRaises(LiveViewError) as caught:
                backend_module.open_live_stream(h.StubProbe(ProbeResult(True, None)), room)
            self.assertEqual(str(caught.exception), f"{label} не выдал публичный поток для этой комнаты")

    def test_the_other_live_view_messages_are_unchanged(self) -> None:
        with self.assertRaises(LiveViewError) as caught:
            backend_module.open_live_stream(h.StubProbe(ProbeResult(False, None)), Room("demo03", ""))
        self.assertEqual(str(caught.exception), "Сейчас эфира нет")
        stream = object()
        self.assertIs(backend_module.open_live_stream(h.StubProbe(ProbeResult(True, stream)), Room("demo03", "")), stream)


class CoverReferer(unittest.TestCase):
    class Opener:
        def __init__(self) -> None:
            self.requests: list = []

        def open(self, request, timeout=None):
            self.requests.append(request)

            class Response:
                headers = type("Headers", (), {"get_content_type": staticmethod(lambda: "image/png")})()

                def read(self, count):
                    return b"png"

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            return Response()

    def setUp(self) -> None:
        self.opener = self.Opener()
        self.cache = covers_module.CoverCache("agent", opener=self.opener)
        patch = mock.patch.object(covers_module, "public_https_url", lambda url: True)
        patch.start()
        self.addCleanup(patch.stop)

    def referer(self) -> str:
        return self.opener.requests[-1].get_header("Referer")

    def test_the_default_is_the_bigo_referer_as_before(self) -> None:
        self.assertFalse(self.cache.fetch("https://img.example/a.png").failed)
        self.assertEqual(self.referer(), "https://www.bigo.tv/")
        self.cache.thumbnail("demo03", "https://img.example/b.png", True, lambda: ["demo03"])
        self.assertEqual(self.referer(), "https://www.bigo.tv/")

    def test_another_referer_is_passed_through(self) -> None:
        self.cache.fetch("https://img.example/a.png", "https://www.tango.me/")
        self.assertEqual(self.referer(), "https://www.tango.me/")
        self.cache.thumbnail("tango-x", "https://img.example/c.png", True, lambda: ["tango-x"], "https://www.tango.me/")
        self.assertEqual(self.referer(), "https://www.tango.me/")


class CoverContentTypes(unittest.TestCase):
    """Tango serves its pictures as `image/jpg` (not a registered type): they are accepted and handed on as `image/jpeg`."""

    class Opener:
        def __init__(self, content_type: str, data: bytes) -> None:
            self.content_type, self.data = content_type, data

        def open(self, request, timeout=None):
            opener = self

            class Response:
                headers = type("Headers", (), {"get_content_type": staticmethod(lambda: opener.content_type)})()

                def read(self, count):
                    return opener.data[:count]

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            return Response()

    def fetch(self, content_type: str, data: bytes = b"jpeg"):
        cache = covers_module.CoverCache("agent", opener=self.Opener(content_type, data))
        with mock.patch.object(covers_module, "public_https_url", lambda url: True):
            return cache.fetch("https://img.example/a")

    def test_the_non_standard_jpeg_names_are_taken_as_jpeg(self) -> None:
        for name in ("image/jpg", "image/pjpeg", "image/jpeg"):
            thumb = self.fetch(name)
            self.assertFalse(thumb.failed, name)
            self.assertEqual((thumb.content, thumb.content_type), (b"jpeg", "image/jpeg"), name)

    def test_the_other_rules_still_hold_for_them(self) -> None:
        self.assertTrue(self.fetch("image/jpg", b"").failed, "no bytes")
        self.assertTrue(self.fetch("image/jpg", b"x" * (covers_module.THUMB_MAX_BYTES + 1)).failed, "too big")
        self.assertTrue(self.fetch("image/svg+xml").failed)
        self.assertEqual(self.fetch("image/png").content_type, "image/png", "the other types are handed on as they are")
        cache = covers_module.CoverCache("agent", opener=self.Opener("image/jpg", b"jpeg"))
        self.assertTrue(cache.fetch("http://img.example/a").failed, "https only")


class ThumbnailOfTheBackend(BackendCase):
    def test_a_room_is_asked_for_its_picture_with_the_referer_of_its_site(self) -> None:
        opener = CoverReferer.Opener()
        self.backend.covers = covers_module.CoverCache("agent", opener=opener)
        self.site.answers["a"] = found("A")
        self.backend.add_room("demo03", "")
        self.backend.add_room("tango:a", "")
        self.backend.monitor.meta_for = lambda room: ("https://img.example/" + room.key + ".png", "", "")  # type: ignore[method-assign]
        with mock.patch.object(covers_module, "public_https_url", lambda url: True):
            for key in ("demo03", "tango-" + account("A").lower()):
                self.assertIsNotNone(self.backend.thumbnail(self.backend.room_by_key(key)), key)
        self.assertEqual([item.get_header("Referer") for item in opener.requests], ["https://www.bigo.tv/", "https://www.tango.me/"])


class ImportTests(BackendCase):
    def test_a_tango_folder_is_imported_with_a_bigo_one(self) -> None:
        (h.RECORDINGS / f"Storm Tiger tango-{ACCOUNT}").mkdir()
        (h.RECORDINGS / "Bravo demo03").mkdir()
        (h.RECORDINGS / "not a room!").mkdir()
        self.assertEqual(self.backend.import_folders(), "Добавлено комнат: 2")
        rooms = {room.key: room for room in self.store.snapshot()}
        tango = rooms["tango-" + ACCOUNT.lower()]
        self.assertEqual((tango.site, tango.name, tango.handle, tango.room_id), (SITE_TANGO, "Storm Tiger", "", f"tango-{ACCOUNT}"))
        self.assertEqual(rooms["demo03"].site, "")
        self.assertIn(tango.key, self.application.monitor.runtimes)
        self.assertEqual(self.backend.import_folders(), "Новых комнат в папке записей нет")


class StaggeredStartTests(BackendCase):
    """A batch action (several new rooms, "start all", the favorites, an import) hands its rooms to the monitor with their first
    looks spread over `start_spread_seconds`, counted by the rooms that really start."""

    SPREAD = 8.0

    def setUp(self) -> None:
        super().setUp()
        monitor = self.application.monitor
        monitor.timing = dataclasses.replace(monitor.timing, start_spread_seconds=self.SPREAD)
        self.delays: list[tuple[str, float]] = []

        def noting(room, first_poll_delay: float = 0.0) -> str:
            self.delays.append((room.key, first_poll_delay))
            return "started"

        monitor.start_room = noting  # type: ignore[method-assign]

    def spread(self, count: int) -> list[float]:
        return [index * self.SPREAD / count for index in range(count)]

    def test_new_rooms_are_spread_by_the_number_that_was_really_added(self) -> None:
        self.store.add(Room("demo03", "Already here"))
        self.backend.add_room("demo03, demo02, 555111222, 777000111", "")
        self.assertEqual(self.delays, list(zip(["demo02", "555111222", "777000111"], self.spread(3))))

    def test_a_single_new_room_is_looked_at_at_once(self) -> None:
        self.backend.add_room("demo03", "")
        self.assertEqual(self.delays, [("demo03", 0.0)])

    def test_start_all_spreads_the_rooms_it_switches_on_not_all_of_the_list(self) -> None:
        for key, enabled in (("a1", True), ("b2", False), ("c3", False), ("d4", False), ("e5", True)):
            self.store.add(Room(key, key, enabled=enabled))
        self.assertEqual(self.backend.bulk("start"), "Мониторинг включён: комнат 3")
        self.assertEqual(self.delays, list(zip(["b2", "c3", "d4"], self.spread(3))))

    def test_the_favorites_that_are_switched_on_are_spread(self) -> None:
        for key, enabled in (("a1", False), ("b2", False), ("c3", True), ("d4", False)):
            self.store.add(Room(key, key, enabled=enabled))
        self.store.set_favorite([room for room in self.store.snapshot() if room.key in ("a1", "b2", "c3")], True)
        self.assertIn("включено избранных: 2", self.backend.favorites_monitor("enable"))
        self.assertEqual(self.delays, list(zip(["a1", "b2"], self.spread(2))))

    def test_imported_folders_are_spread(self) -> None:
        for name in ("Bravo demo03", "Alpha demo02", "Lika demo01"):
            (h.RECORDINGS / name).mkdir()
        self.assertEqual(self.backend.import_folders(), "Добавлено комнат: 3")
        self.assertEqual([delay for _key, delay in self.delays], self.spread(3))


class BulkKeysTests(BackendCase):
    """`bulk(action, keys)`: the rooms a page shows (after its filter) instead of all of them."""

    def setUp(self) -> None:
        super().setUp()
        self.application.monitor.start_room = lambda room, first_poll_delay=0.0: "started"  # type: ignore[method-assign]
        for key in ("a1", "b2", "c3"):
            self.store.add(Room(key, key))

    def enabled(self) -> dict[str, bool]:
        return {room.key: room.enabled for room in self.store.snapshot()}

    def test_without_keys_it_is_every_room_as_before(self) -> None:
        self.assertEqual(self.backend.bulk("stop", None), "Мониторинг выключен: комнат 3")
        self.assertEqual(self.enabled(), {"a1": False, "b2": False, "c3": False})
        self.assertEqual(self.backend.bulk("start", None), "Мониторинг включён: комнат 3")
        self.assertEqual(self.backend.bulk("stop"), "Мониторинг выключен: комнат 3")

    def test_an_empty_list_is_no_room_at_all(self) -> None:
        self.assertEqual(self.backend.bulk("stop", []), "Мониторинг выключен: комнат 0")
        self.assertEqual(self.enabled(), {"a1": True, "b2": True, "c3": True}, "a filter that shows nothing must not switch everything")

    def test_only_the_named_rooms_are_switched_and_the_case_does_not_matter(self) -> None:
        self.assertEqual(self.backend.bulk("stop", ["A1", "c3"]), "Мониторинг выключен: комнат 2")
        self.assertEqual(self.enabled(), {"a1": False, "b2": True, "c3": False})
        self.assertEqual(self.backend.bulk("start", ["c3"]), "Мониторинг включён: комнат 1")
        self.assertEqual(self.enabled(), {"a1": False, "b2": True, "c3": True})

    def test_unknown_keys_are_skipped_without_an_error(self) -> None:
        self.assertEqual(self.backend.bulk("stop", ["nobody", "b2", "ghost"]), "Мониторинг выключен: комнат 1")
        self.assertEqual(self.enabled(), {"a1": True, "b2": False, "c3": True})
        self.assertEqual(self.backend.bulk("stop", ["nobody"]), "Мониторинг выключен: комнат 0")
        self.assertEqual(self.enabled(), {"a1": True, "b2": False, "c3": True}, "a list of strangers is not «all»")

    def test_a_wrong_list_is_refused_and_nothing_changes(self) -> None:
        for keys in ("a1", ["a1", 2], [None], {"a1": 1}, ["x"] * 501):
            with self.subTest(keys if not isinstance(keys, list) else len(keys)):
                with self.assertRaises(ActionError) as caught:
                    self.backend.bulk("stop", keys)
                self.assertEqual(caught.exception.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.backend.bulk("stop", ["x"] * 500), "Мониторинг выключен: комнат 0", "500 is the limit, like for the stars")
        self.assertEqual(self.enabled(), {"a1": True, "b2": True, "c3": True})

    def test_the_action_is_still_checked_first(self) -> None:
        with self.assertRaises(ActionError) as caught:
            self.backend.bulk("dance", ["a1"])
        self.assertEqual(str(caught.exception), "Неизвестное действие")


class TangoSettingsTests(unittest.TestCase):
    def load(self, document) -> AppSettings:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
            return AppSettings.load(path)

    def test_tango_is_on_by_default(self) -> None:
        self.assertEqual(TangoSettings(), TangoSettings(enabled=True, note=""))
        for document in ({}, {"tango": {}}, {"tango": {"enabled": True}}):
            with self.subTest(document):
                settings = self.load(document)
                self.assertEqual(settings.tango, TangoSettings(True, ""))
                self.assertFalse([text for text in settings.notes() if "tango" in text])
        self.assertEqual(AppSettings().tango, TangoSettings())

    def test_tango_can_be_switched_off(self) -> None:
        settings = self.load({"tango": {"enabled": False}})
        self.assertEqual(settings.tango, TangoSettings(False, ""))
        self.assertFalse([text for text in settings.notes() if "tango" in text])

    def test_anything_but_a_real_boolean_is_off_and_says_so(self) -> None:
        for value in ("false", "true", 0, 1, None, "no"):
            with self.subTest(value):
                settings = self.load({"tango": {"enabled": value}})
                self.assertFalse(settings.tango.enabled)
                self.assertIn("tango.enabled должен быть true или false", settings.tango.note)
                self.assertIn(settings.tango.note, settings.notes())
                self.assertTrue(settings.tango.note.startswith("config.json: "))

    def test_a_section_that_is_not_an_object_keeps_the_defaults_and_says_so(self) -> None:
        for value in ([], "off", 5, True):
            with self.subTest(value):
                settings = self.load({"tango": value})
                self.assertTrue(settings.tango.enabled)
                self.assertIn("раздел tango должен быть объектом", settings.tango.note)
                self.assertIn(settings.tango.note, settings.notes())

    def test_a_broken_file_does_not_switch_tango_off(self) -> None:
        settings = self.load("{not json")
        self.assertEqual(settings.tango, TangoSettings())

    def test_the_other_sections_are_not_touched_by_a_broken_tango_section(self) -> None:
        settings = self.load({"tango": {"enabled": "x"}, "web": {"port": 9000}, "disk": {"min_free_gb": 5}})
        self.assertEqual((settings.web.port, settings.disk.min_free_gb), (9000, 5.0))


if __name__ == "__main__":
    unittest.main()
