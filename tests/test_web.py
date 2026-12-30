"""Local web dashboard: API, protection against other pages in the browser, pictures, integration with the TUI."""
from __future__ import annotations

import asyncio
import dataclasses
import http.client
import json
import logging
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

OLD = Path(__file__).resolve().parent
sys.path.insert(0, str(OLD))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder.core.settings import DEFAULT_PORT, AppSettings, AuthSettings, WebSettings  # noqa: E402
from live_recorder.core.settings_schema import SETTING_FIELDS  # noqa: E402

from live_recorder import backend as backend_module, covers as covers_module, state as state_module  # noqa: E402
from live_recorder.tui import app as ui_module  # noqa: E402
from live_recorder.web import handler as handler_module, routes  # noqa: E402
from live_recorder.web.console import WebConsole, WebTiming  # noqa: E402
from live_recorder.web.handler import STATIC_DIR, RequestHandler  # noqa: E402
from live_recorder.logs import LogReader  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.i18n import __main__ as i18n_check, tr  # noqa: E402
from live_recorder.streaming.monitor import STATUS_RECORDING  # noqa: E402
from live_recorder.streaming.probe import ProbeResult, SiteThrottled  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402
from stub_site import StubSite, account, streamer  # noqa: E402

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63fcffff3f0300"
    "0602020189e1f0ff0000000049454e44ae426082"
)


def russian_page_texts() -> dict[str, str]:
    """The Russian dictionary of the page ({English text: Russian text}): the Russian the page said before it was translated."""
    return i18n_check.page_dictionary(STATIC_DIR)["ru"]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Client:
    def __init__(self, console: WebConsole) -> None:
        self.console = console

    def request(self, method: str, path: str, body=None, headers: dict | None = None, token: bool = True, host: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=10)
        merged = {"Host": host or f"127.0.0.1:{self.console.port}"}
        if token:
            merged["X-Live-Token"] = self.console.token
        if body is not None:
            merged["Content-Type"] = "application/json"
        merged.update(headers or {})
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=merged)
        response = conn.getresponse()
        data = response.read()
        result = (response.status, dict(response.getheaders()), data)
        conn.close()
        return result

    def json(self, method: str, path: str, body=None, **kw):
        status, headers, data = self.request(method, path, body, **kw)
        return status, json.loads(data.decode("utf-8")) if data and headers.get("Content-Type", "").startswith("application/json") else data


def raw_exchange(port: int, head: str, body: bytes = b"", limit: float = 10.0) -> tuple[int, dict[str, str], bytes]:
    """One request written by hand (headers as given, the body sent in full), and the answer read to the end of the connection.
    A connection reset by the server instead of an answer is an error of the test: the answer must reach the client."""
    import socket

    with socket.create_connection(("127.0.0.1", port), timeout=limit) as sock:
        sock.sendall(head.encode("latin-1") + b"\r\n\r\n" + body)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    header_text, _, content = data.partition(b"\r\n\r\n")
    lines = header_text.decode("latin-1").split("\r\n")
    headers = {line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip() for line in lines[1:] if ":" in line}
    return int(lines[0].split()[1]), headers, content


class WebTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        self.store = RoomStore(base / "rooms.json")
        for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha"), Room("OFF999", "Parked", enabled=False)):
            self.store.add(room)
        self.app = h.application(self.store, self.paths)
        self.uploads = self.app.uploads
        self.monitor = self.app.monitor
        self.monitor.start()
        self.exits: list[str] = []
        self.backend = self.app.make_backend(request_exit=self.exits.append)
        self.console = WebConsole(WebSettings(port=free_port()), self.backend, WebTiming(serve_poll_seconds=0.02), self.app.settings_editor)  # (stopping waits for it)
        self.assertIsNotNone(self.console.start())
        self.client = Client(self.console)
        self.assertTrue(h.wait_until(lambda: self.console._thread.is_alive(), 5), "the server's thread is running")

    def tearDown(self) -> None:
        self.console.stop()
        h.stop_monitor(self.monitor)
        for path in list(self.app.registry.snapshot()):
            self.app.registry.remove(path)
        self.tmp.cleanup()

    # ---- serving ----------------------------------------------------------------------------------------
    def test_page_and_static_files(self) -> None:
        status, headers, body = self.client.request("GET", "/", token=False)
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn(self.console.token, text)
        self.assertNotIn("__TOKEN__", text)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        for path, kind in (("/js/main.js", "javascript"), ("/app.css", "text/css"), ("/favicon.svg", "svg")):
            status, headers, data = self.client.request("GET", path, token=False)
            self.assertEqual(status, 200, path)
            self.assertIn(kind, headers["Content-Type"])
            self.assertTrue(data)
        self.assertEqual(self.client.request("GET", "/nope", token=False)[0], 404)
        self.assertEqual(self.client.request("GET", "/..%5Capp.py", token=False)[0], 404)
        self.assertEqual(self.client.request("GET", "/../../config.json", token=False)[0], 404)

    def page_script(self) -> str:
        """The script of the page: the text of all its modules (the page is `/js/main.js` and what it imports)."""
        return "\n".join(self.client.request("GET", address, token=False)[2].decode("utf-8") for address in routes.STATIC_FILES if address.startswith("/js/"))

    def test_the_page_loads_all_its_modules_and_no_inline_script(self) -> None:
        import re

        page = self.client.request("GET", "/", token=False)[2].decode("utf-8")
        modules = [address for address in routes.STATIC_FILES if address.startswith("/js/")]
        self.assertIn('<script type="module" src="/js/main.js"></script>', page)
        self.assertEqual(re.findall(r"<script\b[^>]*>", page), ['<script type="module" src="/js/main.js">'], "the page policy allows no other script")
        self.assertEqual(sorted(re.findall(r'<link rel="modulepreload" href="([^"]+)">', page)), sorted(modules), "every module is preloaded (they would be fetched level by level)")
        for address in modules:
            text = self.client.request("GET", address, token=False)[2].decode("utf-8")
            for target in re.findall(r'from "\./([\w-]+\.js)"', text):
                self.assertIn(f"/js/{target}", modules, f"{address} imports {target}, which is not served")
            self.assertNotIn("innerHTML", text, address)
            self.assertNotIn("eval(", text, address)

    def test_every_static_file_of_the_table_is_served_with_its_content_type(self) -> None:
        self.assertEqual(STATIC_DIR.name, "static")
        self.assertEqual(STATIC_DIR.parent.name, "web")
        self.assertTrue((STATIC_DIR / "index.html").is_file())
        on_disk = {path.relative_to(STATIC_DIR).as_posix() for path in STATIC_DIR.rglob("*") if path.is_file()} - {"index.html"}
        self.assertEqual(on_disk, {address.lstrip("/") for address in routes.STATIC_FILES}, "no file is left out of the table")
        for address, kind in routes.STATIC_FILES.items():
            status, headers, data = self.client.request("GET", address, token=False)
            self.assertEqual(status, 200, address)
            self.assertEqual(headers["Content-Type"], kind)
            self.assertEqual(data, (STATIC_DIR / address.lstrip("/")).read_bytes(), address)
            head = self.client.request("HEAD", address, token=False)
            self.assertEqual((head[0], head[1]["Content-Type"], head[2]), (200, kind, b""), "a HEAD is a GET without the body")

    def test_the_route_table_is_well_formed(self) -> None:
        import re

        seen = set()
        for route in routes.ROUTES:
            self.assertIn(route.method, ("GET", "HEAD", "POST"))
            self.assertIsInstance(route.access, routes.Access)
            re.compile(route.pattern)
            self.assertNotIn((route.method, route.pattern), seen, "one row per method and address")
            seen.add((route.method, route.pattern))
            if route.method == "POST":
                self.assertIs(route.access, routes.Access.WRITE)
            if route.pattern.startswith("/api/") and route.method == "GET":
                self.assertIsNot(route.access, routes.Access.OPEN, route.pattern)
        self.assertIs(routes.find_route("GET", "/api/preview/demo03")[0].access, routes.Access.QUERY_TOKEN)
        self.assertIs(routes.find_route("HEAD", "/api/preview/demo03")[0].method, "HEAD")
        self.assertIs(routes.find_route("GET", "/api/preview/demo03/status")[0].access, routes.Access.TOKEN)
        self.assertIs(routes.find_route("HEAD", "/api/preview/demo03/status")[0].method, "GET", "a HEAD is a GET unless the table says otherwise")
        self.assertIsNone(routes.find_route("GET", "/api/preview/status"), "ends in /status but is not a room's status")
        self.assertIsNone(routes.find_route("POST", "/api/state"))
        self.assertIs(routes.unknown_access("GET", "/api/nope"), routes.Access.TOKEN)
        self.assertIs(routes.unknown_access("GET", "/nope"), routes.Access.OPEN)
        self.assertIs(routes.unknown_access("POST", "/nope"), routes.Access.WRITE)

    def test_listens_on_loopback_only_and_finds_another_port_if_busy(self) -> None:
        self.assertEqual(self.console._server.server_address[0], "127.0.0.1")
        second = WebConsole(WebSettings(port=self.console.port, port_tries=5), self.backend)
        try:
            self.assertIsNotNone(second.start())
            self.assertGreater(second.port, self.console.port)
            self.assertTrue(second.url.endswith(f":{second.port}/"))
        finally:
            second.stop()
        busy = WebConsole(WebSettings(port=self.console.port, port_tries=1), self.backend)
        self.assertIsNone(busy.start())

    # ---- protection ---------------------------------------------------------------------------------------
    def test_a_client_that_stalls_in_the_middle_of_a_request_is_let_go(self) -> None:
        import socket

        self.assertEqual(dataclasses.replace(self.console.timing, serve_poll_seconds=WebTiming().serve_poll_seconds), WebTiming(), "the default is 30 s for a stalled request")
        self.assertEqual(self.console.timing.request_timeout_seconds, 30.0)
        old = self.console.timing
        self.console.timing = dataclasses.replace(old, request_timeout_seconds=0.5)  # read when a connection is accepted
        try:
            with socket.create_connection(("127.0.0.1", self.console.port), timeout=10) as sock:
                sock.sendall(f"GET /js/main.js HTTP/1.1\r\nHost: 127.0.0.1:{self.console.port}\r\n".encode())  # no blank line
                started = time.time()
                self.assertEqual(sock.recv(100), b"", "the server closed the connection")
                self.assertLess(time.time() - started, 5)
        finally:
            self.console.timing = old

    def test_api_needs_the_token_and_a_local_host_name(self) -> None:
        self.assertEqual(self.client.request("GET", "/api/state", token=False)[0], 403)
        self.assertEqual(self.client.request("GET", "/api/state", headers={"X-Live-Token": "wrong"})[0], 403)
        self.assertEqual(self.client.request("GET", "/api/state", host="evil.example:80")[0], 403, "DNS rebinding")
        self.assertEqual(self.client.request("GET", "/", token=False, host="evil.example")[0], 403)
        self.assertEqual(self.client.request("GET", "/api/state")[0], 200)
        self.assertEqual(self.client.request("GET", "/api/state", host=f"localhost:{self.console.port}")[0], 200)

    def test_cross_site_posts_are_refused(self) -> None:
        body = {"input": "zzz111"}
        self.assertEqual(self.client.request("POST", "/api/rooms/add", body, token=False)[0], 403)
        self.assertEqual(self.client.request("POST", "/api/rooms/add", body, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.client.request("POST", "/api/rooms/add", body, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.client.request("POST", "/api/rooms/add", body, headers={"Sec-Fetch-Site": "same-site"})[0], 403)
        self.assertEqual(len(self.store.snapshot()), 3, "nothing was added")
        status, _, _ = self.client.request("POST", "/api/rooms/add", body, headers={"Origin": f"http://127.0.0.1:{self.console.port}", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200)

    def test_body_rules(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=10)
        base = {"Host": f"127.0.0.1:{self.console.port}", "X-Live-Token": self.console.token}
        conn.request("POST", "/api/rooms/add", body="input=x", headers={**base, "Content-Type": "text/plain"})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 400)
        self.assertEqual(response.getheader("Connection"), "close", "an unread body must not poison the connection")
        conn.close()
        status, _, _ = self.client.request("POST", "/api/rooms/add", {"input": "x" * 20000})
        self.assertEqual(status, 400)
        self.assertEqual(self.client.request("POST", "/api/rooms/add", [1, 2])[0], 400)

    def post_head(self, length: str, extra: str = "", host: str | None = None, token: str | None = None) -> str:
        return (
            f"POST /api/rooms/add HTTP/1.1\r\nHost: {host or f'127.0.0.1:{self.console.port}'}\r\n"
            f"X-Live-Token: {self.console.token if token is None else token}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {length}{extra}"
        )

    def test_a_refused_post_with_a_body_is_still_answered_to_the_client(self) -> None:
        body = json.dumps({"input": "zzz111", "pad": "x" * 30000}).encode()
        for name, head in (
            ("bad token", self.post_head(str(len(body)), token="wrong")),
            ("bad host", self.post_head(str(len(body)), host="evil.example")),
            ("cross-site", self.post_head(str(len(body)), "\r\nSec-Fetch-Site: cross-site")),
        ):
            with self.subTest(name):
                status, headers, content = raw_exchange(self.console.port, head, body)
                self.assertEqual(status, 403)
                self.assertEqual(headers["connection"], "close")
                self.assertFalse(json.loads(content)["ok"])
        self.assertEqual(len(self.store.snapshot()), 3, "nothing was added")

    def test_a_post_that_cannot_be_taken_is_answered_and_what_follows_it_is_thrown_away(self) -> None:
        big = b"x" * 400_000  # more than a body may be (the add route takes 256 KB): refused unread, the rest of it is discarded for a while
        status, headers, content = raw_exchange(self.console.port, self.post_head(str(len(big))), big)
        self.assertEqual((status, headers["connection"]), (413, "close"))
        self.assertFalse(json.loads(content)["ok"])
        status, _, _ = raw_exchange(self.console.port, self.post_head("12abc"), b"{\"input\": \"zzz111\"}")
        self.assertEqual(status, 400, "a length that is not a plain number")
        status, _, _ = raw_exchange(self.console.port, self.post_head("-5"), b"{}")
        self.assertEqual(status, 400)
        chunked = b"11\r\n{\"input\":\"zzz111\"}\r\n0\r\n\r\n"
        head = self.post_head("0", "\r\nTransfer-Encoding: chunked")
        status, headers, _ = raw_exchange(self.console.port, head.replace("Content-Length: 0\r\n", ""), chunked)
        self.assertEqual((status, headers["connection"]), (400, "close"), "no body in a Transfer-Encoding is ever taken")
        status, _, _ = raw_exchange(self.console.port, self.post_head("0", "\r\nTransfer-Encoding: chunked"), chunked)
        self.assertEqual(status, 400, "not even next to a Content-Length")
        self.assertEqual(len(self.store.snapshot()), 3, "nothing was added")
        self.assertEqual(self.client.request("POST", "/api/rooms/add", {"input": "zzz111"})[0], 200, "the server is as before")

    def test_a_content_length_of_thousands_of_digits_is_a_bad_request_not_an_internal_error(self) -> None:
        status, headers, content = raw_exchange(self.console.port, self.post_head("1" * 5000), b"{}")  # (int() refuses 4300 digits with a ValueError)
        self.assertEqual((status, headers["connection"]), (400, "close"))
        self.assertEqual(json.loads(content)["error"], "некорректное тело запроса")
        self.assertEqual(self.client.request("POST", "/api/rooms/add", {"input": "zzz111"})[0], 200, "the server is as before")

    def test_a_get_or_head_that_carries_a_body_is_refused_and_the_connection_is_closed(self) -> None:
        host = f"Host: 127.0.0.1:{self.console.port}\r\nX-Live-Token: {self.console.token}"
        for method in ("GET", "HEAD"):
            with self.subTest(method):
                head = f"{method} /api/state HTTP/1.1\r\n{host}\r\nContent-Length: 5"
                status, headers, content = raw_exchange(self.console.port, head, b"hello", limit=5)  # (unread bytes would be the next request)
                self.assertEqual((status, headers["connection"]), (400, "close"))
                if method == "GET":
                    self.assertFalse(json.loads(content)["ok"])
        status, _, _ = raw_exchange(self.console.port, f"GET /api/state HTTP/1.1\r\n{host}\r\nContent-Length: 0\r\nConnection: close", limit=5)
        self.assertEqual(status, 200, "a GET with an empty body is an ordinary GET")

    def test_the_error_answers_are_in_the_language_of_the_viewer(self) -> None:
        def error(method, path, body=None, **kw):
            return self.client.json(method, path, body, **kw)[1]["error"]

        russian, english = {"X-Lang": "ru"}, {"X-Lang": "en"}  # (the program of these tests speaks Russian: the viewer who asks for nothing gets it)
        self.assertEqual(error("GET", "/api/state", token=False), "неверный токен")
        self.assertEqual(error("GET", "/api/state", token=False, headers=english), "invalid token")
        self.assertEqual(error("GET", "/api/state", host="evil.example", headers=russian), "неизвестный хост")
        self.assertEqual(error("GET", "/api/nothing-here", headers=russian), "не найдено")
        self.assertEqual(error("GET", "/api/nothing-here", headers=english), "not found")
        self.assertEqual(error("POST", "/api/rooms/add", {"input": "zzz111"}, token=False, headers={**russian, "Sec-Fetch-Site": "cross-site"}), "неверный токен")
        self.assertEqual(error("POST", "/api/rooms/add", {"input": "zzz111"}, headers={**russian, "Sec-Fetch-Site": "cross-site"}), "запрос с другого сайта")
        self.assertEqual(error("POST", "/api/rooms/add", {"input": "zzz111"}, headers={**russian, "Origin": "http://evil.example"}), "источник запроса не разрешён")
        self.assertEqual(error("POST", "/api/rooms/add", [1, 2], headers=russian), "некорректное тело запроса")
        self.assertEqual(error("POST", "/api/rooms/add", [1, 2], headers=english), "bad request body")
        status, headers, content = raw_exchange(self.console.port, self.post_head("x1", "\r\nX-Lang: ru"), b"{}")
        self.assertEqual((status, json.loads(content)["error"]), (400, "некорректное тело запроса"))
        big = b"x" * 400_000
        status, _, content = raw_exchange(self.console.port, self.post_head(str(len(big)), "\r\nX-Lang: ru"), big)
        self.assertEqual((status, json.loads(content)["error"]), (413, "тело запроса слишком большое"))

    def test_a_room_that_is_not_there_has_no_files_and_says_so_through_the_common_error_answer(self) -> None:
        status, body = self.client.json("GET", "/api/rooms/nobody/files", headers={"X-Lang": "en"})
        self.assertEqual((status, body["ok"], body["error"]), (404, False, "There is no such room in the list"))
        status, body = self.client.json("GET", "/api/rooms/nobody/files")
        self.assertEqual((status, body["error"]), (404, "Такой комнаты нет в списке"))
        self.assertEqual(self.client.json("GET", "/api/rooms/demo03/files")[1], {"files": []})

    def test_only_the_add_room_route_takes_a_body_of_more_than_8_kb(self) -> None:
        # a pasted list: up to 100 inputs, which can be longer than 8 KB together; the answer is the add's own, not "bad request body"
        pasted = "\n".join("!" * 120 for _ in range(90))
        self.assertGreater(len(json.dumps({"input": pasted})), 8 * 1024)
        status, body = self.client.json("POST", "/api/rooms/add", {"input": pasted})
        self.assertEqual(status, 400)
        self.assertNotIn(body["error"], ("bad request body", "некорректное тело запроса"), "the body of the add route may be up to 256 KB")
        self.assertEqual(len(self.store.snapshot()), 3, "nothing was added")
        huge = json.dumps({"input": "!" * 270_000}).encode()
        status, _, content = raw_exchange(self.console.port, self.post_head(str(len(huge))), huge)
        self.assertEqual((status, json.loads(content)["error"]), (413, "тело запроса слишком большое"))
        for path in ("/api/rooms/bulk", "/api/rooms/favorite", "/api/settings", "/api/rooms/demo03/start"):
            with self.subTest(path):
                status, body = self.client.json("POST", path, {"pad": "x" * 9000})
                self.assertEqual((status, body["error"]), (400, "некорректное тело запроса"), "every other route keeps the small limit")

    def test_the_add_route_lets_the_site_client_of_its_thread_go_after_a_lookup_and_not_after_a_bigo_add(self) -> None:
        site = StubSite({"stormtiger": streamer("V", "Storm Tiger", "stormtiger")})
        self.backend.resolver = site.resolver()
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "newroom77"})[0], 200)
        self.assertEqual(site.released, [], "a Bigo add asks no site")
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "https://www.tango.me/stormtiger"})[0], 200)
        self.assertEqual(len(site.released), 1, "the request thread said it was done with its lookups")
        self.assertEqual(site.released, site.threads)
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "tango:nobody77"})[0], 400)
        self.assertEqual(len(site.released), 2, "a refusal of the site is released as well")
        self.backend.resolver = types.SimpleNamespace(  # type: ignore[assignment]
            resolve_one=lambda text, name: 1 / 0, needs_network=lambda text: True, release_thread=lambda: 1 / 0,
        )
        status, body = self.client.json("POST", "/api/rooms/add", {"input": "tango:boom"})
        self.assertEqual(status, 500, "the failure of the add is the answer; a failing release does not replace it")

    def test_more_than_500_keys_of_a_star_change_are_told_apart_from_no_keys(self) -> None:
        many = {"keys": [f"k{n}" for n in range(501)], "favorite": True}
        status, body = self.client.json("POST", "/api/rooms/favorite", many, headers={"X-Lang": "en"})
        self.assertEqual((status, body["error"]), (400, "Too many rooms at once: at most 500"))
        self.assertEqual(self.client.json("POST", "/api/rooms/favorite", many)[1]["error"], "Слишком много комнат сразу: не больше 500")
        none = self.client.json("POST", "/api/rooms/favorite", {"keys": [], "favorite": True}, headers={"X-Lang": "en"})[1]["error"]
        self.assertEqual(none, "No rooms given")
        keys = ["demo03"] + [f"k{n}" for n in range(499)]
        self.assertEqual(self.client.json("POST", "/api/rooms/favorite", {"keys": keys, "favorite": True})[0], 200, "500 is still taken")

    def test_the_rest_of_a_refused_body_is_swallowed_and_not_answered_with_a_reset(self) -> None:
        import socket

        total = 400_000
        head = self.post_head(str(total))
        with socket.create_connection(("127.0.0.1", self.console.port), timeout=10) as sock:
            sock.sendall(head.encode() + b"\r\n\r\n" + b"x" * 60_000)  # the first part; the server answers without reading it
            answer = b""
            while b"\r\n\r\n" not in answer:
                answer += sock.recv(4096)
            self.assertTrue(answer.startswith(b"HTTP/1.1 413"), answer[:40])
            time.sleep(0.3)  # the server has answered and is closing its side of the conversation
            for _ in range(2):
                sock.sendall(b"x" * 60_000)  # the client has not noticed: it goes on sending the body
                time.sleep(0.1)
            sock.settimeout(10)
            rest = b""
            while True:  # what is left of the answer, then the end of the connection (a reset would raise here)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                rest += chunk
        self.assertIn(b'"ok": false', answer + rest)

    def test_the_events_of_the_state_are_read_under_the_monitors_lock(self) -> None:
        import collections

        class Guarded(collections.deque):
            """Iterating without the monitor's lock is the race that raised "deque mutated during iteration"."""

            def __iter__(inner):
                assert self.monitor.lock._is_owned(), "the events were read without the monitor's lock"
                return super().__iter__()

        self.monitor.events = Guarded(self.monitor.events, maxlen=100)
        for number in range(120):
            self.monitor.add_event("room", f"event {number}")
        events = self.backend.projection.build(False, "", "")["events"]
        ours = [event["text"] for event in events if event["room"] == "room"]  # (the room threads may add events of their own)
        self.assertLessEqual(len(events), 80)
        self.assertEqual(ours, [f"event {number}" for number in range(120 - len(ours), 120)])
        self.assertGreater(len(ours), 40)
        recent = [text for _, name, text in self.monitor.recent_events(500) if name == "room"]
        self.assertLessEqual(len(self.monitor.recent_events(500)), 100, "the monitor keeps 100")
        self.assertEqual(recent[-1], "event 119")

    def test_reading_the_recent_events_waits_for_the_monitors_lock(self) -> None:
        self.monitor.add_event("room", "one")
        holding, release, results = threading.Event(), threading.Event(), []

        def hold() -> None:
            with self.monitor.lock:
                holding.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(holding.wait(5))
        reader = threading.Thread(target=lambda: results.append(self.monitor.recent_events(80)))
        reader.start()
        reader.join(0.3)
        self.assertTrue(reader.is_alive() and not results, "the reader waits while another thread appends or reads")
        release.set()
        reader.join(5)
        holder.join(5)
        self.assertTrue(results and results[0][-1][2] == "one")

    def test_a_failing_or_malformed_get_is_answered_and_the_connection_stays(self) -> None:
        def broken() -> dict:
            raise RuntimeError("secret internal text")

        original, self.backend.state = self.backend.state, broken  # type: ignore[method-assign]
        conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.console.port}", "X-Live-Token": self.console.token}
        try:
            log = logging.getLogger("live_recorder")
            level = log.level
            log.setLevel(logging.CRITICAL + 10)  # the traceback of the expected failure is not for the console
            try:
                conn.request("GET", "/api/state", headers=headers)
                response = conn.getresponse()
                data = json.loads(response.read())
            finally:
                log.setLevel(level)
            self.assertEqual(response.status, 500)
            self.assertFalse(data["ok"])
            self.assertNotIn("secret", json.dumps(data))
            self.assertIsNotNone(conn.sock, "the connection was not dropped")
            self.backend.state = original  # type: ignore[method-assign]
            conn.request("GET", "/api/backlog", headers=headers)
            self.assertEqual(conn.getresponse().status, 200, "and it is still usable")
        finally:
            self.backend.state = original  # type: ignore[method-assign]
            conn.close()
        status, _, content = raw_exchange(
            self.console.port, f"GET http://[ HTTP/1.1\r\nHost: 127.0.0.1:{self.console.port}\r\nConnection: close"
        )
        self.assertEqual(status, 400, "an address that cannot be parsed")
        self.assertFalse(json.loads(content)["ok"])

    def test_a_text_field_of_a_post_must_be_a_string(self) -> None:
        for body in ({"input": None}, {"input": ["zzz111"]}, {"input": {"a": 1}}, {"input": 12345}, {"input": "zzz111", "name": 5},
                     {"input": "zzz111", "name": None}):
            with self.subTest(body):
                status, result = self.client.json("POST", "/api/rooms/add", body)
                self.assertEqual(status, 400)
                self.assertIn("строкой", result["error"])
        self.assertEqual(self.client.json("POST", "/api/rooms/bulk", {"action": None})[0], 400)
        self.assertEqual(self.client.json("POST", "/api/rooms/favorites", {"mode": ["only"]})[0], 400)
        self.assertEqual(len(self.store.snapshot()), 3, "no room called None was added")
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "zzz111", "name": "Zed"})[0], 200)

    def test_every_refusal_says_what_it_refused(self) -> None:
        body = {"input": "zzz111"}
        origin = {"Origin": "https://evil.example"}
        self.assertEqual(self.client.json("POST", "/api/rooms/add", body, token=False)[1]["error"], "неверный токен")  # (in the program's language: Russian here)
        self.assertEqual(self.client.json("POST", "/api/rooms/add", body, headers={"Sec-Fetch-Site": "cross-site"})[1]["error"], "запрос с другого сайта")
        self.assertEqual(self.client.json("POST", "/api/rooms/add", body, headers=origin)[1]["error"], "источник запроса не разрешён")
        self.assertEqual(self.client.json("GET", "/api/state", token=False)[1]["error"], "неверный токен")
        self.assertEqual(self.client.json("GET", "/api/state", host="evil.example")[1]["error"], "неизвестный хост")
        status, _, content = self.client.request("GET", "/api/thumb/demo03", token=False, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual((status, json.loads(content)["error"]), (403, "запрос с другого сайта"))

    def test_only_changes_and_failures_are_in_the_log(self) -> None:
        with self.assertLogs("live_recorder", "DEBUG") as logged:
            self.assertEqual(self.client.request("GET", "/api/state")[0], 200)
            self.assertEqual(self.client.request("GET", "/js/main.js", token=False)[0], 200)
            self.assertEqual(self.client.request("GET", "/nope", token=False)[0], 404)
            self.assertEqual(self.client.json("POST", "/api/rooms/demo03/check")[0], 200)
            self.assertEqual(self.client.request("GET", "/api/state", token=False)[0], 403)
        web = [line for line in logged.output if "web: " in line]
        self.assertFalse([line for line in web if "/api/state" in line and '" 200 ' in line], "a poll of the state is not logged")
        self.assertFalse([line for line in web if "/js/main.js" in line], web)
        self.assertTrue([line for line in web if "GET /nope" in line and '" 404 ' in line], web)
        self.assertTrue([line for line in web if "POST /api/rooms/demo03/check" in line and '" 200 ' in line], web)
        self.assertTrue([line for line in web if "GET /api/state" in line and '" 403 ' in line], web)

    def test_the_last_port_does_not_break_the_search_for_a_free_one(self) -> None:
        last = WebConsole(WebSettings(port=65535, port_tries=5), self.backend)
        try:
            last.start()  # a port above 65535 is never tried (the answer is an address, or None if 65535 is taken)
        finally:
            last.stop()

    # ---- state ------------------------------------------------------------------------------------------
    def test_state_shape(self) -> None:
        status, state = self.client.json("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["summary"]["total"], 3)
        self.assertEqual(state["summary"]["off"], 1)
        rooms = {room["key"]: room for room in state["rooms"]}
        self.assertEqual(rooms["off999"]["kind"], "off")
        self.assertFalse(rooms["off999"]["enabled"])
        self.assertEqual(rooms["demo03"]["url"], "https://www.bigo.tv/demo03")
        self.assertIn("state", state["uploads"])
        self.assertIn("free", state["disk"])
        self.assertIsInstance(state["events"], list)

    def test_recording_rooms_carry_session_details(self) -> None:
        room = self.store.snapshot()[0]
        session = self.paths.room_dir(room) / f"{room.folder_name}-2026.10.19-12.00.00"
        session.mkdir(parents=True)
        (session / f"{session.name}-part001.mp4").write_bytes(b"x" * 1000)
        (session / f"{session.name}-part002.mp4").write_bytes(b"x" * 2500)
        self.app.registry.add(session)
        self.monitor.runtimes[room.key].status = STATUS_RECORDING
        self.backend.invalidate()
        _, state = self.client.json("GET", "/api/state")
        row = next(r for r in state["rooms"] if r["key"] == room.key)
        self.assertEqual(row["kind"], "recording")
        self.assertEqual(row["recording"]["parts"], 2)
        self.assertEqual(row["recording"]["part_bytes"], 2500)
        self.assertIsNotNone(row["recording"]["started"])
        self.assertEqual(state["summary"]["recording"], 1)
        self.assertEqual(state["summary"]["online"], 1)

    # ---- actions ------------------------------------------------------------------------------------------
    def test_stop_start_check_remove(self) -> None:
        status, result = self.client.json("POST", "/api/rooms/demo03/stop")
        self.assertEqual((status, result["ok"]), (200, True))
        self.assertFalse(next(r for r in self.store.snapshot() if r.key == "demo03").enabled)
        self.assertEqual(self.client.json("POST", "/api/rooms/demo03/check")[0], 409, "check on a parked room")
        deadline = time.time() + 10
        while time.time() < deadline and self.monitor.runtimes["demo03"].thread.is_alive():
            time.sleep(0.1)
        status, result = self.client.json("POST", "/api/rooms/demo03/start")
        self.assertEqual(status, 200, result)
        self.assertTrue(next(r for r in self.store.snapshot() if r.key == "demo03").enabled)
        self.assertEqual(self.client.json("POST", "/api/rooms/demo03/check")[0], 200)
        self.assertEqual(self.client.json("POST", "/api/rooms/nobody/stop")[0], 404)
        self.assertEqual(self.client.json("POST", "/api/rooms/demo02/remove")[0], 200)
        self.assertEqual([r.key for r in self.store.snapshot()], ["demo03", "off999"])
        self.assertEqual(self.client.json("POST", "/api/rooms/demo03/explode")[0], 404)

    def test_start_while_the_recording_is_still_closing(self) -> None:
        gate = __import__("threading").Event()
        original = self.monitor.probe
        self.monitor.probe = h.StubProbe(lambda room: (gate.wait(5), ProbeResult(False, None))[1])
        try:
            self.client.json("POST", "/api/rooms/demo02/stop")
            self.client.json("POST", "/api/rooms/demo02/start")  # may be 200 or 409 depending on timing
            self.client.json("POST", "/api/rooms/demo02/stop")
            status, result = self.client.json("POST", "/api/rooms/demo02/start")
            self.assertIn(status, (200, 409))
            if status == 409:
                self.assertFalse(next(r for r in self.store.snapshot() if r.key == "demo02").enabled)
        finally:
            gate.set()
            self.monitor.probe = original

    def test_add_room(self) -> None:
        status, result = self.client.json("POST", "/api/rooms/add", {"input": "https://www.bigo.tv/NewRoom77", "name": "  Nova   Name  "})
        self.assertEqual((status, result["ok"]), (200, True))
        room = next(r for r in self.store.snapshot() if r.key == "newroom77")
        self.assertEqual(room.name, "Nova Name")
        self.assertIn("newroom77", self.monitor.runtimes)
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "NewRoom77"})[0], 409)
        status, result = self.client.json("POST", "/api/rooms/add", {"input": "https://evil.example/x"})
        self.assertEqual(status, 400)
        self.assertIn("bigo.tv", result["error"])
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "!!"})[0], 400)

    # ---- a second site (Tango) ---------------------------------------------------------------------------
    def test_every_state_row_names_its_site_and_a_bigo_row_is_what_it_was(self) -> None:
        _, state = self.client.json("GET", "/api/state")
        ids = {room.key: room.room_id for room in self.store.snapshot()}
        for row in state["rooms"]:
            self.assertEqual((row["site"], row["site_label"]), ("bigo", "Bigo"), row["key"])
            self.assertEqual(row["id"], ids[row["key"]], "the id of a Bigo room is its room id")
        self.assertEqual(sorted(state["rooms"][0]), sorted([
            "key", "id", "site", "site_label", "name", "folder", "url", "enabled", "kind", "status", "private", "since", "cover", "topic", "nick",
            "recording", "favorite", "live_since", "last_live", "snap", "slow_parts"]), "the new fields are the only change of a row")

    def test_slow_parts_and_refusals_of_a_site_are_in_the_state(self) -> None:
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual((state["summary"]["slow_parts"], state["summary"]["throttled"], state["throttled"]), (0, 0, {}))
        self.assertTrue(all(row["slow_parts"] == 0 for row in state["rooms"]))
        now = time.time()
        self.app.uploads.scanner.slow_parts.note("demo03", now - 100)
        self.app.uploads.scanner.slow_parts.note("demo03", now - 50)
        self.app.uploads.scanner.slow_parts.note("demo02", now - 25 * 3600)  # (out of the 24 hours)
        self.app.uploads.scanner.slow_parts.note("gone", now - 10)  # a room that is not in the list does not count
        for _ in range(3):
            self.monitor._note_throttled(self.store.snapshot()[0], SiteThrottled("bigo", 429, None))
        self.backend.invalidate()
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual({row["key"]: row["slow_parts"] for row in state["rooms"]}, {"demo03": 2, "demo02": 0, "off999": 0})
        self.assertEqual(state["summary"]["slow_parts"], 2)
        self.assertEqual((state["throttled"], state["summary"]["throttled"]), ({"bigo": 3}, 3))

    def test_a_tango_link_is_added_through_the_page_and_its_row_shows_the_handle_and_the_site(self) -> None:
        site = StubSite({"stormtiger": streamer("V", "Storm Tiger", "stormtiger")})
        self.backend.resolver = site.resolver()
        status, result = self.client.json("POST", "/api/rooms/add", {"input": "https://www.tango.me/stormtiger", "name": ""})
        self.assertEqual((status, result["ok"]), (200, True), result)
        self.assertEqual(site.calls, [("handle", "stormtiger")])
        _, state = self.client.json("GET", "/api/state")
        row = next(r for r in state["rooms"] if r["site"] == "tango")
        self.assertEqual((row["key"], row["id"], row["site_label"], row["name"]), ("tango-" + account("v"), "@stormtiger", "Tango", "Storm Tiger"))
        self.assertEqual(row["url"], "https://www.tango.me/stormtiger")
        self.assertEqual(next(r for r in state["rooms"] if r["key"] == "demo03")["id"], "demo03")
        status, result = self.client.json("POST", "/api/rooms/add", {"input": "tango:nobody77"})
        self.assertEqual(status, 400)
        self.assertIn("Такого имени в Tango нет", result["error"])
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "https://www.tango.me/stormtiger"})[0], 409, "the same streamer twice")

    def test_a_tango_room_without_a_known_handle_shows_its_account_id(self) -> None:
        self.store.add(Room("tango-" + account("W"), "Imported"))
        self.backend.invalidate()
        _, state = self.client.json("GET", "/api/state")
        row = next(r for r in state["rooms"] if r["site"] == "tango")
        self.assertEqual((row["id"], row["url"]), (account("W"), "https://www.tango.me/"))

    def test_the_add_form_and_the_tiles_speak_of_tango(self) -> None:
        page = self.client.request("GET", "/", token=False)[2].decode("utf-8")
        self.assertIn("bigo.tv / tango.me links or IDs", page)
        self.assertIn("https://www.tango.me/name", page, "an example of a profile link in the placeholder")
        self.assertIn("Tango: paste the profile link (tango.me/name) or tango:name", page, "a stream link expires: the form says to use a profile")
        russian = russian_page_texts()  # (and the Russian the form always had)
        self.assertEqual(russian["bigo.tv / tango.me links or IDs"], "Ссылки bigo.tv / tango.me или ID")
        self.assertEqual(russian["https://www.bigo.tv/…\nhttps://www.tango.me/name"], "https://www.bigo.tv/…\nhttps://www.tango.me/имя")
        self.assertTrue(russian["Tango: paste the profile link (tango.me/name) or tango:name. A link to the broadcast itself stops working when the broadcast ends; adding by a Tango link takes a few seconds."]
                        .startswith("Tango: вставьте ссылку на профиль (tango.me/имя) или tango:имя"))
        script = self.page_script()
        self.assertIn("if (!r.site) return null", script, "every room that has a site gets the badge, Bigo too")
        tiles = self.client.request("GET", "/js/tiles.js", token=False)[2].decode("utf-8")
        drawer = self.client.request("GET", "/js/drawer.js", token=False)[2].decode("utf-8")
        self.assertIn("siteBadge(r)", tiles)
        self.assertIn("siteBadge(r)", drawer)
        self.assertIn(".site-badge", self.client.request("GET", "/app.css", token=False)[2].decode("utf-8"))

    def test_the_header_has_a_github_link_that_opens_in_a_new_tab(self) -> None:
        page = self.client.request("GET", "/", token=False)[2].decode("utf-8")
        link = re.search(r'<a class="btn ghost gh-link"[^>]*>', page)
        self.assertIsNotNone(link, "a GitHub link in the header")
        tag = link.group(0)
        self.assertIn('href="https://github.com/soroka01/Live_recorder"', tag)
        self.assertIn('target="_blank"', tag)
        self.assertIn('rel="noopener noreferrer"', tag, "a page opened by target=_blank must not get window.opener")
        self.assertIn("data-i-title=", tag)
        self.assertEqual(page.count("gh-link"), 1)
        self.assertIn("<svg", page[page.index("gh-link"):])
        css = self.client.request("GET", "/app.css", token=False)[2].decode("utf-8")
        self.assertIn(".gh-link", css)
        self.assertIn("@media (max-width: 1300px) { .gh-text { display: none; } }", css, "in a narrow window only the mark is left")

    def test_the_badge_is_made_for_every_site(self) -> None:
        import shutil
        import subprocess

        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = (
            "globalThis.document = { querySelector: () => ({ content: 'ru' }), documentElement: {}, createElement: (tag) => ({ tag, text: '', attrs: {}, kids: [],"  # (a page of a program in Russian)
            " set className(v) { this.attrs.class = v; }, set textContent(v) { this.text = v; }, setAttribute(k, v) { this.attrs[k] = v; }, append(...c) { this.kids.push(...c); } }) };"
            " Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: () => null, setItem() {} } });"
            " const { siteBadge } = await import(process.argv[1]);"
            " const out = [siteBadge({ site: 'bigo', site_label: 'Bigo' }), siteBadge({}), siteBadge({ site: 'tango', site_label: 'Tango' })];"
            " console.log(JSON.stringify(out.map((el) => el && [el.tag, el.text, el.attrs.class, el.attrs.title])));"
        )
        path = (STATIC_DIR / "js" / "dom.js").as_uri()
        done = subprocess.run([node, "--input-type=module", "-e", script, path], capture_output=True, text=True, timeout=30, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            json.loads(done.stdout),
            [["span", "Bigo", "site-badge site-bigo", "Сайт: Bigo"], None, ["span", "Tango", "site-badge site-tango", "Сайт: Tango"]],
        )

    def test_a_tango_room_while_tango_is_switched_off_in_the_settings_is_classified_as_off(self) -> None:
        from live_recorder.streaming.monitor import STATUS_CHECKING, STATUS_ERROR, RoomRuntime, status_msg
        from live_recorder.streaming.probe import TANGO_DISABLED_TEXT

        room = Room("tango-" + account("W"), "Imported")
        self.assertEqual(state_module.classify(room, TANGO_DISABLED_TEXT), "off")
        self.assertEqual(state_module.classify(room, tr(TANGO_DISABLED_TEXT)), "off", "the status as the monitor holds it (the words the user reads)")
        self.assertEqual(state_module.classify(room, status_msg(STATUS_ERROR, reason=tr(TANGO_DISABLED_TEXT))), "error", "only the exact status")
        self.assertEqual(state_module.classify(Room("demo03", "A"), status_msg(STATUS_CHECKING)), "checking", "the other rules are as they were")
        runtime = RoomRuntime()
        runtime.status = TANGO_DISABLED_TEXT
        self.monitor.runtimes[room.key] = runtime
        self.store.add(room)
        self.backend.invalidate()
        _, state = self.client.json("GET", "/api/state")
        row = next(r for r in state["rooms"] if r["key"] == room.key)
        self.assertEqual((row["kind"], row["status"]), ("off", "Tango выключен в config.json (tango.enabled)"))
        self.assertEqual(state["summary"]["off"], 2, "it counts with the rooms that are off")


    def test_a_paid_tango_show_is_a_private_row_of_the_same_kind_as_no_stream(self) -> None:
        from live_recorder.streaming.monitor import STATUS_NO_STREAM, STATUS_PRIVATE, RoomRuntime

        paid, plain, parked = Room("tango-" + account("P"), "Paid"), Room("tango-" + account("Q"), "Plain"), Room("tango-" + account("R"), "Parked", enabled=False)
        for room, status in ((paid, STATUS_PRIVATE), (plain, STATUS_NO_STREAM), (parked, STATUS_PRIVATE)):
            self.store.add(room)
            runtime = RoomRuntime()
            runtime.status = status
            runtime.topic = "PRIVATE" if status == STATUS_PRIVATE else "закрытый эфир (PRIVATE)"
            self.monitor.runtimes[room.key] = runtime
        self.backend.invalidate()
        _, state = self.client.json("GET", "/api/state")
        rows = {r["key"]: r for r in state["rooms"]}
        self.assertEqual((rows[paid.key]["kind"], rows[paid.key]["status"], rows[paid.key]["private"], rows[paid.key]["topic"]), ("nostream", "PRIVATE", True, "PRIVATE"))
        self.assertEqual((rows[plain.key]["kind"], rows[plain.key]["private"]), ("nostream", False), "the old status keeps the old label")
        self.assertEqual((rows[parked.key]["kind"], rows[parked.key]["private"]), ("off", False), "a room that is switched off is just off")
        self.assertFalse(rows["demo03"]["private"])
        online = state["summary"]["online"]
        self.assertGreaterEqual(online, 2, "a paid show counts as online")
        self.assertEqual(state_module.classify(paid, STATUS_PRIVATE), "nostream")

    def test_the_page_shows_private_instead_of_the_no_hls_label_for_a_paid_show(self) -> None:
        import shutil
        import subprocess

        store_js = self.client.request("GET", "/js/store.js", token=False)[2].decode("utf-8")
        self.assertIn('export const PRIVATE_LABEL = "PRIVATE"', store_js)
        for name in ("tiles", "drawer"):
            module = self.client.request("GET", f"/js/{name}.js", token=False)[2].decode("utf-8")
            self.assertIn("kindLabel(r)", module, name)
            self.assertNotIn("KIND_LABEL[r.kind]", module, f"{name} must not bypass the PRIVATE label")
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        for name in ("store", "tiles", "drawer"):
            checked = subprocess.run([node, "--check", str(STATIC_DIR / "js" / f"{name}.js")], capture_output=True, text=True, timeout=30, encoding="utf-8")
            self.assertEqual(checked.returncode, 0, checked.stderr)
        script = (
            "globalThis.document = { querySelector: (selector) => ({ content: selector.includes('lang') ? 'ru' : 't' }) };"  # (the page of a program in Russian)
            " const { kindLabel, FILTERS, isLive } = await import(process.argv[1]);"
            " const paid = { kind: 'nostream', status: 'PRIVATE', private: true };"
            " const online = FILTERS.find((f) => f[0] === 'online')[2];"
            " console.log(JSON.stringify([kindLabel(paid), kindLabel({ kind: 'nostream', status: 'ОНЛАЙН — поток недоступен' }),"
            " kindLabel({ kind: 'recording' }), kindLabel({ kind: 'weird', status: 'x' }), online(paid), isLive(paid)]));"
        )
        done = subprocess.run([node, "--input-type=module", "-e", script, (STATIC_DIR / "js" / "store.js").as_uri()], capture_output=True, text=True, timeout=30, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), ["PRIVATE", "ОНЛАЙН · НЕТ HLS", "ЗАПИСЬ", "x", True, True])

    def test_bulk_import_folder_and_program_control(self) -> None:
        self.assertEqual(self.client.json("POST", "/api/rooms/bulk", {"action": "stop"})[0], 200)
        self.assertTrue(all(not r.enabled for r in self.store.snapshot()))
        deadline = time.time() + 10
        while time.time() < deadline and any(rt.thread.is_alive() for rt in self.monitor.runtimes.values()):
            time.sleep(0.1)
        self.assertEqual(self.client.json("POST", "/api/rooms/bulk", {"action": "start"})[0], 200)
        self.assertTrue(all(r.enabled for r in self.store.snapshot()))
        self.assertEqual(self.client.json("POST", "/api/rooms/bulk", {"action": "dance"})[0], 400)
        (h.RECORDINGS / "Lika demo01").mkdir(parents=True)
        status, result = self.client.json("POST", "/api/rooms/import")
        self.assertEqual(status, 200)
        self.assertIn("demo01", [r.key for r in self.store.snapshot()])
        opened: list = []
        original = backend_module.subprocess.Popen
        backend_module.subprocess.Popen = lambda cmd, *a, **k: opened.append(cmd)  # type: ignore[assignment]
        try:
            self.assertEqual(self.client.json("POST", "/api/rooms/demo03/folder")[0], 200)
        finally:
            backend_module.subprocess.Popen = original  # type: ignore[assignment]
        self.assertTrue(opened[0][0].lower().endswith("explorer.exe"), opened[0])
        self.assertEqual(self.client.json("POST", "/api/app/restart")[0], 200)
        self.assertEqual(self.client.json("POST", "/api/app/stop")[0], 200)
        self.assertEqual(self.exits, ["restart", "stop"])

    def test_bulk_takes_an_optional_list_of_keys_for_the_rooms_a_page_shows(self) -> None:
        post = lambda body: self.client.json("POST", "/api/rooms/bulk", body)  # noqa: E731
        enabled = lambda: {r.key: r.enabled for r in self.store.snapshot()}  # noqa: E731
        status, result = post({"action": "stop", "keys": ["DEMO03", "nobody"]})
        self.assertEqual((status, result["message"]), (200, "Мониторинг выключен: комнат 1"), "an unknown key is skipped, not a 404")
        self.assertEqual(enabled(), {"demo03": False, "demo02": True, "off999": False})
        status, result = post({"action": "start", "keys": ["off999"]})
        self.assertEqual((status, result["message"]), (200, "Мониторинг включён: комнат 1"))
        self.assertEqual(enabled(), {"demo03": False, "demo02": True, "off999": True})
        status, result = post({"action": "stop", "keys": ["nobody"]})
        self.assertEqual((status, result["message"]), (200, "Мониторинг выключен: комнат 0"))
        self.assertEqual(enabled(), {"demo03": False, "demo02": True, "off999": True}, "strangers only: nothing changes")
        for keys in ("demo03", [1], ["x"] * 501):
            self.assertEqual(post({"action": "stop", "keys": keys})[0], 400, keys if not isinstance(keys, list) else len(keys))
        self.assertEqual(enabled(), {"demo03": False, "demo02": True, "off999": True})
        status, result = post({"action": "stop", "keys": []})
        self.assertEqual((status, result["message"]), (200, "Мониторинг выключен: комнат 0"), "an empty list is no room")
        self.assertEqual(enabled(), {"demo03": False, "demo02": True, "off999": True}, "nothing changes")
        self.assertEqual(post({"action": "stop"})[0], 200, "no keys at all: every room")
        self.assertEqual(enabled(), {"demo03": False, "demo02": False, "off999": False})
        self.assertEqual(post({"action": "dance", "keys": ["demo03"]})[0], 400)

    def test_the_folder_is_opened_by_the_explorer_of_windows_and_an_os_error_is_not_shown(self) -> None:
        import os

        opened: list = []
        original = backend_module.subprocess.Popen
        backend_module.subprocess.Popen = lambda cmd, *a, **k: opened.append(cmd)  # type: ignore[assignment]
        try:
            self.backend.open_folder("demo03")
        finally:
            backend_module.subprocess.Popen = original  # type: ignore[assignment]
        self.assertEqual(opened[0][0], os.path.join(os.environ["SystemRoot"], "explorer.exe"))
        self.assertTrue(os.path.isabs(opened[0][0]), "no search through the folder of the program")

        def broken(cmd, *a, **k):
            raise OSError(2, "secret operating system text")

        backend_module.subprocess.Popen = broken  # type: ignore[assignment]
        try:
            status, result = self.client.json("POST", "/api/rooms/demo03/folder")
        finally:
            backend_module.subprocess.Popen = original  # type: ignore[assignment]
        self.assertEqual(status, 500)
        self.assertNotIn("secret", json.dumps(result), result)

    def test_backlog_endpoints_without_telegram(self) -> None:
        status, data = self.client.json("GET", "/api/backlog")
        self.assertEqual(status, 200)
        self.assertEqual((data["backlog_files"], data["failed_files"]), (0, 0))
        status, result = self.client.json("POST", "/api/backlog/send")
        self.assertEqual(status, 200)

    def test_log_tail(self) -> None:
        log = Path(SANDBOX / "logs" / "live_recorder.log")
        log.parent.mkdir(parents=True, exist_ok=True)
        old = self.backend.logs
        self.backend.logs = LogReader(log)
        try:
            log.write_text("\n".join(f"2026-10-19 12:00:{i % 60:02d}.000 | info     | t | строка {i}" for i in range(500)), encoding="utf-8")
            _, data = self.client.json("GET", "/api/log?lines=5")
            self.assertEqual(len(data["lines"]), 5)
            self.assertTrue(data["lines"][-1].endswith("строка 499"))
            _, data = self.client.json("GET", "/api/log?lines=abc")
            self.assertEqual(len(data["lines"]), 200)
            _, data = self.client.json("GET", "/api/log?lines=99999")
            self.assertEqual(len(data["lines"]), 500)
            self.backend.logs = LogReader(log.with_name("missing.log"))
            _, data = self.client.json("GET", "/api/log")
            self.assertEqual(data["lines"], [])
        finally:
            self.backend.logs = old

    # ---- favorites, several rooms at once, the log with filters, the files of a room ----------------------------
    def test_favorites_are_marked_saved_and_used_to_switch_monitoring(self) -> None:
        status, result = self.client.json("POST", "/api/rooms/favorite", {"keys": ["DEMO03"], "favorite": True})
        self.assertEqual(status, 200, result)
        self.assertIn("в избранном", result["message"])
        self.assertTrue(next(r for r in self.store.snapshot() if r.key == "demo03").favorite)
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual([r["key"] for r in state["rooms"] if r["favorite"]], ["demo03"])
        saved = json.loads(self.store.path.read_text(encoding="utf-8"))
        self.assertEqual([item for item in saved if item.get("favorite")], [{"id": "demo03", "name": "Bravo", "favorite": True}])
        self.assertNotIn("favorite", next(item for item in saved if item["id"] == "demo02"), "rooms without a star are written as before")
        self.assertTrue(next(r for r in RoomStore(self.store.path).snapshot() if r.key == "demo03").favorite, "it survives a restart")
        # only the favorites: the others are switched off, the favorite stays on
        status, result = self.client.json("POST", "/api/rooms/favorites", {"mode": "only"})
        self.assertEqual(status, 200, result)
        self.assertIn("выключено остальных: 1", result["message"])
        self.assertEqual({r.key: r.enabled for r in self.store.snapshot()}, {"demo03": True, "demo02": False, "off999": False})
        # a parked favorite is switched on, the others are left as they are
        self.client.json("POST", "/api/rooms/favorite", {"keys": ["off999"], "favorite": True})
        status, result = self.client.json("POST", "/api/rooms/favorites", {"mode": "enable"})
        self.assertIn("включено избранных: 1", result["message"])
        self.assertEqual({r.key: r.enabled for r in self.store.snapshot()}, {"demo03": True, "demo02": False, "off999": True})
        status, result = self.client.json("POST", "/api/rooms/favorites", {"mode": "enable"})
        self.assertEqual(result["message"], "Ничего менять не пришлось")
        # the stars come off for several rooms at once
        status, result = self.client.json("POST", "/api/rooms/favorite", {"keys": ["demo03", "off999", "demo02"], "favorite": False})
        self.assertEqual(result["message"], "Из избранного убрано: 2")
        self.assertEqual(self.client.json("POST", "/api/rooms/favorites", {"mode": "only"})[0], 400, "no favorites left")

    def test_favorites_refuse_what_makes_no_sense(self) -> None:
        post = lambda path, body: self.client.json("POST", path, body)[0]  # noqa: E731
        self.assertEqual(post("/api/rooms/favorite", {"keys": [], "favorite": True}), 400)
        self.assertEqual(post("/api/rooms/favorite", {"keys": "demo03", "favorite": True}), 400)
        self.assertEqual(post("/api/rooms/favorite", {"keys": [1], "favorite": True}), 400)
        self.assertEqual(post("/api/rooms/favorite", {"keys": ["demo03"], "favorite": "yes"}), 400)
        self.assertEqual(post("/api/rooms/favorite", {"keys": ["nobody"], "favorite": True}), 404)
        self.assertEqual(post("/api/rooms/favorite", {"keys": ["demo03"]}), 400)
        self.assertEqual(post("/api/rooms/favorites", {"mode": "everything"}), 400)
        self.assertEqual(post("/api/rooms/favorites", {}), 400)
        self.assertFalse(any(r.favorite for r in self.store.snapshot()))
        self.backend.shutting_down = True
        self.assertEqual(post("/api/rooms/favorite", {"keys": ["demo03"], "favorite": True}), 503, "nothing changes while the program exits")
        self.assertEqual(post("/api/rooms/favorites", {"mode": "only"}), 503)

    def test_the_pause_route_takes_a_real_boolean_and_the_state_tells_it(self) -> None:
        status, result = self.client.json("POST", "/api/recording/pause", {"paused": True})
        self.assertEqual(status, 200, result)
        self.assertIn("приостановлена", result["message"])
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual(state["hold"], {"paused": True, "disk_low": False, "reasons": ["вручную"]})
        self.assertTrue(self.app.pause.paused)
        self.assertEqual(json.loads(self.paths.pause_file.read_text(encoding="utf-8")), {"paused": True}, "it survives a restart")
        status, result = self.client.json("POST", "/api/recording/pause", {"paused": False})
        self.assertEqual(status, 200, result)
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual(state["hold"], {"paused": False, "disk_low": False, "reasons": []})

    def test_the_page_has_the_pause_button_the_banners_and_reads_the_hold_of_the_state_with_a_fallback(self) -> None:
        page = self.client.request("GET", "/", token=False)[2].decode("utf-8")
        self.assertIn('id="btnPause"', page)
        script = self.page_script()
        self.assertIn('"/api/recording/pause"', script, "the button calls the route")
        self.assertIn("renderPause", self.client.request("GET", "/js/poll.js", token=False)[2].decode("utf-8"), "and is redrawn with the state")
        summary = self.client.request("GET", "/js/summary.js", token=False)[2].decode("utf-8")
        self.assertIn("state.hold || {}", summary, "an answer without `hold` (an older program) is read as no hold")
        self.assertIn("disk.reserve === undefined", summary, "the old low-space banner stays for a program without the guard")
        self.assertIn("held:", self.client.request("GET", "/js/store.js", token=False)[2].decode("utf-8"), "the new kind has a label")
        self.assertIn(".k-held", self.client.request("GET", "/app.css", token=False)[2].decode("utf-8"))

    def static_text(self, address: str) -> str:
        return self.client.request("GET", address, token=False)[2].decode("utf-8")

    def test_the_page_has_the_site_chips_and_the_site_is_part_of_the_one_visible_rule(self) -> None:
        page, store, toolbar = self.static_text("/"), self.static_text("/js/store.js"), self.static_text("/js/toolbar.js")
        self.assertIn('id="siteChips"', page)
        self.assertIn("siteMatches(r)", store.split("export function visible")[1], "the site chip is one of the conditions of visible()")
        self.assertIn('load("site", SITE_ALL)', store, "remembered like the other filters")
        self.assertIn("sites.length >= 2", toolbar, "the group is shown only for two sites or more")
        self.assertIn('save("site"', toolbar)
        self.assertIn('params.get("site")', self.static_text("/js/hash.js"), "and a link can carry it")
        self.assertIn("siteMatches(r)", self.static_text("/js/wall.js"), "the wall of all streams takes the site too")

    def test_the_actions_on_the_visible_rooms_always_carry_their_keys(self) -> None:
        import re

        favorites = self.static_text("/js/favorites.js")
        calls = re.findall(r'inChunks\("/api/rooms/bulk", keys, \(chunk\) => \((\{[^}]*\})', favorites)  # (every request of the chunks carries its keys)
        self.assertTrue(calls)
        for body in calls:
            self.assertIn("keys:", body, "a request without `keys` would mean every room")
        self.assertIn("if (!keys.length) return;", favorites, "nothing visible: nothing is sent")
        self.assertIn("BULK_CHUNK = 500", favorites, "more than 500 go in several requests")
        self.assertIn("askConfirm", favorites.split("async function switchVisible")[1].split("async function runFavAction")[0], "switching off asks first")
        self.assertIn('"visible_on"', favorites)
        self.assertIn('"visible_off"', favorites)

    def test_an_action_is_not_started_twice_one_question_at_a_time_and_toasts_stack(self) -> None:
        api, dialogs, toast, page = (self.static_text(a) for a in ("/js/api.js", "/js/dialogs.js", "/js/toast.js", "/"))
        self.assertIn("inFlight.has(id)", api)
        self.assertIn('setAttribute("aria-busy", "true")', api)
        self.assertIn("finally", api.split("export async function act")[1], "the busy mark is taken off in a finally")
        self.assertIn("if (dlg.open) return Promise.resolve(false);", dialogs, "a second question while one is open is a refusal, not showModal's InvalidStateError")
        self.assertIn("{ once: true }", dialogs, "the listener of the dialog does not pile up")
        self.assertIn("MAX_TOASTS = 4", toast)
        self.assertIn("3000", toast)
        self.assertIn("10000", toast)
        self.assertIn('role: bad ? "alert" : "status"', toast)
        self.assertIn('id="toasts"', page)
        self.assertNotIn('id="toast"', page, "the single toast is gone")
        self.assertIn(".toasts {", self.static_text("/app.css"))

    def test_the_add_form_can_star_the_rooms_and_the_page_shows_the_new_data_of_the_state(self) -> None:
        page, dialogs, summary = self.static_text("/"), self.static_text("/js/dialogs.js"), self.static_text("/js/summary.js")
        self.assertIn('id="addFav"', page)
        self.assertIn("favorite: $(\"addFav\").checked", dialogs)
        self.assertIn('t("about {time} left"', self.static_text("/js/telegram.js"))
        self.assertEqual(russian_page_texts()["about {time} left"], "осталось ≈ {time}")
        self.assertIn('id="pLag"', page)
        self.assertIn("usage.lag_ms", summary)
        self.assertIn("state.throttled", summary)
        self.assertIn("s.slow_parts", summary)
        self.assertIn("slow_parts", self.static_text("/js/tiles.js"))
        self.assertIn("disk.warn_below", summary, "the page takes the low-space level from the state")
        self.assertNotIn("LOW_DISK_BYTES", self.page_script(), "and has no level of its own")

    def test_the_page_warns_about_the_early_stage_without_saying_that_recording_stopped(self) -> None:
        summary = self.static_text("/js/summary.js")
        banner = summary.split("function favoritesOnlyText")[1].split("/** What may keep")[0]
        text = "Low space: only the favorite rooms are recorded. The others wait until more than {size} is free."
        self.assertIn(f't("{text}", {{ size: fmtSize(disk.favorites_only_resume) }})', banner)
        self.assertEqual(russian_page_texts()[text], "Мало места: пишутся только избранные комнаты. Остальные ждут, пока свободно не станет больше {size}.")
        for word in ("held", "paused", "closed", "приостановлен", "закрыты"):
            self.assertNotIn(word, text + russian_page_texts()[text])
        self.assertIn('list.push(["warn", favoritesOnlyText(state, disk)])', summary, "a warning, not the red banner of the reserve")
        self.assertIn("disk.favorites_only && !hold.disk_low", summary, "under the reserve the one banner of the reserve is shown")
        self.assertIn("diskHints(state, disk)", summary.split("function diskHoldText")[1].split("function favoritesOnlyText")[0], "the reserve's banner keeps its hints")

    def test_the_pause_route_refuses_what_makes_no_sense(self) -> None:
        post = lambda body: self.client.json("POST", "/api/recording/pause", body)[0]  # noqa: E731
        for body in ({}, {"paused": "true"}, {"paused": 1}, {"paused": None}, {"paused": [True]}):
            self.assertEqual(post(body), 400, body)
        self.assertFalse(self.app.pause.paused)
        self.assertEqual(self.client.json("POST", "/api/recording/pause", {"paused": True}, token=False)[0], 403, "the token is needed, like any change")
        self.assertEqual(self.client.json("GET", "/api/recording/pause")[0], 404)
        self.backend.shutting_down = True
        self.assertEqual(post({"paused": True}), 503, "nothing changes while the program exits")
        self.assertFalse(self.app.pause.paused)

    def test_several_rooms_can_be_added_at_once(self) -> None:
        text = "aaa111 bbb222,ccc333\nhttps://www.bigo.tv/ddd444 demo03 !! aaa111"
        status, result = self.client.json("POST", "/api/rooms/add", {"input": text, "name": "Ignored"})
        self.assertEqual(status, 200, result)
        self.assertIn("Добавлено комнат: 4", result["message"])
        self.assertIn("Уже были в списке: 1", result["message"])
        self.assertIn("Не добавлены: !!", result["message"])
        rooms = {r.key: r for r in self.store.snapshot()}
        for key in ("aaa111", "bbb222", "ccc333", "ddd444"):
            self.assertEqual(rooms[key].name, "", "one name cannot belong to four rooms")
            self.assertIn(key, self.monitor.runtimes, "monitoring of each started")
        self.assertEqual(len(rooms), 7)
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": "aaa111 bbb222"})[0], 409, "nothing new")
        status, result = self.client.json("POST", "/api/rooms/add", {"input": "!! ??"})
        self.assertEqual(status, 400)
        self.assertIn("!!", result["error"])
        too_many = " ".join(f"room{index:03d}" for index in range(101))
        self.assertEqual(self.client.json("POST", "/api/rooms/add", {"input": too_many})[0], 400)
        self.assertEqual(len(self.store.snapshot()), 7, "a request that is too long adds nothing")

    def test_rooms_can_be_added_with_a_star_and_the_flag_must_be_a_real_boolean(self) -> None:
        post = lambda body: self.client.json("POST", "/api/rooms/add", body)  # noqa: E731
        stars = lambda: {r.key: r.favorite for r in self.store.snapshot()}  # noqa: E731
        self.assertEqual(post({"input": "plain01"})[0], 200)
        self.assertEqual(post({"input": "plain02", "favorite": False})[0], 200)
        status, result = post({"input": "starred1", "favorite": True})
        self.assertEqual(status, 200, result)
        status, result = post({"input": "star02 star03 demo03", "name": "x", "favorite": True})
        self.assertEqual(status, 200, result)
        self.assertIn("Добавлено комнат: 2", result["message"])
        self.assertEqual({k: v for k, v in stars().items() if k not in ("demo02", "off999")},
                         {"demo03": False, "plain01": False, "plain02": False, "starred1": True, "star02": True, "star03": True})
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual({r["key"] for r in state["rooms"] if r["favorite"]}, {"starred1", "star02", "star03"})
        before = len(self.store.snapshot())
        for bad in ("true", 1, 0, None, ["true"], {"a": 1}, "false"):
            status, result = post({"input": "refused1", "favorite": bad})
            self.assertEqual(status, 400, bad)
            self.assertIn("favorite", result["error"])
        self.assertEqual(len(self.store.snapshot()), before, "a wrong flag adds nothing")

    def test_the_state_tells_the_level_under_which_the_page_calls_the_disk_low(self) -> None:
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual(state["disk"]["warn_below"], state_module.LOW_DISK_BYTES, "no guard in this program: the default level")
        self.assertEqual(state["disk"]["warn_below"], 20 * 10**9)

    def test_the_log_can_be_filtered_by_level_and_text(self) -> None:
        log = Path(SANDBOX / "logs" / "live_recorder.log")
        log.parent.mkdir(parents=True, exist_ok=True)
        old = self.backend.logs
        self.backend.logs = LogReader(log)
        try:
            log.write_text("\n".join([
                "  the end of a record that began before the part we read",
                "2026-10-19 12:00:00.000 | DEBUG    | t | страница комнаты",
                "2026-10-19 12:00:01.000 | INFO     | t | Статус: Bravo проверка -> ЗАПИСЬ",
                "2026-10-19 12:00:02.000 | WARNING  | t | flood wait 12 s",
                "2026-10-19 12:00:03.000 | ERROR    | t | Ошибка мониторинга комнаты X",
                "Traceback (most recent call last):",
                '  File "x.py", line 1, in <module>',
                "RuntimeError: boom",
                "2026-10-19 12:00:04.000 | info     | t | дальше",
            ]), encoding="utf-8")
            get = lambda query: self.client.json("GET", "/api/log" + query)[1]["lines"]  # noqa: E731
            everything = get("")
            self.assertEqual(len(everything), 5, "the cut piece at the start is dropped")
            self.assertTrue(everything[3].startswith("2026-10-19 12:00:03.000 | ERROR"))
            self.assertIn("RuntimeError: boom", everything[3], "a traceback stays with its record")
            self.assertEqual(len(get("?level=WARNING")), 2)
            self.assertEqual(len(get("?level=error")), 1, "the level is accepted in any case")
            self.assertIn("Traceback", get("?level=ERROR")[0])
            self.assertEqual(len(get("?level=nonsense")), 5, "an unknown level shows everything")
            self.assertEqual(len(get("?q=FLOOD")), 1)
            self.assertEqual(len(get("?q=%D0%B7%D0%B0%D0%BF%D0%B8%D1%81%D1%8C")), 1, "the search ignores the case, Russian too (запись)")
            self.assertEqual(get("?q=boom&level=WARNING")[0].count("Traceback"), 1)
            self.assertEqual(len(get("?q=boom&level=INFO")), 1)
            self.assertEqual(get("?q=nothing-like-this"), [])
            self.assertEqual(len(get("?lines=2")), 2)
            self.assertEqual(len(get("?q=.*")), 0, "the search is a plain text, not a pattern")
        finally:
            self.backend.logs = old

    def test_the_files_of_a_room_come_from_the_journal(self) -> None:
        from live_recorder.delivery.journal import UploadJournal

        self.assertEqual(self.client.json("GET", "/api/rooms/demo03/files"), (200, {"files": []}), "no journal, no files")
        self.assertEqual(self.client.json("GET", "/api/rooms/nobody/files")[0], 404)
        self.assertEqual(self.client.request("GET", "/api/rooms/demo03/files", token=False)[0], 403)
        journal = UploadJournal(Path(self.tmp.name) / "files.sqlite3")
        try:
            self.uploads.bind(journal)
            for index in range(20):
                journal.add_file(f"C:/rec/a{index:02d}.mp4", "demo03", "Bravo demo03", 1000 + index, 5000.0 + index, "pending", "m")
            journal.add_file("C:/rec/other.mp4", "demo02", "Alpha", 5, 9999.0, "pending", "m")
            journal.mark_uploaded("C:/rec/a19.mp4", 1, 2, 3)
            journal.mark_local("C:/rec/a19.mp4", "deleted")
            journal.mark_failed("C:/rec/a18.mp4", "FileReferenceExpired", None)
            _, data = self.client.json("GET", "/api/rooms/demo03/files")
            files = data["files"]
            self.assertEqual(len(files), 15, "the newest fifteen")
            self.assertEqual([f["name"] for f in files[:3]], ["a19.mp4", "a18.mp4", "a17.mp4"], "newest first")
            self.assertEqual((files[0]["state"], files[0]["local"], files[0]["size"]), ("uploaded", "deleted", 1019))
            self.assertEqual((files[1]["state"], files[1]["error"]), ("failed", "FileReferenceExpired"))
            self.assertNotIn("other.mp4", [f["name"] for f in files], "only this room's files")
            journal.close()
            self.assertEqual(self.client.json("GET", "/api/rooms/demo03/files")[1], {"files": []}, "a journal closed by the exit gives nothing")
        finally:
            self.uploads.bind(None)
            try:
                journal.close()
            except Exception:
                pass

    # ---- pictures -----------------------------------------------------------------------------------------
    def test_another_site_cannot_ask_for_pictures(self) -> None:
        original = self.backend.covers.fetch
        self.backend.covers.fetch = lambda url, referer="": covers_module._Thumb(url, time.monotonic(), PNG, "image/png")  # type: ignore[method-assign]
        try:
            self.monitor.runtimes["demo03"].cover = "https://esx.bigo.sg/x.jpg"
            for site, expected in (("cross-site", 403), ("same-site", 403), ("same-origin", 200), ("none", 200), (None, 200)):
                headers = {"Sec-Fetch-Site": site} if site else {}
                status = self.client.request("GET", "/api/thumb/demo03", token=False, headers=headers)[0]
                self.assertEqual(status, expected, site)
        finally:
            self.backend.covers.fetch = original  # type: ignore[method-assign]

    def test_several_tabs_asking_at_once_make_one_request(self) -> None:
        calls: list[str] = []

        def slow_fetch(url: str, referer: str = "") -> covers_module._Thumb:
            calls.append(url)
            time.sleep(0.5)
            return covers_module._Thumb(url, time.monotonic(), PNG, "image/png")

        original = self.backend.covers.fetch
        self.backend.covers.fetch = slow_fetch  # type: ignore[method-assign]
        try:
            self.monitor.runtimes["demo03"].cover = "https://esx.bigo.sg/x.jpg"
            room = self.backend.room_by_key("demo03")
            results: list = []
            threads = [threading.Thread(target=lambda: results.append(self.backend.thumbnail(room))) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(results), 5)
            self.assertTrue(all(result == (PNG, "image/png") for result in results))
        finally:
            self.backend.covers.fetch = original  # type: ignore[method-assign]

    def test_the_picture_fetcher_takes_images_only_and_never_goes_through_a_proxy(self) -> None:
        import types as pytypes
        import urllib.request

        # An explicit empty ProxyHandler keeps urllib from adding its default one, which reads HTTPS_PROXY from the
        # environment; an empty handler registers nothing itself, so no ProxyHandler may be left in the opener.
        self.assertFalse(any(isinstance(handler, urllib.request.ProxyHandler) for handler in self.backend.covers.opener.handlers))

        class Answer:
            def __init__(self, content_type: str, data: bytes) -> None:
                self.headers = pytypes.SimpleNamespace(get_content_type=lambda: content_type)
                self._data = data

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, size: int) -> bytes:
                return self._data[:size]

        original = self.backend.covers.opener
        try:
            for content_type, failed in (("image/png", False), ("image/jpeg", False), ("image/svg+xml", True), ("text/html", True)):
                self.backend.covers.opener = pytypes.SimpleNamespace(open=lambda request, timeout=0, _t=content_type: Answer(_t, PNG))
                self.assertEqual(self.backend.covers.fetch("https://8.8.8.8/x").failed, failed, content_type)
        finally:
            self.backend.covers.opener = original

    def test_thumbnails_are_proxied_cached_and_only_for_known_rooms(self) -> None:
        calls: list[str] = []

        def fake_fetch(url: str, referer: str = "") -> covers_module._Thumb:
            calls.append(url)
            return covers_module._Thumb(url, time.monotonic(), PNG, "image/png")

        original = self.backend.covers.fetch
        self.backend.covers.fetch = fake_fetch  # type: ignore[method-assign]
        try:
            self.assertEqual(self.client.request("GET", "/api/thumb/demo03", token=False)[0], 404, "no picture known yet")
            self.monitor.runtimes["demo03"].cover = "https://esx.bigo.sg/na/live_pic/x_2.jpg?type=20"
            status, headers, data = self.client.request("GET", "/api/thumb/demo03", token=False)
            self.assertEqual((status, headers["Content-Type"], data), (200, "image/png", PNG))
            self.client.request("GET", "/api/thumb/demo03", token=False)
            self.assertEqual(len(calls), 1, "second request is served from the cache")
            self.monitor.runtimes["demo03"].cover = "https://esx.bigo.sg/na/live_pic/other_2.jpg"
            self.client.request("GET", "/api/thumb/demo03", token=False)
            self.assertEqual(len(calls), 2, "a new picture address is fetched")
            self.assertEqual(self.client.request("GET", "/api/thumb/nobody", token=False)[0], 404)
            self.assertEqual(self.client.request("GET", "/api/thumb/demo03", token=False, host="evil.example")[0], 403)
        finally:
            self.backend.covers.fetch = original  # type: ignore[method-assign]

    def test_failed_pictures_are_remembered_for_a_while(self) -> None:
        calls: list[str] = []
        original = self.backend.covers.fetch
        self.backend.covers.fetch = lambda url, referer="": calls.append(url) or covers_module._Thumb(url, time.monotonic(), failed=True)  # type: ignore[method-assign]
        try:
            self.monitor.runtimes["demo03"].cover = "https://esx.bigo.sg/x.jpg"
            for _ in range(3):
                self.assertEqual(self.client.request("GET", "/api/thumb/demo03", token=False)[0], 404)
            self.assertEqual(len(calls), 1)
        finally:
            self.backend.covers.fetch = original  # type: ignore[method-assign]

    def test_only_public_https_addresses_are_ever_fetched(self) -> None:
        for bad in ("http://8.8.8.8/x.jpg", "https://127.0.0.1/x.jpg", "https://10.1.2.3/x", "https://192.168.0.5/x",
                    "https://169.254.169.254/latest", "https://[::1]/x", "file:///c:/x", "ftp://8.8.8.8/x", "", "https:///x"):
            self.assertFalse(covers_module.public_https_url(bad), bad)
        self.assertTrue(covers_module.public_https_url("https://8.8.8.8/x.jpg"))
        self.assertTrue(self.backend.covers.fetch("https://127.0.0.1:1/x.jpg").failed)

    def test_an_address_with_a_user_name_or_another_port_is_never_fetched(self) -> None:
        for bad in ("https://user:pw@8.8.8.8/x.jpg", "https://user@8.8.8.8/x.jpg", "https://8.8.8.8:8443/x.jpg",
                    "https://8.8.8.8:80/x.jpg", "https://8.8.8.8:99999/x.jpg", "https://8.8.8.8:x/x.jpg"):
            self.assertFalse(covers_module.public_https_url(bad), bad)
        self.assertTrue(covers_module.public_https_url("https://8.8.8.8:443/x.jpg"))

    def test_a_failure_of_the_http_protocol_is_a_missing_picture_not_an_error(self) -> None:
        import http.client
        import types as pytypes

        original = self.backend.covers.opener
        try:
            for error in (http.client.BadStatusLine("junk"), http.client.IncompleteRead(b"ab", 5), http.client.InvalidURL("bad"),
                          http.client.RemoteDisconnected("gone")):
                def refuse(request, timeout=0, _error=error):
                    raise _error

                self.backend.covers.opener = pytypes.SimpleNamespace(open=refuse)
                self.assertTrue(self.backend.covers.fetch("https://8.8.8.8/x").failed, type(error).__name__)
        finally:
            self.backend.covers.opener = original

    def test_the_address_that_is_really_connected_to_is_checked_too(self) -> None:
        import ssl
        from unittest import mock

        class FakeSocket:
            def __init__(self, peer: str) -> None:
                self.peer, self.closed, self.sent = peer, False, 0

            def getpeername(self):
                return (self.peer, 443)

            def close(self) -> None:
                self.closed = True

            def sendall(self, data) -> None:
                self.sent += len(data)

        # the name resolved to a public address when it was checked, and to a private one when it was connected to
        private, public = FakeSocket("192.168.0.7"), FakeSocket("8.8.4.4")
        with mock.patch.object(covers_module.socket, "create_connection", return_value=private):
            with self.assertRaises(covers_module.PrivatePeerError):
                covers_module._PublicHTTPSConnection("rebinding.example").connect()
        self.assertTrue(private.closed)
        loopback = FakeSocket("::ffff:127.0.0.1")
        with mock.patch.object(covers_module.socket, "create_connection", return_value=loopback):
            with self.assertRaises(covers_module.PrivatePeerError):
                covers_module._PublicHTTPSConnection("rebinding.example").connect()
        self.assertTrue(loopback.closed)
        with mock.patch.object(covers_module.socket, "create_connection", return_value=public):
            self.assertIs(covers_module._connect_to_public_peer(("fine.example", 443)), public)
        self.assertFalse(public.closed)
        # through the real opener of the cache: the picture fails, and no handshake is ever started with the private address
        again = FakeSocket("10.0.0.5")
        cache = covers_module.CoverCache("agent")
        with mock.patch.object(covers_module, "public_https_url", return_value=True), \
                mock.patch.object(covers_module.socket, "create_connection", return_value=again), \
                mock.patch.object(ssl.SSLContext, "wrap_socket", side_effect=AssertionError("the handshake must not begin")):
            self.assertTrue(cache.fetch("https://rebinding.example/x.jpg").failed)
        self.assertTrue(again.closed)
        self.assertEqual(again.sent, 0)

    def test_probe_results_feed_the_pictures(self) -> None:
        room = self.store.snapshot()[0]
        original = self.monitor.probe
        self.monitor.probe = h.StubProbe(lambda r: ProbeResult(False, None, cover="https://esx.bigo.sg/c.jpg", topic="", nick=""))
        try:
            self.monitor.check_now(room)
            deadline = time.time() + 10
            while time.time() < deadline and not self.monitor.meta_for(room)[0]:
                time.sleep(0.1)
            self.assertEqual(self.monitor.meta_for(room)[0], "https://esx.bigo.sg/c.jpg")
        finally:
            self.monitor.probe = original

    # ---- the settings window -----------------------------------------------------------------------------------
    TRAP_TOKEN = "TRAP_TOKEN_123"
    TRAP_HASH = "TRAP_HASH_456"

    def trap_config(self, **sections) -> bytes:
        """A config.json with made-up secrets in the place of the program's own (the test's folder), written the way the real one is."""
        document = {
            "output_root": "D:/trap/recordings",
            "telegram": {"enabled": True, "chat_id": -1001234567890, "api_id": 12345, "api_hash": self.TRAP_HASH, "workers": 2},
            "bot": {"enabled": True, "token": f"123456789:{self.TRAP_TOKEN}_{'x' * 20}", "owner_id": 42, "notify": True},
            "disk": {"min_free_gb": 20, "resume_margin_gb": 10},
            **sections,
        }
        data = (json.dumps(document, indent=2, ensure_ascii=False).replace("\n", "\r\n") + "\r\n").encode("utf-8")
        self.paths.settings_file.write_bytes(data)
        return data

    def no_trap(self, *texts) -> None:
        for text in texts:
            text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
            self.assertNotIn(self.TRAP_TOKEN, text)
            self.assertNotIn(self.TRAP_HASH, text)

    def settings_field(self, answer: dict, key: str) -> dict:
        return next(f for g in answer["groups"] for f in g["fields"] if f["key"] == key)

    def test_the_settings_are_served_to_the_page_with_the_token_and_without_a_secret(self) -> None:
        self.trap_config()
        seen: list[str] = []

        class Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                seen.append(record.getMessage())

        handler, log, level = Collect(), logging.getLogger("live_recorder"), logging.getLogger("live_recorder").level
        log.addHandler(handler)
        log.setLevel(logging.DEBUG)
        try:
            status, answer = self.client.json("GET", "/api/settings")
            self.assertEqual(status, 200)
            self.no_trap(json.dumps(answer, ensure_ascii=False))
            self.assertEqual(self.settings_field(answer, "disk.min_free_gb")["value"], 20)
            self.assertEqual(self.settings_field(answer, "telegram.workers")["value"], 2)
            self.assertEqual(self.settings_field(answer, "web.max_previews")["default"], 8)
            self.assertTrue(self.settings_field(answer, "bot.notify")["editable"])
            self.assertEqual((answer["restart_pending"], answer["exists"], answer["problem"]), (False, True, ""))
            self.assertEqual({f["key"] for g in answer["groups"] for f in g["fields"]}, {f.key for f in SETTING_FIELDS})
            # every kind of refusal, too
            failures = [
                self.client.request("POST", "/api/settings", {"version": answer["version"], "changes": {"bot.token": self.TRAP_TOKEN}}),
                self.client.request("POST", "/api/settings", {"version": answer["version"], "changes": {"telegram.api_hash": self.TRAP_HASH}}),
                self.client.request("POST", "/api/settings", {"version": answer["version"], "changes": {"nope": 1}}),
                self.client.request("POST", "/api/settings", {"version": answer["version"], "changes": {"disk.min_free_gb": self.TRAP_HASH}}),
                self.client.request("POST", "/api/settings", {"version": "old", "changes": {"disk.min_free_gb": 30}}),
            ]
        finally:
            log.removeHandler(handler)
            log.setLevel(level)
        self.assertEqual([item[0] for item in failures], [400, 400, 400, 400, 409])
        for _status, _headers, data in failures:
            self.assertFalse(json.loads(data)["ok"])
            self.no_trap(data)
        self.no_trap(*seen)
        self.assertTrue(any("web:" in line for line in seen), "the request log was looked at too")

    def test_the_settings_routes_are_token_routes_and_a_save_is_a_checked_post(self) -> None:
        self.assertIs(routes.find_route("GET", "/api/settings")[0].access, routes.Access.TOKEN)
        self.assertIs(routes.find_route("POST", "/api/settings")[0].access, routes.Access.WRITE)
        self.assertEqual(self.client.request("GET", "/api/settings", token=False)[0], 403)
        self.assertEqual(self.client.request("GET", "/api/settings", host="evil.example:80")[0], 403)
        data = self.trap_config()
        body = {"version": self.client.json("GET", "/api/settings")[1]["version"], "changes": {"disk.min_free_gb": 30}}
        self.assertEqual(self.client.request("POST", "/api/settings", body, token=False)[0], 403)
        self.assertEqual(self.client.request("POST", "/api/settings", body, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.client.request("POST", "/api/settings", body, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.client.request("POST", "/api/settings", {**body, "pad": "x" * 9000})[0], 400, "a body is never larger than 8 KB")
        self.assertEqual(self.client.request("POST", "/api/settings", [1])[0], 400)
        self.assertEqual(self.paths.settings_file.read_bytes(), data, "nothing was written")
        self.backend.shutting_down = True
        status, answer = self.client.json("POST", "/api/settings", body)
        self.assertEqual(status, 503)
        self.assertEqual(self.paths.settings_file.read_bytes(), data, "no change once the exit has begun")
        self.backend.shutting_down = False

    def test_a_save_writes_only_what_was_changed_and_tells_the_new_version(self) -> None:
        data = self.trap_config()
        status, first = self.client.json("GET", "/api/settings")
        body = {"version": first["version"], "changes": {"disk.min_free_gb": 30, "telegram.workers": 3, "tango.enabled": False}}
        status, answer = self.client.json("POST", "/api/settings", body)
        self.assertEqual(status, 200, answer)
        self.assertTrue(answer["ok"])
        self.assertIn("после перезапуска", answer["message"])
        self.assertTrue(answer["restart_needed"])
        self.assertEqual(answer["values"], {"disk.min_free_gb": 30, "telegram.workers": 3, "tango.enabled": False})
        self.no_trap(json.dumps(answer, ensure_ascii=False))
        saved = self.paths.settings_file.read_bytes()
        expected = json.loads(data.decode("utf-8"))
        expected["disk"]["min_free_gb"] = 30
        expected["telegram"]["workers"] = 3
        expected["tango"] = {"enabled": False}
        self.assertEqual(saved, (json.dumps(expected, indent=2, ensure_ascii=False).replace("\n", "\r\n") + "\r\n").encode("utf-8"))
        status, again = self.client.json("GET", "/api/settings")
        self.assertEqual((again["version"], again["restart_pending"]), (answer["version"], True))
        self.assertNotEqual(first["version"], answer["version"])
        self.assertEqual(self.settings_field(again, "disk.min_free_gb")["value"], 30)
        # the same request again (a double click): the file is not what it saw any more
        status, twice = self.client.json("POST", "/api/settings", body)
        self.assertEqual(status, 409)
        self.assertIn("обновите окно", twice["error"])
        self.assertEqual(self.paths.settings_file.read_bytes(), saved)
        self.assertEqual(self.exits, [], "saving does not restart the program: the page asks for that on its own")

    def test_a_refusal_names_the_setting_and_changes_nothing(self) -> None:
        data = self.trap_config()
        version = self.client.json("GET", "/api/settings")[1]["version"]
        for changes, key in (
            ({"bot.token": "x"}, "bot.token"), ({"web.port": 9000}, "web.port"), ({"telegram.workers": 9}, "telegram.workers"),
            ({"tango.enabled": 1}, "tango.enabled"), ({"disk.favorites_only_free_gb": 5}, "disk.favorites_only_free_gb"), ({"nope": 1}, "nope"),
        ):
            with self.subTest(changes=changes):
                status, answer = self.client.json("POST", "/api/settings", {"version": version, "changes": changes})
                self.assertEqual((status, answer["ok"], answer["key"]), (400, False, key))
                self.assertTrue(answer["error"])
        for body in ({"version": version}, {"version": version, "changes": []}, {"version": version, "changes": {}}, {"changes": {"disk.min_free_gb": 30}}):
            with self.subTest(body=body):
                self.assertIn(self.client.request("POST", "/api/settings", body)[0], (400, 409))
        self.assertEqual(self.client.request("POST", "/api/settings", {"version": 5, "changes": {"disk.min_free_gb": 30}})[0], 400, "the version is a text")
        self.assertEqual(self.paths.settings_file.read_bytes(), data)

    def test_a_file_that_is_held_by_an_editor_is_a_clear_refusal(self) -> None:
        data = self.trap_config()
        version = self.client.json("GET", "/api/settings")[1]["version"]
        timing = dataclasses.replace(self.app.settings_editor.timing, replace_attempts=2, replace_pause_seconds=0)
        self.app.settings_editor.timing = timing
        with mock.patch("os.replace", side_effect=PermissionError("held")):
            status, answer = self.client.json("POST", "/api/settings", {"version": version, "changes": {"disk.min_free_gb": 30}})
        self.assertEqual(status, 423)
        self.assertIn("занят другой программой", answer["error"])
        self.assertEqual(self.paths.settings_file.read_bytes(), data)
        self.assertEqual([p.name for p in self.paths.settings_file.parent.glob("config.json.*")], [], "no temporary file is left")

    def test_without_a_file_the_window_shows_the_defaults_and_a_save_makes_the_file(self) -> None:
        self.assertFalse(self.paths.settings_file.exists())
        status, answer = self.client.json("GET", "/api/settings")
        self.assertEqual((status, answer["exists"], answer["version"]), (200, False, "missing"))
        self.assertEqual(self.settings_field(answer, "disk.min_free_gb")["value"], 20)
        status, saved = self.client.json("POST", "/api/settings", {"version": "missing", "changes": {"disk.min_free_gb": 25}})
        self.assertEqual(status, 200)
        self.assertEqual(self.paths.settings_file.read_bytes(), b'{\r\n  "disk": {\r\n    "min_free_gb": 25\r\n  }\r\n}\r\n')

    def test_a_program_without_the_editor_has_no_settings_routes(self) -> None:
        bare = WebConsole(WebSettings(port=free_port()), self.backend)
        self.assertIsNotNone(bare.start())
        try:
            client = Client(bare)
            self.assertEqual(client.request("GET", "/api/settings")[0], 404)
            self.assertEqual(client.request("POST", "/api/settings", {"version": "x", "changes": {"disk.min_free_gb": 3}})[0], 404)
        finally:
            bare.stop()

    def test_the_page_has_the_settings_window_the_restart_banner_and_asks_before_the_dangerous_ones(self) -> None:
        import re

        page = self.client.request("GET", "/", token=False)[2].decode("utf-8")
        script = self.page_script()
        self.assertIn("/js/settings.js", routes.STATIC_FILES)
        for needle in ('id="btnSettings"', "⚙ Settings", '<dialog id="dlgSettings"', 'id="formSettings"', 'id="setSave" data-i disabled', 'id="restartBanner"',
                       'id="btnRestartNow"', "They take effect after a restart", "Restart now", 'id="setReload"'):
            self.assertIn(needle, page)
        russian = russian_page_texts()
        self.assertEqual((russian["⚙ Settings"], russian["Settings saved. They take effect after a restart."], russian["Restart now"]),
                         ("⚙ Настройки", "Настройки сохранены. Вступят в силу после перезапуска.", "Перезапустить сейчас"))
        self.assertNotIn("style=", page, "the page policy allows no style attribute")
        settings_js = self.client.request("GET", "/js/settings.js", token=False)[2].decode("utf-8")
        self.assertNotIn("style=", settings_js)
        self.assertNotIn(".innerHTML", settings_js)
        self.assertIn('initSettings();', self.client.request("GET", "/js/main.js", token=False)[2].decode("utf-8"))
        self.assertIn('api("/api/settings")', script)
        self.assertIn('post("/api/settings", { version: data.version, changes })', script, "only the changed values go back, with the version that was seen")
        self.assertIn("restart_pending", script)
        self.assertIn('"telegram.delete_after_upload": {\n    when: true', settings_js.replace("\r\n", "\n"), "switching delete-after-upload on asks first")
        self.assertIn('"tango.enabled": {\n    when: false', settings_js.replace("\r\n", "\n"), "switching Tango off asks first")
        self.assertIn("askConfirm(ask.confirm())", settings_js)
        self.assertIn("min_exclusive", settings_js, "the window mirrors the bounds of the program, the open one too")
        self.assertIn("restartProgram(event.currentTarget)", settings_js, "the banner restarts through the program's own restart")
        self.assertIn("export async function restartProgram", self.client.request("GET", "/js/actions.js", token=False)[2].decode("utf-8"))
        toolbar = self.client.request("GET", "/js/toolbar.js", token=False)[2].decode("utf-8")
        self.assertIn("restartProgram(event.currentTarget)", toolbar, "the header button and the banner share one restart")
        self.assertEqual(len(re.findall(r'"/api/app/restart"', script)), 1)
        self.assertIn("error.status", script)
        self.assertIn("status: response.status", self.client.request("GET", "/js/api.js", token=False)[2].decode("utf-8"))
        for needle in ("dialog.settings", ".set-row", "input.switch", ".restart-banner"):
            self.assertIn(needle, self.client.request("GET", "/app.css", token=False)[2].decode("utf-8"))


def make_ts(path: Path, seconds: int = 4) -> None:
    import subprocess

    subprocess.run(
        [h.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=15:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "-f", "mpegts", str(path)],
        check=True,
    )


# A page for node: a program in English, a viewer who has saved nothing, elements made on demand (by id, or by createElement) that
# remember what was done to them, and the handlers the modules register (by element and by the document).
SCRIPT_PAGE = """
const store = {};
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } } });
const els = {}, docHandlers = {};
const make = (id) => ({ id, nodeType: 1, tag: 'div', textContent: '', title: '', className: '', hidden: false, dataset: {}, style: {}, children: [], attrs: {}, handlers: {},
  value: '', checked: false, disabled: false, replaced: 0, parentElement: { addEventListener() {} },
  classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
  setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k] ?? null; }, removeAttribute(k) { delete this.attrs[k]; },
  append(...c) { this.children.push(...c); }, prepend(...c) { this.children.unshift(...c); },
  replaceChildren(...c) { this.replaced += 1; this.children = c; },
  addEventListener(type, fn) { (this.handlers[type] ??= []).push(fn); }, querySelector() { return null; }, querySelectorAll() { return []; },
  closest() { return null; }, focus() {}, close() {}, showModal() {},
  get outerHTML() { return `<${this.tag} ${JSON.stringify(this.attrs)}>${this.textContent}${this.children.map((c) => c.outerHTML ?? String(c)).join('')}</${this.tag}>`; } });
globalThis.document = {
  hidden: false, title: '', documentElement: { lang: '' }, activeElement: null,
  querySelector: (s) => ({ content: s.includes('lang') ? 'en' : 'token' }), querySelectorAll: () => [],
  getElementById: (id) => (els[id] ??= make(id)), createElement: (tag) => Object.assign(make(''), { tag }),
  addEventListener(type, fn) { (docHandlers[type] ??= []).push(fn); },
};
const fetched = [];
const reply = (data) => async (path, options) => { fetched.push([path, options && options.body ? JSON.parse(options.body) : null]); return { status: 200, ok: true, json: async () => data }; };
const BASE = %s;
const load = (name) => import(BASE + name);
const quit = (value) => { console.log(JSON.stringify(value)); process.exit(0); };
"""


class DashboardScriptTests(unittest.TestCase):
    """The scripts of the page, run by node (when it is installed) with a small fake page: the modules are the real ones."""

    def node(self, script: str):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        full = (SCRIPT_PAGE % json.dumps((STATIC_DIR / "js").as_uri() + "/")) + script
        done = subprocess.run([node, "--input-type=module", "-e", full], capture_output=True, text=True, timeout=60, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_every_module_is_valid_javascript(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        for path in sorted((STATIC_DIR / "js").glob("*.js")):
            with self.subTest(path.name):
                checked = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=30, encoding="utf-8")
                self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_a_renderer_that_throws_while_a_poll_fails_does_not_freeze_the_polling(self) -> None:
        out = self.node("""
            let calls = 0;
            globalThis.fetch = async () => { calls += 1; throw new Error('down'); };
            els.banners = make('banners');
            els.banners.replaceChildren = () => { throw new Error('the banners broke'); };
            const { poll } = await load('poll.js');
            await poll().catch(() => 'threw');
            await poll().catch(() => 'threw');
            quit({ calls });
        """)
        self.assertEqual(out["calls"], 2, "the second poll asked again: the first one released its guard (and scheduled the next)")

    def test_marking_or_unmarking_more_than_500_visible_rooms_goes_in_pieces(self) -> None:
        out = self.node("""
            globalThis.fetch = reply({ ok: true });
            const s = await load('store.js'), fav = await load('favorites.js');
            s.S.state = { rooms: Array.from({ length: 1200 }, (_, i) => ({ key: 'k' + i, kind: 'offline', favorite: false, enabled: true, name: 'n', id: 'i', topic: '', nick: '' })) };
            fav.initFavorites();
            const click = (act) => els.favBody.handlers.click[0]({ target: { closest: () => ({ dataset: { act }, disabled: false }) } });
            click('mark');
            await new Promise((resolve) => setTimeout(resolve, 200));
            const marked = fetched.map(([path, body]) => [path, body.keys.length, body.favorite]);
            fetched.length = 0;
            s.S.state.rooms.forEach((r) => { r.favorite = true; });
            click('unmark');
            await new Promise((resolve) => setTimeout(resolve, 200));
            quit({ marked, unmarked: fetched.map(([path, body]) => [path, body.keys.length, body.favorite]) });
        """)
        self.assertEqual(out["marked"], [["/api/rooms/favorite", 500, True], ["/api/rooms/favorite", 500, True], ["/api/rooms/favorite", 200, True]])
        self.assertEqual([piece[1] for piece in out["unmarked"]], [500, 500, 200])
        self.assertFalse(out["unmarked"][0][2])

    def test_a_list_that_reads_the_same_is_not_rebuilt_and_a_changed_one_is(self) -> None:
        out = self.node("""
            const dom = await load('dom.js');
            const parent = make('p');
            const row = (text, title) => dom.h('span', { text, title });
            dom.setChildren(parent, [row('a', 'x'), row('b', 'y')]);
            dom.setChildren(parent, [row('a', 'x'), row('b', 'y')]);
            const same = parent.replaced;
            dom.setChildren(parent, [row('a', 'x'), row('b', 'changed')]);
            const changed = parent.replaced;
            dom.setChildren(parent, ['text', row('c', '')]);
            dom.setChildren(parent, ['text', row('c', '')]);
            quit({ same, changed, last: parent.replaced });
        """)
        self.assertEqual(out, {"same": 1, "changed": 2, "last": 3})

    def test_the_initial_of_a_name_is_a_whole_character(self) -> None:
        out = self.node("""
            const dom = await load('dom.js');
            quit(['Anna', ' bob', '\\u{1F600} smile', '\\u{1D4D0}bc', '', '  '].map(dom.initialOf));
        """)
        self.assertEqual(out, ["A", "B", "\U0001f600", "\U0001d4d0", "", ""], "an emoji is one character, not half of a surrogate pair")

    def test_a_hidden_tab_asks_for_neither_the_file_list_nor_the_log_until_it_is_shown(self) -> None:
        out = self.node("""
            globalThis.fetch = reply({ files: [], lines: [] });
            const s = await load('store.js'), files = await load('drawer-files.js'), feed = await load('feed.js');
            document.hidden = true;
            s.S.detail = 'k1';
            files.initFiles();
            files.watchFiles(true);
            feed.initFeed();
            els.tabLog.handlers.click[0]();
            const hidden = fetched.length;
            document.hidden = false;
            docHandlers.visibilitychange.forEach((fn) => fn());
            await new Promise((resolve) => setTimeout(resolve, 100));
            files.unwatchFiles();
            quit({ hidden, shown: fetched.map(([path]) => path.split('?')[0]).sort() });
        """)
        self.assertEqual(out["hidden"], 0, "nothing was asked while the tab was hidden")
        self.assertEqual(out["shown"], ["/api/log", "/api/rooms/k1/files"], "both ask once the tab is shown")

    def test_the_polls_of_the_panels_of_a_hidden_tab_and_the_unused_exports_are_gone(self) -> None:
        modules = {path.name: path.read_text(encoding="utf-8") for path in (STATIC_DIR / "js").glob("*.js")}
        imported = set()
        for text in modules.values():
            for names in re.findall(r"import\s*\{([^}]*)\}\s*from", text):
                imported.update(name.strip().split(" as ")[0] for name in names.split(",") if name.strip())
        # exported on purpose: a test puts a broken renderer in the list, reads the texts of the dialog, switches the language, reads
        # the labels and the label of a paid show (the page itself uses these inside their modules)
        kept = {"RENDERERS", "favActions", "setLang", "KIND_LABEL", "PRIVATE_LABEL", "LIVE_KINDS"}
        for name, text in modules.items():
            for exported in re.findall(r"^export (?:async )?(?:const|function|let|class) (\w+)", text, re.M):
                with self.subTest(f"{name}: {exported}"):
                    self.assertTrue(exported in imported or exported in kept, f"{exported} is exported by {name} but nobody imports it")
        self.assertNotIn(".mono", (STATIC_DIR / "app.css").read_text(encoding="utf-8"), "the rule of a class nothing uses")

    def test_the_settings_window_does_not_fail_after_a_save_that_names_a_key_it_does_not_show(self) -> None:
        text = (STATIC_DIR / "js" / "settings.js").read_text(encoding="utf-8")
        self.assertNotIn("rows.get(key).field.value", text, "an unknown key would raise a TypeError after the program had saved the changes")
        self.assertIn("result.values || {}", text)

    def test_the_tabs_and_dialogs_are_named_for_a_screen_reader(self) -> None:
        page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        ids = set(re.findall(r'\sid="([^"]+)"', page))
        for tab, panel in re.findall(r'<button[^>]*\bid="(\w+)"[^>]*role="tab"[^>]*aria-controls="(\w+)"', page):
            with self.subTest(tab):
                self.assertIn(panel, ids)
                self.assertRegex(page, rf'id="{panel}" role="tabpanel" aria-labelledby="{tab}"')
        for dialog, label in re.findall(r'<dialog id="(\w+)"[^>]*aria-labelledby="(\w+)"', page):
            self.assertIn(label, ids, dialog)
        self.assertEqual(sorted(re.findall(r'<dialog id="(\w+)"', page)), sorted(re.findall(r'<dialog id="(\w+)"[^>]*aria-labelledby=', page)), "every dialog has a name")
        for error in ("addError", "setError"):
            self.assertRegex(page, rf'id="{error}" role="alert"')
        script = "\n".join(path.read_text(encoding="utf-8") for path in (STATIC_DIR / "js").glob("*.js"))
        self.assertNotIn('$("events").hidden', script, "the panel is what is hidden, not the list inside it")


class FileReader:
    def __init__(self, data: bytes) -> None:
        self.data, self.pos, self.closed = data, 0, False

    def read(self, size: int) -> bytes:
        chunk = self.data[self.pos:self.pos + size]
        self.pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class RealtimeReader:
    """An endless live stream: ffmpeg paced in real time."""

    paced = True

    def __init__(self) -> None:
        import subprocess

        self.closed = False
        self.process = subprocess.Popen(
            [h.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", *(["-re"] if self.paced else []),
             "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15", "-f", "lavfi", "-i", "sine=frequency=440",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def read(self, size: int) -> bytes:
        return self.process.stdout.read1(size)

    def close(self) -> None:
        self.closed = True
        self.process.kill()


class FloodReader(RealtimeReader):
    """An endless stream that is not paced: it fills the buffers of a viewer that does not read within seconds."""

    paced = False


class StalledReader:
    """Says nothing, ever, until it is closed."""

    def __init__(self) -> None:
        self.closed = False
        self.gate = threading.Event()

    def read(self, size: int) -> bytes:
        self.gate.wait(60)
        return b""

    def close(self) -> None:
        self.closed = True
        self.gate.set()


class FakeStream:
    def __init__(self, reader) -> None:
        self.reader = reader

    def open(self):
        return self.reader


class PreviewTests(WebTests):
    """Live view in the browser: the stream comes out of ffmpeg as fragmented MP4."""

    def setUp(self) -> None:
        super().setUp()
        self.ts = Path(self.tmp.name) / "clip.ts"
        make_ts(self.ts)
        self.original_probe = self.backend.probe
        self.readers: list = []
        self.backend.live_views.timing = dataclasses.replace(self.backend.live_views.timing, max_sessions=2)

    def tearDown(self) -> None:
        self.backend.probe = self.original_probe
        self.backend.close_live_views()
        super().tearDown()

    def live(self, factory) -> None:
        def probe(room):
            reader = factory()
            self.readers.append(reader)
            return ProbeResult(True, FakeStream(reader))

        self.backend.probe = h.StubProbe(probe)

    def get(self, path: str, **kw):
        return self.client.request("GET", path, token=False, **kw)

    def url(self, key="demo03", mode="copy", token=None) -> str:
        return f"/api/preview/{key}?t={token if token is not None else self.console.token}&mode={mode}"

    def test_the_stream_arrives_as_fragmented_mp4(self) -> None:
        self.live(lambda: FileReader(self.ts.read_bytes()))
        status, headers, body = self.get(self.url())
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(body[4:8], b"ftyp")
        self.assertIn(b"moov", body)
        self.assertIn(b"moof", body, "fragments, not one finished file")
        self.assertIn(b"avc1", body)
        self.assertGreater(len(body), 10_000)
        self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 0, 10))
        self.assertTrue(self.readers[0].closed, "the stream reader is closed when the view ends")

    def test_compatible_mode_re_encodes(self) -> None:
        self.live(lambda: FileReader(self.ts.read_bytes()))
        status, _, body = self.get(self.url(mode="transcode"))
        self.assertEqual(status, 200)
        self.assertEqual(body[4:8], b"ftyp")
        self.assertIn(b"avc1", body)

    def test_protection(self) -> None:
        self.live(lambda: FileReader(self.ts.read_bytes()))
        self.assertEqual(self.get("/api/preview/demo03")[0], 403, "no token")
        self.assertEqual(self.get(self.url(token="wrong"))[0], 403)
        self.assertEqual(self.get(self.url(), host="evil.example")[0], 403)
        self.assertEqual(self.get(self.url("nobody"))[0], 404)
        self.assertEqual(self.client.request("HEAD", self.url(), token=False)[0], 405, "a HEAD must not start ffmpeg")
        status, headers, data = self.get(self.url(mode="evil"))
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.live_views.active, 0)
        self.assertEqual(self.readers, [], "none of those opened the stream")

    def test_no_live_stream_gives_a_readable_reason(self) -> None:
        self.backend.probe = h.StubProbe(ProbeResult(False, None))
        status, _, body = self.get(self.url())
        self.assertEqual(status, 409)
        self.assertIn("эфира нет", json.loads(body)["error"])
        _, state = self.client.json("GET", "/api/preview/demo03/status")
        self.assertIn("эфира нет", state["error"])
        self.backend.probe = h.StubProbe(ProbeResult(True, None))
        self.assertEqual(self.get(self.url())[0], 409)
        _, state = self.client.json("GET", "/api/preview/demo03/status")
        self.assertIn("не выдал", state["error"])
        self.assertEqual(self.client.request("GET", "/api/preview/demo03/status", token=False)[0], 403)

    def open_viewer(self, key: str = "demo03"):
        """A viewer that reads like a browser does: in the background, until its page goes away."""
        import threading

        conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=30)
        conn.request("GET", self.url(key), headers={"Host": f"127.0.0.1:{self.console.port}"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        got = {"bytes": 0}

        def drain() -> None:
            try:
                while True:
                    data = response.read1(65536)
                    if not data:
                        return
                    got["bytes"] += len(data)
            except OSError:
                return

        threading.Thread(target=drain, daemon=True).start()
        return response, got  # for a "Connection: close" reply the response, not the connection, owns the socket

    def test_limit_and_cleanup_when_the_page_goes_away(self) -> None:
        self.live(RealtimeReader)
        first, got1 = self.open_viewer()
        second, got2 = self.open_viewer()
        self.assertTrue(h.wait_until(lambda: got1["bytes"] > 0 and got2["bytes"] > 0, 20))
        self.assertEqual(self.backend.live_views.active, 2)
        status, headers, body = self.get(self.url("demo02"))
        self.assertEqual(status, 429)
        self.assertIn("Уже идёт", json.loads(body)["error"])
        first.close()  # the player was closed
        self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 1, 20))
        self.assertTrue(h.wait_until(lambda: self.readers[0].closed, 10), "its ffmpeg and stream reader are gone")
        self.assertTrue(h.wait_until(lambda: self.readers[0].process.poll() is not None, 10))
        second.close()
        self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 0, 20))
        self.assertTrue(all(r.closed for r in self.readers))

    def test_a_viewer_that_stops_reading_is_dropped(self) -> None:
        self.live(FloodReader)   # a paced stream would need half a minute to fill the buffers in front of the viewer
        old = self.console.timing
        self.console.timing = dataclasses.replace(old, preview_send_timeout_seconds=2.0)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=30)
            conn.request("GET", self.url(), headers={"Host": f"127.0.0.1:{self.console.port}"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            response.read(8)                       # and then never reads again, and never closes
            self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 0, 90), "the stalled view is ended by the timeout")
            self.assertTrue(self.readers[0].closed)
            conn.close()
        finally:
            self.console.timing = old

    def test_a_stalled_source_ends_the_view_by_itself(self) -> None:
        self.live(StalledReader)
        views = self.backend.live_views
        old = views.timing
        views.timing = dataclasses.replace(old, idle_seconds=1.0, watch_interval_seconds=0.2)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=30)
            conn.request("GET", self.url(), headers={"Host": f"127.0.0.1:{self.console.port}"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(self.backend.live_views.active, 1)
            self.assertEqual(response.read(), b"", "the answer ends instead of hanging for the whole half hour")
            self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 0, 10), "the slot is free again")
            self.assertTrue(h.wait_until(lambda: self.readers[0].closed, 10))
            conn.close()
        finally:
            views.timing = old

    def test_a_silent_source_does_not_outlive_the_time_limit(self) -> None:
        self.live(StalledReader)
        views = self.backend.live_views
        old = views.timing
        views.timing = dataclasses.replace(old, max_seconds=1.0, idle_seconds=1000.0, watch_interval_seconds=0.2)  # only the time limit can end it
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=30)
            conn.request("GET", self.url(), headers={"Host": f"127.0.0.1:{self.console.port}"})
            self.assertEqual(conn.getresponse().status, 200)
            self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 0, 10))
            conn.close()
        finally:
            views.timing = old

    def test_shutting_the_site_down_ends_the_views(self) -> None:
        self.live(RealtimeReader)
        conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=20)
        conn.request("GET", self.url(), headers={"Host": f"127.0.0.1:{self.console.port}"})
        self.assertEqual(conn.getresponse().status, 200)
        self.assertEqual(self.backend.live_views.active, 1)
        self.console.stop()
        self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 0, 10))
        self.assertTrue(self.readers[0].closed)
        conn.close()

    def test_a_view_ends_after_the_time_limit(self) -> None:
        self.live(RealtimeReader)
        self.backend.live_views.timing = dataclasses.replace(self.backend.live_views.timing, max_seconds=1.5)
        started = time.time()
        conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=30)
        conn.request("GET", self.url(), headers={"Host": f"127.0.0.1:{self.console.port}"})
        response = conn.getresponse()
        data = response.read()                         # reads until the server ends the stream
        self.assertLess(time.time() - started, 20)
        self.assertEqual(data[4:8], b"ftyp")
        self.assertTrue(h.wait_until(lambda: self.backend.live_views.active == 0, 10))
        conn.close()

    def test_failures_of_the_source_are_reported_not_fatal(self) -> None:
        def broken(room):
            raise RuntimeError("network down")

        self.backend.probe = h.StubProbe(broken)
        status, _, body = self.get(self.url())
        self.assertEqual(status, 502)
        self.assertEqual(self.backend.live_views.active, 0)
        self.assertEqual(self.backend.live_views._pending, 0)

    def test_the_recorded_stream_is_reused_for_the_view(self) -> None:
        calls = []
        self.backend.probe = h.StubProbe(lambda room: calls.append(room) or ProbeResult(False, None))
        stream = FakeStream(FileReader(self.ts.read_bytes()))
        self.monitor.runtimes["demo03"].stream = stream
        status, headers, body = self.get(self.url())
        self.assertEqual(status, 200)
        self.assertEqual(body[4:8], b"ftyp")
        self.assertEqual(calls, [], "no extra request to BIGO for a room that is being recorded")
        self.monitor.runtimes["demo03"].stream = None
        self.assertEqual(self.get(self.url())[0], 409, "not recorded and not live: a fresh look finds nothing")
        self.assertEqual(len(calls), 1)

    def test_state_csp_and_limits(self) -> None:
        _, state = self.client.json("GET", "/api/state")
        self.assertEqual(state["previews"], {"active": 0, "limit": 2, "clips": False})
        csp = self.client.request("GET", "/", token=False)[1]["Content-Security-Policy"]
        self.assertIn(f"media-src 'self' http://127.0.0.1:{self.console.port} http://localhost:{self.console.port}", csp)
        self.assertIn("default-src 'none'", csp)
        base = Path(self.tmp.name) / "c.json"
        base.write_text('{"web": {"max_previews": 99}}', encoding="utf-8")
        self.assertEqual(AppSettings.load(base).web.max_previews, 10)
        base.write_text('{"web": {"max_previews": 0}}', encoding="utf-8")
        self.assertEqual(AppSettings.load(base).web.max_previews, 1)
        self.assertEqual(WebSettings().max_previews, 8)
        built = h.application(self.store, self.paths, web=WebSettings(enabled=False, max_previews=5))
        self.assertEqual(built.backend.live_views.timing.max_sessions, 5, "the setting reaches the manager")
        self.assertEqual(built.backend.state()["previews"]["limit"], 5)

    def test_the_page_has_the_wall(self) -> None:
        page = self.client.request("GET", "/", token=False)[2].decode("utf-8")
        script = self.page_script()
        self.assertIn('id="btnWall"', page)
        self.assertIn('id="dlgWall"', page)
        self.assertIn("syncWall", script)
        self.assertIn("127.0.0.1", script)

    def test_the_card_offers_watching_only_while_recording(self) -> None:
        page = self.page_script()
        self.assertIn('r.kind !== "recording"', page)
        self.assertIn("media-src 'self'", self.client.request("GET", "/", token=False)[1]["Content-Security-Policy"])


for _name in [n for n in dir(WebTests) if n.startswith("test_")]:
    setattr(PreviewTests, _name, None)  # the tests of WebTests run once, in their own class


class SettingsTests(unittest.TestCase):
    def test_settings(self) -> None:
        base = Path(tempfile.mkdtemp())
        self.assertEqual(AppSettings.load(base / "none.json").web, WebSettings())
        (base / "a.json").write_text('{"telegram": {}}', encoding="utf-8")
        self.assertTrue(AppSettings.load(base / "a.json").web.enabled)
        (base / "b.json").write_text('{"web": {"enabled": false, "port": 9000, "open_browser": true}}', encoding="utf-8")
        loaded = AppSettings.load(base / "b.json").web
        self.assertEqual((loaded.enabled, loaded.port, loaded.open_browser), (False, 9000, True))
        (base / "c.json").write_text('{"web": {"host": "0.0.0.0"}}', encoding="utf-8")
        wide = AppSettings.load(base / "c.json").web
        self.assertEqual(wide.host, "127.0.0.1")
        self.assertIn("только на этом ПК", wide.note)
        (base / "d.json").write_text('{"web": {"port": 80}}', encoding="utf-8")
        bad = AppSettings.load(base / "d.json").web
        self.assertEqual(bad.port, DEFAULT_PORT)
        self.assertIn("port", bad.note)
        (base / "e.json").write_text("{broken", encoding="utf-8")
        self.assertTrue(AppSettings.load(base / "e.json").web.enabled)
        (base / "f.json").write_text('{"web": {"enabled": "false"}}', encoding="utf-8")
        quoted = AppSettings.load(base / "f.json").web
        self.assertFalse(quoted.enabled, "a value that is not a real boolean never switches a feature on")
        self.assertIn("web.enabled", quoted.note)

    def test_the_switches_of_the_site_and_of_the_cookies_must_be_real_booleans(self) -> None:
        base = Path(tempfile.mkdtemp())

        def load(content: dict) -> AppSettings:
            (base / "c.json").write_text(json.dumps(content), encoding="utf-8")
            return AppSettings.load(base / "c.json")

        for bad in ("true", "false", 1, 0, None, [], {}):
            with self.subTest(bad=bad):
                web = load({"web": {"enabled": bad}}).web
                self.assertFalse(web.enabled)
                self.assertIn("web.enabled", web.note)
                browser = load({"web": {"open_browser": bad}}).web
                self.assertFalse(browser.open_browser)
                self.assertTrue(browser.enabled, "the site itself stays as it was")
                self.assertIn("web.open_browser", browser.note)
                cookies = load({"auth": {"chrome_cookies": bad}}).auth
                self.assertFalse(cookies.chrome_cookies)
                self.assertIn("auth.chrome_cookies", cookies.note)
        self.assertTrue(load({"web": {"enabled": True, "open_browser": True}}).web.open_browser)
        self.assertEqual(load({"web": {"open_browser": True}}).web.note, "")
        self.assertEqual(load({"auth": {"chrome_cookies": True}}).auth, AuthSettings(chrome_cookies=True))
        self.assertEqual(load({}).auth, AuthSettings())
        self.assertFalse(AuthSettings().chrome_cookies, "the profile of Chrome is read only when the user asks for it")
        for content in ({}, {"auth": {}}, {"auth": "yes"}, {"auth": {"chrome_cookies": False}}):
            self.assertFalse(load(content).auth.chrome_cookies, content)
        defaults = WebSettings()
        loaded = load({"web": {}}).web
        self.assertEqual(
            (loaded.port, loaded.port_tries, loaded.max_previews, loaded.preview_clip_seconds, loaded.preview_refresh_minutes),
            (defaults.port, defaults.port_tries, defaults.max_previews, defaults.preview_clip_seconds, defaults.preview_refresh_minutes),
        )

    def test_the_server_is_ipv4_so_an_ipv6_address_is_not_accepted(self) -> None:
        base = Path(tempfile.mkdtemp())
        (base / "v6.json").write_text('{"web": {"host": "::1"}}', encoding="utf-8")
        loaded = AppSettings.load(base / "v6.json").web
        self.assertEqual(loaded.host, "127.0.0.1")
        self.assertIn("только на этом ПК", loaded.note)
        console = WebConsole(WebSettings(port=free_port()), types.SimpleNamespace())  # type: ignore[arg-type]
        self.assertEqual(console.allowed_hosts, {f"127.0.0.1:{console.port}", f"localhost:{console.port}"})

    def test_the_token_never_reaches_the_request_log(self) -> None:
        handler = object.__new__(RequestHandler)
        captured: list[str] = []
        original = handler_module.LOG.debug
        handler_module.LOG.debug = lambda message, *args: captured.append(message % args)  # type: ignore[method-assign]
        try:
            handler.log_message('"%s" %s %s', "GET /api/preview/demo03?t=SECRETTOKEN123&mode=copy HTTP/1.1", "200", "-")
            handler.log_message('"%s" %s %s', "GET /api/state HTTP/1.1", "200", "-")
        finally:
            handler_module.LOG.debug = original  # type: ignore[method-assign]
        self.assertNotIn("SECRETTOKEN123", " ".join(captured))
        self.assertIn("mode=copy", captured[0])
        self.assertIn("/api/state", captured[1])

    def test_classification(self) -> None:
        from live_recorder.streaming.monitor import (
            STATUS_ERROR, STATUS_NO_STREAM, STATUS_OFFLINE, STATUS_PRIVATE, STATUS_RECORDING, STATUS_STOPPED, status_msg,
        )

        room, parked = Room("a", "A"), Room("a", "A", enabled=False)
        self.assertEqual(state_module.classify(room, status_msg(STATUS_RECORDING)), "recording")
        self.assertEqual(state_module.classify(parked, status_msg(STATUS_RECORDING)), "recording", "still closing a recording")
        self.assertEqual(state_module.classify(parked, status_msg(STATUS_STOPPED)), "off")
        self.assertEqual(state_module.classify(room, status_msg(STATUS_ERROR, reason="x")), "error")
        self.assertEqual(state_module.classify(room, status_msg(STATUS_NO_STREAM)), "nostream")
        self.assertEqual(state_module.classify(room, status_msg(STATUS_PRIVATE)), "nostream", "a paid Tango show is online, not recorded")
        self.assertEqual(state_module.classify(parked, status_msg(STATUS_PRIVATE)), "off")
        self.assertEqual(state_module.classify(room, status_msg(STATUS_OFFLINE)), "offline")


class TuiIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_starts_the_site_shows_the_address_and_stops_it(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        paths = h.paths(tmp)
        store = RoomStore(tmp / "rooms.json")
        store.add(Room("demo03", "Bravo"))
        port = free_port()
        opened: list[str] = []
        patcher = mock.patch.object(ui_module.webbrowser, "open", lambda url, *a, **k: opened.append(url) or True)  # the stdlib's, for both
        patcher.start()
        self.addCleanup(patcher.stop)
        app = LiveRecorderApp(h.application(store, paths, web=WebSettings(port=port)))
        async with app.run_test(size=(130, 40)) as pilot:
            await pilot.pause()
            await asyncio.sleep(0.6)
            web = app.application.web
            self.assertIsNotNone(web)
            self.assertEqual(web.url, f"http://127.0.0.1:{port}/")
            self.assertIn(web.url, str(app.query_one("#subtitle").render()))
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            self.assertEqual(conn.getresponse().status, 200)
            conn.close()
            await pilot.press("w")
            await pilot.press("ц")
            await pilot.pause()
            self.assertEqual(opened, [web.url] * 2)
            # a request for exit from the site walks the same road as stop.bat
            app.application.backend._request_exit("stop")  # type: ignore[misc]
            for _ in range(100):
                await asyncio.sleep(0.1)
                if app.shutting_down:
                    break
            self.assertTrue(app.shutting_down)
            for _ in range(200):
                await asyncio.sleep(0.1)
                if app._exit:
                    break
            self.assertTrue(app._exit)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
