"""Self-test of tests/tango_fake.py, the fake Tango server the later Tango tests run against: every endpoint, the cookie rules, the
CDN token expiry rule, the scenario switches, the injectable clock and the endless MPEG-TS stream. Plain `requests` only: no
package code is imported, so this suite does not build the sandbox copy of the package."""
from __future__ import annotations

import base64
import html
import http.client
import json
import re
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h  # noqa: E402  (only its folder constants and ffmpeg lookup are used)
import requests  # noqa: E402
import tango_fake as tf  # noqa: E402
from tango_fake import ManualClock, TangoFake  # noqa: E402

ACCOUNT = "DemoAccount01XXXXXXXXX"
OTHER = "A" * 22
CHECK_IN = "/visitor-lobby/api/public/visitors/v1/check-in?appId=tango"
GATEWAY_GETS = (
    "/visitors/profilealias/api/alias/convert?alias=x",
    f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}",
    f"/proxycador/api/profiles/v2/single?id={ACCOUNT}&basicProfile=true&liveStats=true&followStats=true",
    "/stream/token-data/v1/web/visitor",
)


def new_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # no proxy from the environment between us and 127.0.0.1
    session.headers["User-Agent"] = "tango-fake-test"
    return session


class FakeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = ManualClock()
        self.fake = TangoFake(self.clock)
        self.fake.start()
        self.addCleanup(self.fake.stop)
        self.base = self.fake.base_url
        self.http = new_session()
        self.addCleanup(self.http.close)

    def url(self, path: str) -> str:
        return self.base + path

    def get(self, path: str, session=None, **kwargs) -> requests.Response:
        return (session or self.http).get(self.url(path), allow_redirects=False, timeout=10, **kwargs)

    def post(self, path: str, session=None, **kwargs) -> requests.Response:
        return (session or self.http).post(self.url(path), allow_redirects=False, timeout=10, **kwargs)

    def check_in(self, session=None) -> dict:
        response = self.post(CHECK_IN, session, data="")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def visitor(self) -> requests.Session:
        session = new_session()
        self.addCleanup(session.close)
        self.visitor_info = self.check_in(session)
        return session

    def with_token(self, session: requests.Session) -> dict:
        """Fetch a CDN token the way the web player does and put ttu/tt/tte into the session's jar."""
        data = self.get("/stream/token-data/v1/web/visitor", session).json()
        for name, value in (("ttu", data["username"]), ("tt", data["token"]), ("tte", str(data["expireAt"]))):
            session.cookies.set(name, value, domain="127.0.0.1", path="/")
        return data

    def cdn_session(self) -> requests.Session:
        session = self.visitor()
        self.with_token(session)
        return session


class LifecycleTests(FakeTestCase):
    def test_starts_fast_and_stops_cleanly(self) -> None:
        self.assertLess(self.fake.start_seconds, 2.0)
        self.assertTrue(self.base.startswith("http://127.0.0.1:"))
        self.assertEqual((self.fake.gateway_url, self.fake.web_url, self.fake.cdn_url), (self.base,) * 3)
        keep_alive = self.visitor()  # an open keep-alive connection must not hold the shutdown
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor", keep_alive).status_code, 200)
        began = time.monotonic()
        self.fake.stop()
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertFalse([t for t in threading.enumerate() if t.name == "tango-fake"])
        with self.assertRaises(requests.ConnectionError):
            new_session().get(self.url("/"), timeout=3)
        self.fake.stop()  # a second stop is harmless

    def test_context_manager_and_two_servers(self) -> None:
        with TangoFake(self.clock) as other:
            self.assertNotEqual(other.base_url, self.base)
            self.assertEqual(new_session().get(other.base_url + "/", timeout=5).status_code, 200)
        with self.assertRaises(requests.ConnectionError):
            new_session().get(other.base_url + "/", timeout=3)

    def test_payload_is_generated_once_per_process(self) -> None:
        payload = self.fake.payload
        self.assertIs(payload, TangoFake(self.clock).payload)
        self.assertEqual(payload.count, tf.PAYLOAD_SECONDS)
        self.assertEqual(payload.cycle_ticks, payload.count * tf.TICKS)


class CheckInTests(FakeTestCase):
    def test_check_in_sets_the_three_cookies(self) -> None:
        session = new_session()
        response = self.post(CHECK_IN, session, data="", headers={"content-type": "application/json", "accept": "application/json"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertRegex(data["analyticsKey"], r"^[0-9a-f]{32}$")
        self.assertEqual(data["countryCode"], "CH")
        self.assertEqual({"Tango-VT", "Tango-SD", "Tango-DeviceId"}, set(session.cookies.keys()))
        padded = session.cookies["Tango-SD"] + "=" * (-len(session.cookies["Tango-SD"]) % 4)
        valid_until = json.loads(base64.urlsafe_b64decode(padded))["sessionTokenValidUntilSec"]
        self.assertGreater(valid_until, self.clock() + 80 * 86400)
        self.assertEqual(self.fake.hits("check_in"), 1)
        self.assertEqual(self.fake.visitors_issued, 1)

    def test_body_forms_and_411(self) -> None:
        for body in (None, "", "{}", b'{"a":1}'):
            self.assertEqual(self.post(CHECK_IN, new_session(), data=body).status_code, 200, body)
        connection = http.client.HTTPConnection("127.0.0.1", int(self.base.rsplit(":", 1)[1]), timeout=5)
        connection.putrequest("POST", CHECK_IN)
        connection.endheaders()  # no Content-Length at all, like a bare curl -X POST
        answer = connection.getresponse()
        self.assertEqual(answer.status, 411)
        answer.read()
        connection.close()
        self.assertEqual(self.get(CHECK_IN, new_session()).status_code, 405)

    def test_every_gateway_call_needs_the_visitor_cookie(self) -> None:
        for path in GATEWAY_GETS:
            answer = self.get(path)
            self.assertEqual((answer.status_code, answer.text), (401, "Jwt is missing"), path)
        self.assertEqual(self.post(f"/visitors/stream/client/v2/stream/{'S' * 22}/watch?requestId=", data="").status_code, 401)
        forged = new_session()
        forged.cookies.set("Tango-VT", "not-a-real-jwt", domain="127.0.0.1", path="/")
        for path in GATEWAY_GETS:
            self.assertEqual((self.get(path, forged).status_code, self.get(path, forged).text), (401, "Jwt is invalid"), path)
        # the www pages and the CDN do not ask for the visitor
        self.assertEqual(self.get("/").status_code, 200)
        self.assertEqual(self.get("/img/thumb/x.png").status_code, 200)

    def test_visitor_cookie_unlocks_and_invalidation_forces_a_new_check_in(self) -> None:
        session = self.visitor()
        self.fake.add_streamer(ACCOUNT, "stormtiger-1", "Storm")
        for path in GATEWAY_GETS:
            self.assertNotEqual(self.get(path, session).status_code, 401, path)
        self.fake.invalidate_visitors()
        for path in GATEWAY_GETS:
            self.assertEqual((self.get(path, session).status_code, self.get(path, session).text), (401, "Jwt is invalid"), path)
        self.check_in(session)  # the new cookie replaces the old one in the jar
        self.assertEqual(self.get(GATEWAY_GETS[1], session).status_code, 200)
        self.assertEqual(self.fake.visitors_issued, 2)


class SignallingTests(FakeTestCase):
    def test_alias_convert_with_several_aliases(self) -> None:
        self.fake.add_streamer(ACCOUNT, ["demostreamer01", "storm", "old-name"], "Storm Tiger")
        self.fake.add_streamer(OTHER, "someone", "Someone", live=False)
        session = self.visitor()
        for alias in ("demostreamer01", "storm", "old-name"):
            answer = self.get(f"/visitors/profilealias/api/alias/convert?alias={alias}", session)
            self.assertEqual((answer.status_code, answer.text), (200, ACCOUNT))
        self.assertEqual(self.get("/visitors/profilealias/api/alias/convert?alias=someone", session).text, OTHER)
        for alias in ("nobody", "Storm", "@storm", ""):  # unknown, other case, with @, empty: 200 and an EMPTY body
            answer = self.get(f"/visitors/profilealias/api/alias/convert?alias={alias}", session)
            self.assertEqual((answer.status_code, answer.content), (200, b""), alias)
        self.assertEqual(self.get("/visitors/profilealias/api/alias/convert", session).content, b"")
        self.fake.update_streamer(ACCOUNT, aliases=["renamed"])
        self.assertEqual(self.get("/visitors/profilealias/api/alias/convert?alias=storm", session).content, b"")
        self.assertEqual(self.get("/visitors/profilealias/api/alias/convert?alias=renamed", session).text, ACCOUNT)

    def test_alias_case_insensitive_option(self) -> None:
        with TangoFake(self.clock, alias_case_sensitive=False) as lax:
            lax.add_streamer(ACCOUNT, "StormTiger", "S")
            session = new_session()
            session.post(lax.base_url + CHECK_IN, data="", timeout=5)
            self.assertEqual(session.get(lax.base_url + "/visitors/profilealias/api/alias/convert?alias=stormtiger", timeout=5).text, ACCOUNT)

    def test_live_stream_id_follows_the_scenario(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        self.fake.add_streamer(OTHER, "b", "B", live=False)
        session = self.visitor()
        path = "/showroom-streams/api/public/stream/v1/id?broadcasterId="
        first = self.get(path + ACCOUNT, session)
        self.assertEqual(first.status_code, 200)
        self.assertRegex(first.text, r"^[A-Za-z0-9_-]{22}$")
        self.assertEqual(first.text, self.fake.stream_id(ACCOUNT))
        self.assertEqual((self.get(path + OTHER, session).status_code, self.get(path + OTHER, session).content), (404, b""))
        self.assertEqual(self.get(path + "unknownaccount", session).status_code, 404)
        self.assertEqual(self.get("/showroom-streams/api/public/stream/v1/id", session).status_code, 400)
        self.fake.set_live(ACCOUNT, False)
        self.assertEqual(self.get(path + ACCOUNT, session).status_code, 404)
        self.fake.set_live(OTHER, True)
        self.assertEqual(self.get(path + OTHER, session).status_code, 200)
        self.fake.set_live(ACCOUNT, True)
        second = self.get(path + ACCOUNT, session).text
        self.assertNotEqual(second, first.text)  # a new broadcast is a new stream id
        self.fake.set_live(ACCOUNT, True)  # already live: nothing changes
        self.assertEqual(self.get(path + ACCOUNT, session).text, second)

    def test_account_ids_are_generated_and_unique(self) -> None:
        one, two = self.fake.add_streamer(None, "x", "X"), self.fake.add_streamer(None, "y", "Y")
        self.assertRegex(one.account_id, r"^[A-Za-z0-9_-]{22}$")
        self.assertNotEqual(one.account_id, two.account_id)
        with self.assertRaises(ValueError):
            self.fake.add_streamer(one.account_id, "z", "Z")


class WatchTests(FakeTestCase):
    def watch(self, session, stream_id: str, **kwargs) -> requests.Response:
        return self.post(f"/visitors/stream/client/v2/stream/{stream_id}/watch?requestId=", session, **kwargs)

    def test_watch_answer_of_a_live_public_stream(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "Storm", landscape=True)
        session = self.visitor()
        stream_id = self.fake.stream_id(ACCOUNT)
        answer = self.watch(session, stream_id, data="", headers={"content-type": "application/json"})
        self.assertEqual(answer.status_code, 200)
        data = answer.json()
        details = data["details"]
        self.assertEqual(data["code"], "OK")
        stream = details["stream"]
        self.assertEqual((stream["status"], stream["streamKind"], stream["encryptedAccountId"], stream["landscape"]), ("LIVING", "PUBLIC", ACCOUNT, True))
        self.assertEqual(stream["masterListUrl"], details["viewInfo"]["hlsStreamInfo"]["masterUrl"])
        self.assertEqual(stream["masterListUrl"], self.fake.master_url(ACCOUNT))
        self.assertRegex(stream["masterListUrl"], r"^http://127\.0\.0\.1:\d+/v2/[0-9a-f]+/master\.m3u8$")
        for key in ("thumbnail", "ldUrl", "sdUrl", "hdUrl", "previewUrl"):
            self.assertTrue(stream[key].startswith(self.base), key)
        self.assertEqual(self.get(stream["thumbnail"].replace(self.base, ""), session).headers["content-type"], "image/png")
        self.assertEqual((details["tags"], details["nsfw"]), ([], False))
        # every call is a viewer join
        counts = [details["viewerCount"]] + [self.watch(session, stream_id, data="{}").json()["details"]["viewerCount"] for _ in range(2)]
        self.assertEqual(counts, sorted(set(counts)))
        self.assertEqual(self.fake.watches(ACCOUNT), 3)

    def test_watch_wants_post(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        session = self.visitor()
        answer = self.get(f"/visitors/stream/client/v2/stream/{self.fake.stream_id(ACCOUNT)}/watch?requestId=", session)
        self.assertEqual(answer.status_code, 400)
        self.assertIn("not supported", answer.text)

    def test_ended_and_unknown_streams(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        session = self.visitor()
        stream_id = self.fake.stream_id(ACCOUNT)
        self.fake.end_stream(ACCOUNT)
        ended = self.watch(session, stream_id, data="")
        self.assertEqual((ended.status_code, ended.json()["code"]), (200, "FAILED_TERMINATED"))
        self.assertNotIn("details", ended.json())
        unknown = self.watch(session, "u" * 22, data="")
        self.assertEqual((unknown.status_code, unknown.json()["code"]), (200, "FAILED_EXPIRED"))

    def test_non_public_stream_has_no_master(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A", kind="PRIVATE")
        session = self.visitor()
        data = self.watch(session, self.fake.stream_id(ACCOUNT), data="").json()
        self.assertEqual((data["code"], data["details"]["stream"]["streamKind"]), ("OK", "PRIVATE"))
        self.assertNotIn("masterListUrl", data["details"]["stream"])
        self.assertNotIn("hlsStreamInfo", data["details"]["viewInfo"])
        self.fake.set_kind(ACCOUNT, "PUBLIC")
        self.fake.set_status(ACCOUNT, "PAUSED")
        stream = self.watch(session, self.fake.stream_id(ACCOUNT), data="").json()["details"]["stream"]
        self.assertEqual((stream["status"], stream["streamKind"]), ("PAUSED", "PUBLIC"))
        self.assertIn("masterListUrl", stream)


class ProfileTests(FakeTestCase):
    def test_profile_fields(self) -> None:
        self.fake.add_streamer(ACCOUNT, ["demostreamer01", "second", "third"], "Storm \U0001F42F Tiger \U0001F1E8\U0001F1ED")
        session = self.visitor()
        answer = self.get(f"/proxycador/api/profiles/v2/single?id={ACCOUNT}&basicProfile=true&liveStats=true&followStats=true", session)
        self.assertEqual(answer.status_code, 200)
        basic = answer.json()["basicProfile"]
        self.assertEqual(basic["firstName"], "Storm \U0001F42F Tiger \U0001F1E8\U0001F1ED")
        self.assertEqual([item["alias"] for item in basic["aliases"]], ["demostreamer01", "second", "third"])
        self.assertTrue(basic["profilePictureUrl"].startswith(self.base + "/img/profile/"))
        self.assertTrue(basic["profileThumbnailUrl"])
        self.assertEqual(self.get(basic["profilePictureUrl"].replace(self.base, ""), session).content[:8], b"\x89PNG\r\n\x1a\n")
        self.fake.update_streamer(ACCOUNT, name="Renamed", aliases=["second", "demostreamer01"])
        again = self.get(f"/proxycador/api/profiles/v2/single?id={ACCOUNT}", session).json()["basicProfile"]
        self.assertEqual((again["firstName"], [item["alias"] for item in again["aliases"]]), ("Renamed", ["second", "demostreamer01"]))
        self.assertEqual(self.get("/proxycador/api/profiles/v2/single?id=nobody", session).status_code, 404)
        with self.assertRaises(TypeError):
            self.fake.update_streamer(ACCOUNT, bogus=1)


class TokenEndpointTests(FakeTestCase):
    def test_token_data(self) -> None:
        session = self.visitor()
        answer = self.get("/stream/token-data/v1/web/visitor", session, headers={"username": self.visitor_info["analyticsKey"]})
        data = answer.json()
        self.assertEqual(data["ttlSeconds"], 10)
        self.assertEqual(data["expireAt"], int(self.clock()) + 10)
        self.assertEqual(data["username"], self.visitor_info["analyticsKey"])
        self.assertTrue(data["token"])
        self.clock.advance(4.5)
        newer = self.get("/stream/token-data/v1/web/visitor", session).json()
        self.assertNotEqual(newer["token"], data["token"])
        self.assertEqual(newer["expireAt"], int(self.clock()) + 10)
        self.assertEqual(self.fake.tokens_issued, 2)

    def test_token_needs_the_visitor_and_can_fail_for_a_while(self) -> None:
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor").status_code, 401)
        session = self.visitor()
        self.fake.fail("token", seconds=5)
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor", session).status_code, 503)
        self.clock.advance(4.9)
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor", session).status_code, 503)
        self.clock.advance(0.2)
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor", session).status_code, 200)
        self.assertEqual(self.fake.tokens_issued, 1)  # failures issue nothing
        self.assertEqual(self.fake.hits("token"), 4)


class BlockedVisitorTests(FakeTestCase):
    """block_visitor: the long-lived visitor is refused by the token endpoint (403) while a new check-in works."""

    def test_the_token_endpoint_refuses_the_visitors_of_the_past_and_serves_a_new_one(self) -> None:
        old = self.visitor()
        self.fake.add_streamer(ACCOUNT, "stormtiger-1", "Storm")
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor", old).status_code, 200)
        self.assertEqual(self.fake.block_visitor(), 1)
        for _ in range(3):
            answer = self.get("/stream/token-data/v1/web/visitor", old)
            self.assertEqual((answer.status_code, answer.text), (403, "Forbidden"))
        self.assertEqual(self.get(GATEWAY_GETS[1], old).status_code, 200, "the polling calls of the same visitor keep working")
        self.assertEqual(self.get(f"/proxycador/api/profiles/v2/single?id={ACCOUNT}", old).status_code, 200)
        self.assertEqual(self.fake.requests(tf.TOKEN)[-1].note, "visitor blocked")
        fresh = self.visitor()  # a new check-in from the same client
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor", fresh).status_code, 200)
        self.assertEqual(self.get("/stream/token-data/v1/web/visitor", old).status_code, 403, "the old one stays refused")
        self.assertEqual(self.fake.statuses(tf.TOKEN), {200: 2, 403: 4})
        self.assertEqual(self.fake.tokens_issued, 2, "a refusal issues no token")

    def test_every_gateway_call_a_status_of_choice_and_adding_up(self) -> None:
        self.fake.add_streamer(ACCOUNT, "stormtiger-1", "Storm")
        old = self.visitor()
        self.fake.block_visitor(("alias", "watch"), status=451)
        self.assertEqual(self.get(GATEWAY_GETS[0], old).status_code, 451)
        self.assertEqual(self.post(f"/visitors/stream/client/v2/stream/{'S' * 22}/watch?requestId=", old, data="").status_code, 451)
        self.assertEqual(self.get(GATEWAY_GETS[3], old).status_code, 200, "the token endpoint was not in the list")
        self.fake.block_visitor("*", status=403)
        for path in GATEWAY_GETS:
            self.assertEqual(self.get(path, old).status_code, 403, path)
        self.fake.unblock_visitors()
        for path in GATEWAY_GETS:
            self.assertEqual(self.get(path, old).status_code, 200, path)
        with self.assertRaises(ValueError):
            self.fake.block_visitor("master")

    def test_a_blocked_visitor_with_a_bad_cookie_is_still_401_and_check_in_is_never_blocked(self) -> None:
        old = self.visitor()
        self.fake.block_visitor("*")
        self.fake.invalidate_visitors()
        self.assertEqual(self.get(GATEWAY_GETS[3], old).status_code, 401)
        self.check_in(old)
        self.assertEqual(self.get(GATEWAY_GETS[3], old).status_code, 200)


class PremiumShowTests(FakeTestCase):
    """set_premium: what the real network showed for a paid show (watch FAILED_UNAUTHORIZED with no details, a Premium page title)."""

    def title(self, page: requests.Response) -> str:
        return html.unescape(re.search(r'<meta property="og:title" content="([^"]*)"', page.text).group(1))

    def test_watch_refuses_without_details_and_the_id_is_still_given(self) -> None:
        self.fake.add_streamer(ACCOUNT, "stormtiger", "Storm")
        session = self.visitor()
        stream_id = self.fake.stream_id(ACCOUNT)
        self.fake.set_premium(ACCOUNT)
        answer = self.post(f"/visitors/stream/client/v2/stream/{stream_id}/watch?requestId=", session, data="")
        self.assertEqual((answer.status_code, answer.json()), (200, {"code": "FAILED_UNAUTHORIZED"}))
        self.assertEqual(self.get(f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}", session).text, stream_id)
        self.assertEqual(self.fake.watches(ACCOUNT), 0, "a refused call is not a viewer join")

    def test_the_page_title_says_premium_and_has_no_video_object(self) -> None:
        self.fake.add_streamer(ACCOUNT, "stormtiger", "Storm")
        path = f"/stream/{self.fake.stream_id(ACCOUNT)}"
        self.fake.set_premium(ACCOUNT)
        page = self.get(path, headers={"Accept-Language": "en"})
        self.assertEqual(self.title(page), "Storm (@stormtiger) - Premium Live on Tango")
        self.assertNotIn("ld+json", page.text)
        self.fake.set_premium(ACCOUNT, hot=True)
        self.assertEqual(self.title(self.get(path)), "Storm (@stormtiger) - Premium Hot Live on Tango")

    def test_the_cdn_is_closed_and_a_plain_broadcast_comes_back(self) -> None:
        self.fake.add_streamer(ACCOUNT, "stormtiger", "Storm")
        session = self.cdn_session()
        master = self.fake.master_url(ACCOUNT)
        self.fake.set_premium(ACCOUNT)
        self.assertEqual(session.get(master, timeout=10).status_code, 403)
        self.fake.clear_premium(ACCOUNT)
        self.assertEqual(session.get(master, timeout=10).status_code, 200)
        self.assertIn("is Live on Tango", self.title(self.get(f"/stream/{self.fake.stream_id(ACCOUNT)}")))

    def test_a_new_broadcast_is_not_premium_and_an_offline_streamer_cannot_be(self) -> None:
        self.fake.add_streamer(ACCOUNT, "stormtiger", "Storm")
        self.fake.set_premium(ACCOUNT)
        self.fake.set_live(ACCOUNT, False)
        with self.assertRaises(ValueError):
            self.fake.set_premium(ACCOUNT)
        self.fake.set_live(ACCOUNT, True)
        session = self.visitor()
        answer = self.post(f"/visitors/stream/client/v2/stream/{self.fake.stream_id(ACCOUNT)}/watch?requestId=", session, data="")
        self.assertEqual(answer.json()["code"], "OK")


class PageTests(FakeTestCase):
    def test_live_stream_page_has_the_open_graph_title(self) -> None:
        self.fake.add_streamer(ACCOUNT, ["demostreamer01", "other"], 'Storm & "Tiger" \U0001F42F')
        page = self.get(f"/stream/{self.fake.stream_id(ACCOUNT)}", headers={"Accept-Language": "en"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("text/html", page.headers["content-type"])
        title = re.search(r'<meta property="og:title" content="([^"]*)"', page.text).group(1)
        self.assertEqual(html.unescape(title), 'Storm & "Tiger" \U0001F42F (@demostreamer01) is Live on Tango')
        self.assertIn('property="og:image"', page.text)
        ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page.text, re.S).group(1))
        self.assertTrue(ld["publication"]["isLiveBroadcast"])
        self.assertRegex(ld["publication"]["startDate"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual(self.fake.page_url(ACCOUNT), self.base + f"/stream/{self.fake.stream_id(ACCOUNT)}")
        self.assertEqual(self.fake.requests("page")[0].headers["accept-language"], "en")

    def test_ended_and_unknown_pages_are_generic(self) -> None:
        self.fake.add_streamer(ACCOUNT, "stormtiger", "Storm")
        stream_id = self.fake.stream_id(ACCOUNT)
        self.fake.end_stream(ACCOUNT)
        for path in (f"/stream/{stream_id}", "/stream/" + "z" * 22, "/", "/stormtiger"):
            page = self.get(path)
            self.assertEqual(page.status_code, 200, path)
            self.assertIn("Tango - Live Video Chat", page.text)
            self.assertNotIn("is Live on Tango", page.text)

    def test_profile_page_redirects_to_the_stream_while_live(self) -> None:
        self.fake.add_streamer(ACCOUNT, ["stormtiger", "alt"], "Storm")
        for alias in ("stormtiger", "alt"):
            answer = self.get(f"/{alias}")
            self.assertEqual((answer.status_code, answer.headers["location"]), (302, f"/stream/{self.fake.stream_id(ACCOUNT)}"))
        self.assertEqual(self.get("/nobody").status_code, 200)
        self.assertEqual(self.fake.profile_url("alt"), self.base + "/alt")


class CdnTests(FakeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake.add_streamer(ACCOUNT, "a", "A")
        self.master = self.fake.master_url(ACCOUNT)

    def fetch(self, url_or_path: str, session) -> requests.Response:
        return session.get(url_or_path if url_or_path.startswith("http") else self.url(url_or_path), allow_redirects=False, timeout=10)

    def media_url(self, session) -> str:
        master = self.fetch(self.master, session)
        self.assertEqual(master.status_code, 200, master.text)
        return [line for line in master.text.splitlines() if line and not line.startswith("#")][0]

    def parse_playlist(self, text: str) -> dict:
        lines = text.splitlines()
        sequence = int(next(line for line in lines if line.startswith("#EXT-X-MEDIA-SEQUENCE:")).split(":")[1])
        urls = [line for line in lines if line and not line.startswith("#")]
        return {"lines": lines, "sequence": sequence, "urls": urls}

    def test_master_playlist(self) -> None:
        session = self.cdn_session()
        text = self.fetch(self.master + "?username=u&accountId=&tech=lhls&label=pwatcf", session).text
        lines = text.splitlines()
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertIn("#EXT-X-VERSION:7", lines)
        infos = [line for line in lines if line.startswith("#EXT-X-STREAM-INF:")]
        self.assertEqual(len(infos), 2)
        self.assertEqual([re.search(r"RESOLUTION=(\d+x\d+)", line).group(1) for line in infos], ["720x1280", "360x640"])
        self.assertEqual([int(re.search(r"[:,]BANDWIDTH=(\d+)", line).group(1)) for line in infos], [2_300_000, 900_000])
        urls = [line for line in lines if line and not line.startswith("#")]
        self.assertEqual(len(urls), 2)
        for variant in urls:
            self.assertRegex(variant, r"^/v2/[0-9a-f]+/live\.m3u8\?m=[0-9a-f]+&tech=lhls$")  # relative to the host
        self.assertEqual(len(set(urls)), 2)
        self.fake.update_streamer(ACCOUNT, landscape=True)
        landscape = self.fetch(self.master, session).text
        self.assertEqual(re.findall(r"RESOLUTION=(\d+x\d+)", landscape), ["1280x720", "640x360"])

    def test_cookie_rules(self) -> None:
        bare = self.fetch(self.master, new_session())
        self.assertEqual(bare.status_code, 401)
        self.assertIn("54113", bare.text)
        self.assertIn("Varnish", bare.text)
        full = self.cdn_session()
        media = self.media_url(full)
        for name in ("ttu", "tt", "tte"):  # each of the three is required, on master and on media playlists
            partial = new_session()
            for cookie in full.cookies:
                if cookie.name != name:
                    partial.cookies.set(cookie.name, cookie.value, domain="127.0.0.1", path="/")
            for url in (self.master, media):
                self.assertEqual(self.fetch(url, partial).status_code, 401, f"{name} missing for {url}")
        notes = [item.note for item in self.fake.cdn_requests() if item.status == 401]
        self.assertIn("missing cookie tt", notes)
        # a username-only query (what the page adds) is not enough, and neither is a visitor cookie
        self.assertEqual(self.fetch(self.master + "?username=x", self.visitor()).status_code, 401)
        # a forged or mismatching token
        forged = self.cdn_session()
        forged.cookies.set("tt", base64.b64encode(f"{int(self.clock() * 1000)}:{self.visitor_info['analyticsKey']}:deadbeef".encode()).decode(), domain="127.0.0.1", path="/")
        self.assertEqual(self.fetch(self.master, forged).status_code, 401)
        self.assertIn("forged token", self.fake.cdn_requests()[-1].note)
        garbage = self.cdn_session()
        garbage.cookies.set("tt", "!!!", domain="127.0.0.1", path="/")
        self.assertEqual(self.fetch(self.master, garbage).status_code, 401)
        mismatch = self.cdn_session()
        mismatch.cookies.set("ttu", "someone-else", domain="127.0.0.1", path="/")
        self.assertEqual(self.fetch(self.master, mismatch).status_code, 401)
        self.assertEqual(self.fetch(self.master, full).status_code, 200)

    def test_expiry_rule_playlists_10_seconds_segments_20(self) -> None:
        session = self.cdn_session()  # token issued "now"
        media = self.media_url(session)

        def newest_segment() -> str:  # the newest segment of the moment, read with a token of its own
            return self.parse_playlist(self.fetch(media, self.cdn_session()).text)["urls"][-1]

        self.clock.advance(9.9)
        self.assertEqual(self.fetch(media, session).status_code, 200)
        self.assertEqual(self.fetch(self.master, session).status_code, 200)
        self.clock.advance(0.6)  # 10.5 s old
        self.assertEqual(self.fetch(media, session).status_code, 401)
        self.assertEqual(self.fetch(self.master, session).status_code, 401)
        self.assertEqual(self.fetch(newest_segment(), session).status_code, 200)  # a segment tolerates a stale token
        self.clock.advance(9.0)  # 19.5 s
        self.assertEqual(self.fetch(newest_segment(), session).status_code, 200)
        self.clock.advance(1.0)  # 20.5 s
        self.assertEqual(self.fetch(newest_segment(), session).status_code, 401)
        self.with_token(session)  # a fresh token puts everything right
        self.assertEqual(self.fetch(media, session).status_code, 200)
        ages = [item.token_age for item in self.fake.cdn_requests() if item.token_age is not None]
        self.assertAlmostEqual(max(ages), 20.5, delta=0.01)
        self.assertAlmostEqual(ages[-1], 0.0, delta=0.01)
        self.assertEqual(self.fake.statuses("playlist"), {200: 5, 401: 1})

    def test_the_limits_are_configurable(self) -> None:
        with TangoFake(self.clock, playlist_max_age=3, segment_max_age=5) as strict:
            strict.add_streamer(ACCOUNT, "a", "A")
            session = new_session()
            session.post(strict.base_url + CHECK_IN, data="", timeout=5)
            data = session.get(strict.base_url + "/stream/token-data/v1/web/visitor", timeout=5).json()
            for name, value in (("ttu", data["username"]), ("tt", data["token"]), ("tte", str(data["expireAt"]))):
                session.cookies.set(name, value, domain="127.0.0.1", path="/")
            self.clock.advance(4)
            self.assertEqual(session.get(strict.master_url(ACCOUNT), timeout=5).status_code, 401)

    def test_media_playlist_slides_with_the_clock(self) -> None:
        session = self.cdn_session()
        media = self.media_url(session)
        first = self.parse_playlist(self.fetch(media, session).text)
        self.assertEqual(first["lines"][0], "#EXTM3U")
        self.assertIn("#EXT-X-TARGETDURATION:1", first["lines"])
        self.assertEqual(len(first["urls"]), 6)
        self.assertEqual(sum(line == "#EXTINF:1.000," for line in first["lines"]), 6)
        numbers = [int(re.search(r"/(\d+)\.ts", url).group(1)) for url in first["urls"]]
        self.assertEqual(numbers, list(range(first["sequence"], first["sequence"] + 6)))
        for url in first["urls"]:
            self.assertRegex(url, r"^/v2/sh/[0-9a-f]+/[0-9a-f]+/\d+\.ts\?tech=lhls$")
        stamps = [re.sub(r"Z$", "+00:00", line.split(":", 1)[1]) for line in first["lines"] if line.startswith("#EXT-X-PROGRAM-DATE-TIME")]
        self.assertEqual(len(stamps), 6)
        from datetime import datetime

        moments = [datetime.fromisoformat(stamp).timestamp() for stamp in stamps]
        self.assertEqual([round(b - a, 3) for a, b in zip(moments, moments[1:])], [1.0] * 5)
        self.assertAlmostEqual(moments[-1], self.clock(), delta=1.0)  # the newest segment is "now"
        # same instant: the same playlist; 3 s later: the window moved by 3
        self.assertEqual(self.parse_playlist(self.fetch(media, session).text)["sequence"], first["sequence"])
        self.clock.advance(3.2)
        self.with_token(session)
        later = self.parse_playlist(self.fetch(media, session).text)
        self.assertEqual(later["sequence"], first["sequence"] + 3)
        self.assertEqual(later["urls"][-1].split("/")[-1].split(".")[0], str(numbers[-1] + 3))
        self.assertEqual(later["urls"][:3], first["urls"][3:])
        # the other variant has its own URLs but the same sequence
        master = self.fetch(self.master, session).text
        variants = [line for line in master.splitlines() if line and not line.startswith("#")]
        other = self.parse_playlist(self.fetch(variants[1], session).text)
        self.assertEqual(other["sequence"], later["sequence"])
        self.assertNotEqual(other["urls"], later["urls"])

    def test_segments_are_transport_streams(self) -> None:
        session = self.cdn_session()
        media = self.media_url(session)
        playlist = self.parse_playlist(self.fetch(media, session).text)
        bodies = [self.fetch(url, session) for url in playlist["urls"]]
        for response in bodies:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "video/MP2T")
            data = response.content
            self.assertGreater(len(data), 20000)
            self.assertEqual(len(data) % 188, 0)
            self.assertTrue(all(data[offset] == 0x47 for offset in range(0, len(data), 188)))
        # both variants serve the same bytes for the same index
        master = self.fetch(self.master, session).text
        second = [line for line in master.splitlines() if line and not line.startswith("#")][1]
        twin = self.parse_playlist(self.fetch(second, session).text)["urls"][0]
        self.assertNotEqual(twin, playlist["urls"][0])
        self.assertEqual(self.fetch(twin, session).content, bodies[0].content)
        self.assertEqual(self.fetch(re.sub(r"/[0-9a-f]{24}/(\d+\.ts)", r"/" + "0" * 24 + r"/", playlist["urls"][0]), session).status_code, 404)
        self.clock.advance(30)  # the stream is old enough for a window and a tail behind it
        self.with_token(session)
        playlist = self.parse_playlist(self.fetch(media, session).text)
        last = int(re.search(r"/(\d+)\.ts", playlist["urls"][-1]).group(1))
        future = re.sub(r"/\d+\.ts", f"/{last + 1}.ts", playlist["urls"][-1])
        self.assertEqual(self.fetch(future, session).status_code, 404)  # not produced yet
        old = re.sub(r"/\d+\.ts", f"/{last - 6 - 11}.ts", playlist["urls"][-1])
        self.assertEqual(self.fetch(old, session).status_code, 404)  # long gone
        kept = re.sub(r"/\d+\.ts", f"/{last - 6 - 9}.ts", playlist["urls"][-1])
        self.assertEqual(self.fetch(kept, session).status_code, 200)  # a slow client still gets what just left the window
        self.assertEqual(self.fetch(self.url("/v2/sh/ab/cd/5.ts"), session).status_code, 404)

    def test_the_stream_never_runs_out_and_loops_seamlessly(self) -> None:
        session = self.cdn_session()
        media = self.media_url(session)
        sequences = []
        for _ in range(6):  # 6 x 12 s: more than two cycles of the payload
            self.clock.advance(12)
            self.with_token(session)
            playlist = self.parse_playlist(self.fetch(media, session).text)
            sequences.append(playlist["sequence"])
            self.assertEqual(len(playlist["urls"]), 6)
            for url in playlist["urls"]:
                response = self.fetch(url, session)
                self.assertEqual(response.status_code, 200, url)
                self.assertEqual(response.content[0], 0x47)
        self.assertEqual(sequences, sorted(set(sequences)))
        self.assertEqual(sequences[-1] - sequences[0], 60)
        # the bytes of a long run decode without a timestamp problem (PTS/DTS/PCR and continuity counters are rewritten per loop)
        payload = self.fake.payload
        total = payload.count * 2 + 3
        stream = b"".join(payload.segment(index) for index in range(total))
        result = subprocess.run(
            [h.ffmpeg_exe(), "-hide_banner", "-i", "pipe:0", "-c", "copy", "-f", "null", "-"], input=stream, capture_output=True, timeout=60
        )
        output = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 0, output)
        for complaint in ("non monotonically", "non-monotonic", "Non-monotonous", "corrupt", "Continuity check failed", "PES packet size mismatch"):
            self.assertNotIn(complaint, output, complaint)
        seconds = re.findall(r"time=(\d+):(\d+):([\d.]+)", output)[-1]
        duration = int(seconds[0]) * 3600 + int(seconds[1]) * 60 + float(seconds[2])
        self.assertAlmostEqual(duration, total, delta=0.1)

    def test_loop_segments_differ_only_in_timestamps(self) -> None:
        payload = self.fake.payload
        first, looped = payload.segment(3), payload.segment(3 + payload.count)
        self.assertEqual(len(first), len(looped))
        self.assertNotEqual(first, looped)
        self.assertEqual(payload.segment(3 + payload.count), looped)  # deterministic and cached
        same = sum(a == b for a, b in zip(first, looped))
        self.assertGreater(same / len(first), 0.9)

        def timestamps(data: bytes) -> list:  # the PTS of every PES that starts in the segment, in order
            found = []
            for offset in range(0, len(data), 188):
                start = offset + 4 + ((1 + data[offset + 4]) if data[offset + 3] & 0x20 else 0)
                if data[offset + 1] & 0x40 and data[offset + 3] & 0x10 and data[start:start + 3] == bytes([0, 0, 1]):
                    at = start + 9
                    found.append((((data[at] >> 1) & 7) << 30) | (data[at + 1] << 22) | ((data[at + 2] >> 1) << 15) | (data[at + 3] << 7) | (data[at + 4] >> 1))
            return found

        before, after = timestamps(first), timestamps(looped)
        self.assertGreater(len(before), 5)
        self.assertEqual([b + payload.cycle_ticks for b in before], after)

    def test_ended_endlist_freezes_the_window(self) -> None:
        session = self.cdn_session()
        media = self.media_url(session)
        self.clock.advance(5)
        self.with_token(session)
        live = self.parse_playlist(self.fetch(media, session).text)
        self.assertNotIn("#EXT-X-ENDLIST", live["lines"])
        self.fake.end_stream(ACCOUNT)
        self.clock.advance(5)
        self.with_token(session)
        ended = self.parse_playlist(self.fetch(media, session).text)
        self.assertEqual(ended["lines"][-1], "#EXT-X-ENDLIST")
        self.assertEqual(ended["urls"], live["urls"])
        self.clock.advance(30)
        self.with_token(session)
        self.assertEqual(self.parse_playlist(self.fetch(media, session).text)["urls"], live["urls"])  # frozen
        self.assertEqual(self.fetch(self.master, session).status_code, 200)
        self.assertEqual(self.fetch(ended["urls"][-1], session).status_code, 200)
        # the signalling side agrees
        visitor = self.visitor()
        self.assertEqual(self.get(f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}", visitor).status_code, 404)

    def test_ended_404_and_stale_id(self) -> None:
        session = self.cdn_session()
        media = self.media_url(session)
        segment = self.parse_playlist(self.fetch(media, session).text)["urls"][-1]
        old_id = self.fake.stream_id(ACCOUNT)
        self.fake.end_stream(ACCOUNT, mode="404", stale_id=True)
        for url in (self.master, media, segment):
            self.assertEqual(self.fetch(url, session).status_code, 404, url)
        visitor = self.visitor()
        stale = self.get(f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}", visitor)
        self.assertEqual((stale.status_code, stale.text), (200, old_id))  # the id endpoint still claims the stream
        watch = self.post(f"/visitors/stream/client/v2/stream/{old_id}/watch?requestId=", visitor, data="").json()
        self.assertEqual(watch["code"], "FAILED_TERMINATED")
        with self.assertRaises(ValueError):
            self.fake.end_stream(ACCOUNT, mode="bogus")

    def test_a_new_broadcast_has_new_cdn_urls(self) -> None:
        session = self.cdn_session()
        first_master = self.master
        self.fake.set_live(ACCOUNT, False)
        self.fake.set_live(ACCOUNT, True)
        self.assertNotEqual(self.fake.master_url(ACCOUNT), first_master)
        self.assertEqual(self.fetch(self.fake.master_url(ACCOUNT), session).status_code, 200)

    def test_non_public_kind_is_forbidden_on_the_cdn(self) -> None:
        session = self.cdn_session()
        media = self.media_url(session)
        segment = self.parse_playlist(self.fetch(media, session).text)["urls"][-1]
        self.fake.set_kind(ACCOUNT, "PRIVATE")
        for url in (self.master, media, segment):
            self.assertEqual(self.fetch(url, session).status_code, 403, url)

    def test_requests_record_what_the_cdn_saw(self) -> None:
        session = self.cdn_session()
        self.clock.advance(2.5)
        self.fetch(self.master, session)
        record = self.fake.cdn_requests()[-1]
        self.assertEqual((record.endpoint, record.status, record.method), ("master", 200, "GET"))
        self.assertEqual(set(record.cookies) & {"ttu", "tt", "tte"}, {"ttu", "tt", "tte"})
        self.assertEqual(record.cookies["ttu"], self.visitor_info["analyticsKey"])
        self.assertAlmostEqual(record.token_age, 2.5, delta=0.01)
        self.assertEqual(record.headers["user-agent"], "tango-fake-test")
        self.assertEqual(record.at, self.clock())


class ScenarioSwitchTests(FakeTestCase):
    def test_fail_status_count_and_clear(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        session = self.visitor()
        path = f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}"
        self.fake.fail("stream_id", status=500, count=2)
        self.assertEqual([self.get(path, session).status_code for _ in range(4)], [500, 500, 200, 200])
        self.fake.fail("stream_id")  # until cleared, 503
        self.assertEqual(self.get(path, session).status_code, 503)
        self.assertEqual(self.get(path, session).status_code, 503)
        self.fake.clear_failures("stream_id")
        self.assertEqual(self.get(path, session).status_code, 200)
        self.assertEqual(self.fake.hits("stream_id"), 7)  # failed requests are counted too
        self.assertEqual(self.fake.statuses("stream_id"), {500: 2, 200: 3, 503: 2})

    def test_fail_for_seconds_of_the_injected_clock_and_many_endpoints(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        session = self.visitor()
        paths = {
            "alias": "/visitors/profilealias/api/alias/convert?alias=a",
            "profile": f"/proxycador/api/profiles/v2/single?id={ACCOUNT}",
            "token": "/stream/token-data/v1/web/visitor",
        }
        self.fake.fail(("alias", "profile"), seconds=30, status=502)
        self.assertEqual(self.get(paths["alias"], session).status_code, 502)
        self.assertEqual(self.get(paths["profile"], session).status_code, 502)
        self.assertEqual(self.get(paths["token"], session).status_code, 200)  # not in the list
        self.clock.advance(29)
        self.assertEqual(self.get(paths["alias"], session).status_code, 502)
        self.clock.advance(2)
        self.assertEqual(self.get(paths["alias"], session).status_code, 200)
        self.assertEqual(self.get(paths["profile"], session).status_code, 200)
        self.fake.fail("*", status=500)
        self.assertEqual({self.get(path, session).status_code for path in paths.values()}, {500})
        self.assertEqual(self.get("/").status_code, 500)
        self.fake.clear_failures()
        self.assertEqual(self.get("/").status_code, 200)
        with self.assertRaises(ValueError):
            self.fake.fail("nonsense")

    def test_fail_applies_to_every_endpoint_kind(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        session = self.cdn_session()
        media = [line for line in self.get(self.fake.master_url(ACCOUNT).replace(self.base, ""), session).text.splitlines() if line and line[0] != "#"][0]
        segment = [line for line in self.get(media, session).text.splitlines() if line and line[0] != "#"][-1]
        calls = {
            "master": ("GET", self.fake.master_url(ACCOUNT).replace(self.base, "")),
            "playlist": ("GET", media),
            "segment": ("GET", segment),
            "page": ("GET", f"/stream/{self.fake.stream_id(ACCOUNT)}"),
            "watch": ("POST", f"/visitors/stream/client/v2/stream/{self.fake.stream_id(ACCOUNT)}/watch?requestId="),
            "check_in": ("POST", CHECK_IN),
        }
        for endpoint, (method, path) in calls.items():
            self.fake.fail(endpoint, status=504, count=1)
            first = session.request(method, self.url(path), data="" if method == "POST" else None, timeout=10)
            second = session.request(method, self.url(path), data="" if method == "POST" else None, timeout=10)
            self.assertEqual((endpoint, first.status_code), (endpoint, 504))
            self.assertLess(second.status_code, 400, endpoint)

    def test_dropped_connection(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        session = self.visitor()
        self.fake.fail("stream_id", drop=True, count=1)
        with self.assertRaises(requests.ConnectionError):
            self.get(f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}", session)
        self.assertEqual(self.get(f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}", session).status_code, 200)
        self.assertEqual(self.fake.statuses("stream_id")[-1], 1)

    def test_hits_log_and_reset(self) -> None:
        self.assertEqual(self.fake.hits(), 0)
        self.get("/")
        self.get("/nothing/here")
        self.get("/img/thumb/x.png")
        session = self.visitor()
        self.get("/visitors/profilealias/api/alias/convert?alias=q", session)
        self.assertEqual(self.fake.hits("page"), 1)
        self.assertEqual(self.fake.hits("other"), 1)
        self.assertEqual(self.fake.hits("image"), 1)
        self.assertEqual(self.fake.hits("check_in"), 1)
        self.assertEqual(self.fake.hits("alias"), 1)
        self.assertEqual(self.fake.hits(), 5)
        record = self.fake.requests("alias")[0]
        self.assertEqual(record.query, {"alias": "q"})
        self.assertIn("Tango-VT", record.cookies)
        self.assertEqual(len(self.fake.requests()), 5)
        self.fake.reset_stats()
        self.assertEqual((self.fake.hits(), self.fake.requests(), self.fake.statuses("alias")), (0, [], {}))
        self.assertEqual(self.fake.visitors_issued, 1)  # scenario state is kept

    def test_parallel_clients(self) -> None:
        self.fake.add_streamer(ACCOUNT, "a", "A")
        sessions = [self.cdn_session() for _ in range(8)]
        master = self.fake.master_url(ACCOUNT)

        def work(session) -> int:
            bad = 0
            for _ in range(20):
                bad += session.get(master, timeout=10).status_code != 200
                bad += session.get(self.url(f"/showroom-streams/api/public/stream/v1/id?broadcasterId={ACCOUNT}"), timeout=10).status_code != 200
            return bad

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(work, sessions)), 0)
        self.assertEqual(self.fake.hits("master"), 160)
        self.assertEqual(self.fake.hits("stream_id"), 160)


class RealClockTests(unittest.TestCase):
    def test_default_clock_is_the_wall_clock(self) -> None:
        with TangoFake() as fake:
            session = new_session()
            session.post(fake.base_url + CHECK_IN, data="", timeout=5)
            data = session.get(fake.base_url + "/stream/token-data/v1/web/visitor", timeout=5).json()
            self.assertAlmostEqual(data["expireAt"], time.time() + 10, delta=2)


if __name__ == "__main__":
    unittest.main()
