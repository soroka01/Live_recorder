"""One HTTP request of the dashboard: the protection checks, the answers, and the senders of files, pictures and the stream.

The endpoints themselves are the table in `routes.py`; this handler finds the row of a request, applies the protection the
row names and calls its function. The order is: the body of a POST is read (so that an answer is never lost to a reset
connection), then the Host, then the protection of the row, then the function.
"""
from __future__ import annotations

import hmac
import json
import re
import socket
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..backend import NO_SUCH_ROOM, ActionError
from ..core.logging_setup import LOG
from ..i18n import default_language, mark, set_request_language, tr
from ..live_view import LiveViewError
from .routes import DEFAULT_BODY_LIMIT, Access, Call, find_route, unknown_access
from .security import byte_range, security_headers

if TYPE_CHECKING:
    from .console import WebConsole

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = DEFAULT_BODY_LIMIT  # a JSON body of a request is never larger than this (a route may ask for more: `Route.max_body`) ...
MAX_RECEIVE_BYTES = 64 * 1024  # ... but a declared body up to this size (or the route's own limit) is read before any answer, so that the answer is not lost
LINGER_SECONDS = 1.0  # after an answer to a request whose body was not read: how long the rest of it is thrown away
LINGER_BYTES = 512 * 1024  # more than the largest body a route takes (routes.ADD_BODY_LIMIT)
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_LENGTH_DIGITS = 15  # a Content-Length with more digits than this is no length (and int() refuses 4300 of them with a ValueError)
BAD_BODY = mark("bad request body")  # the messages of the error answers: templates, shown with tr() in the language of the request
BODY_TOO_LARGE = mark("request body too large")
BAD_REQUEST = mark("bad request")
UNKNOWN_HOST = mark("unknown host")
NOT_FOUND = mark("not found")
FILES_MISSING = mark("dashboard files are missing")
CROSS_SITE = mark("cross-site request")
INVALID_TOKEN = mark("invalid token")
ORIGIN_NOT_ALLOWED = mark("origin not allowed")
_TOKEN_IN_QUERY = re.compile(r"([?&]t=)[^&\s\"]+")
_SNAPSHOT_PATH = re.compile(r"([^/]+)/(still|clip/(\d{1,16})|frame/(\d{1,3}))")


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "LiveRecorder"
    protocol_version = "HTTP/1.1"
    console: WebConsole  # set on the subclass by WebConsole.start()
    _response_started = False  # per request: something has been sent already, so a failure cannot be answered any more
    _unread = False  # per request: the body of this request was not read and is still coming

    def setup(self) -> None:
        # socketserver reads `timeout` here, once per connection: the console's timing is read at use time.
        self.timeout = self.console.timing.request_timeout_seconds
        super().setup()

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        # Only the changes and the failures: the polls of the page and the pictures would drown the log it shows.
        try:
            failed = int(code) >= 400
        except (TypeError, ValueError):
            failed = True
        if self.command == "POST" or failed:
            super().log_request(code, size)

    def send_response(self, code: int, message: str | None = None) -> None:
        self._response_started = True
        super().send_response(code, message)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # The request line of a live view carries the token (a <video> cannot send a header), and the log is served to
        # the page too: the token is cut out.
        LOG.debug("web: " + format, *(_TOKEN_IN_QUERY.sub(r"\1…", item) if isinstance(item, str) else item for item in args))

    # --- answers ---------------------------------------------------------------------------------------------
    def respond(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in {"Cache-Control": "no-store", **security_headers(self.console.port), **(extra or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def respond_json(self, status: int, payload: Any) -> None:
        self.respond(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def respond_error(self, status: int, message: str, details: dict[str, Any] | None = None) -> None:
        close = self.command == "POST" or self._unread
        if close:
            self.close_connection = True  # the request body may be unread: never reuse this connection
        self.respond(
            status, json.dumps({"ok": False, "error": message, **(details or {})}, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8", {"Connection": "close"} if close else None,
        )
        if self._unread:
            self._linger()

    def _linger(self) -> None:
        """Closing a socket that still has unread request bytes makes Windows reset the connection, and the browser loses the
        answer that was just sent. So: say that nothing more will be sent, and throw away what is still coming (briefly)."""
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            return
        deadline, thrown = time.monotonic() + LINGER_SECONDS, 0
        while thrown < LINGER_BYTES and (left := deadline - time.monotonic()) > 0:
            try:
                self.connection.settimeout(min(0.2, left))
                chunk = self.connection.recv(64 * 1024)
            except TimeoutError:
                continue
            except OSError:
                return
            if not chunk:
                return
            thrown += len(chunk)

    # --- protection ------------------------------------------------------------------------------------------
    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "").lower() in self.console.allowed_hosts

    def _token_ok(self) -> bool:
        supplied = self.headers.get("X-Live-Token") or ""
        return hmac.compare_digest(supplied.encode("utf-8"), self.console.token.encode("utf-8"))

    def _query_token_ok(self, query: dict[str, list[str]]) -> bool:
        supplied = (query.get("t") or [""])[0]
        return hmac.compare_digest(supplied.encode("utf-8"), self.console.token.encode("utf-8"))

    def _fetch_site_ok(self) -> bool:
        """A browser says where a request comes from; anything but this very page (or the address bar) is refused."""
        fetch_site = self.headers.get("Sec-Fetch-Site")
        return not fetch_site or fetch_site in ("same-origin", "none")

    def _same_origin_ok(self) -> bool:
        if not self._fetch_site_ok():
            return False
        origin = self.headers.get("Origin")
        if origin:
            return origin.lower() in {f"http://{host}" for host in self.console.allowed_hosts}
        return True

    def _receive_body(self, limit: int = MAX_RECEIVE_BYTES) -> tuple[bytes, tuple[int, str] | None]:
        """The declared body of a request, read in full when it is a plain length up to `limit`. Otherwise (a
        chunked body, a length that is not a number, one that is too large) nothing is read: the request gets its answer
        (status, message) and `_unread` makes the answer a closing one that survives the bytes still on their way."""
        if self.headers.get("Transfer-Encoding") is not None:
            self._unread = True
            return b"", (HTTPStatus.BAD_REQUEST, tr(BAD_BODY))
        text = (self.headers.get("Content-Length") or "0").strip()
        if not (text.isascii() and text.isdecimal()) or len(text) > MAX_LENGTH_DIGITS:
            self._unread = True
            return b"", (HTTPStatus.BAD_REQUEST, tr(BAD_BODY))
        length = int(text)
        if length > limit:
            self._unread = True
            return b"", (413, tr(BODY_TOO_LARGE))
        data = self.rfile.read(length) if length else b""
        if len(data) < length:  # the client went away in the middle of the body
            self.close_connection = True
            return b"", (HTTPStatus.BAD_REQUEST, tr(BAD_BODY))
        return data, None

    def _declares_body(self) -> bool:
        """Whether a request that is not a POST says it has a body (a chunked one, or a length that is not 0): nothing reads it."""
        if self.headers.get("Transfer-Encoding") is not None:
            return True
        return (self.headers.get("Content-Length") or "0").strip() not in ("", "0")

    def _parse_body(self, raw: bytes, limit: int = MAX_BODY_BYTES) -> dict[str, Any] | None:
        if not raw:
            return {}
        if len(raw) > limit or not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _refusal(self, access: Access, query: dict[str, list[str]]) -> str | None:
        """Why a request lacks the protection a row names (the message of the 403 answer), or None if it has it."""
        if access is Access.SITE:  # an <img> on another site must not learn which rooms are watched here
            return None if self._fetch_site_ok() else tr(CROSS_SITE)
        if access is Access.QUERY_TOKEN:
            return None if self._query_token_ok(query) else tr(INVALID_TOKEN)
        if access is Access.TOKEN:
            return None if self._token_ok() else tr(INVALID_TOKEN)
        if access is Access.WRITE:
            if not self._token_ok():
                return tr(INVALID_TOKEN)
            if not self._fetch_site_ok():
                return tr(CROSS_SITE)
            return None if self._same_origin_ok() else tr(ORIGIN_NOT_ALLOWED)
        return None

    # --- dispatch --------------------------------------------------------------------------------------------
    def do_HEAD(self) -> None:  # noqa: N802
        self._serve()

    def do_GET(self) -> None:  # noqa: N802
        self._serve()

    def do_POST(self) -> None:  # noqa: N802
        self._serve()

    def _serve(self) -> None:
        self._response_started = self._unread = False
        # The page says which language its viewer chose (`X-Lang`); a request without a (known) one gets the program's. A server thread
        # serves every request of a keep-alive connection, so the language is set at the start of EACH request and taken off at its end:
        # nothing built for one viewer is ever in the language of the previous request of the connection.
        set_request_language(self.headers.get("X-Lang"))
        try:
            self._dispatch()
        except (ConnectionError, TimeoutError):
            raise  # the browser went away: the server's handler logs it quietly
        except Exception:
            LOG.exception("Web dashboard: unhandled error while handling the request %s", _TOKEN_IN_QUERY.sub(r"\1…", self.path[:200]))
            if self._response_started:
                self.close_connection = True  # half an answer is on the wire: the connection cannot be reused
                return
            self.respond_error(HTTPStatus.INTERNAL_SERVER_ERROR, tr("internal error, details are in the log"))
        finally:
            set_request_language(None)

    def _dispatch(self) -> None:
        # A POST body is read first, whatever the answer will be: an answer sent while the request is still coming in is
        # lost when the connection is closed on unread bytes.
        try:
            parts: urllib.parse.SplitResult | None = urllib.parse.urlsplit(self.path)
        except ValueError:
            parts = None
        found = find_route(self.command, parts.path) if parts is not None else None
        route_limit = found[0].max_body if found else MAX_BODY_BYTES  # (what a route takes decides how much of its body is read first)
        raw, body_problem = self._receive_body(max(MAX_RECEIVE_BYTES, route_limit)) if self.command == "POST" else (b"", None)
        if self.command != "POST" and self._declares_body():  # (a body nobody reads would be taken for the next request of the connection)
            self._unread = True
            return self.respond_error(HTTPStatus.BAD_REQUEST, tr(BAD_REQUEST))
        if not self._host_ok():
            return self.respond_error(HTTPStatus.FORBIDDEN, tr(UNKNOWN_HOST))
        if parts is None:
            return self.respond_error(HTTPStatus.BAD_REQUEST, tr(BAD_REQUEST))
        path = parts.path
        query = urllib.parse.parse_qs(parts.query)
        access = found[0].access if found else unknown_access(self.command, path)
        refusal = self._refusal(access, query)
        if refusal:
            return self.respond_error(HTTPStatus.FORBIDDEN, refusal)
        body: dict[str, Any] = {}
        if access is Access.WRITE:
            if body_problem is not None:
                return self.respond_error(*body_problem)
            read = self._parse_body(raw, route_limit)
            if read is None:
                return self.respond_error(HTTPStatus.BAD_REQUEST, tr(BAD_BODY))
            body = read
        if found is None:
            return self.respond_error(HTTPStatus.NOT_FOUND, tr(NOT_FOUND))
        route, match = found
        call = Call(self, match, query, body)
        try:
            message = route.handler(call)
        except ActionError as exc:
            return self.respond_error(exc.status, str(exc), exc.details)
        except (ConnectionError, TimeoutError):
            raise
        except Exception:
            LOG.exception("Web dashboard: error while running %s", path)
            if self._response_started:
                self.close_connection = True
                return
            return self.respond_error(HTTPStatus.INTERNAL_SERVER_ERROR, tr("internal error, details are in the log"))
        if self.command == "POST":
            self.respond_json(HTTPStatus.OK, {"ok": True, **({"message": message} if isinstance(message, str) else message)})

    # --- files, pictures and the stream --------------------------------------------------------------------------
    def send_index(self) -> None:
        try:
            page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        except OSError:
            return self.respond_error(HTTPStatus.INTERNAL_SERVER_ERROR, tr(FILES_MISSING))
        # The page learns the program's language here: it shows it until its viewer chooses another one (which the page remembers).
        page = page.replace("__TOKEN__", self.console.token).replace("__LANG__", default_language())
        self.respond(HTTPStatus.OK, page.encode("utf-8"), "text/html; charset=utf-8")

    def send_static(self, path: str, content_type: str) -> None:
        try:
            body = (STATIC_DIR / path.lstrip("/")).read_bytes()
        except OSError:
            return self.respond_error(HTTPStatus.NOT_FOUND, tr(NOT_FOUND))
        self.respond(HTTPStatus.OK, body, content_type)

    def send_preview(self, key: str, query: dict[str, list[str]]) -> None:
        """The live picture of a room as a never-ending fragmented MP4 (a <video> cannot send the token header)."""
        room = self.console.backend.room_by_key(key)
        if room is None:
            return self.respond_error(HTTPStatus.NOT_FOUND, tr(NO_SUCH_ROOM))
        try:
            preview = self.console.backend.open_preview(room, (query.get("mode") or ["copy"])[0])
        except LiveViewError as exc:
            return self.respond_error(exc.status, str(exc))
        self.close_connection = True
        try:
            self.connection.settimeout(self.console.timing.preview_send_timeout_seconds)
            self.send_response(HTTPStatus.OK)
            for name, value in {"Content-Type": "video/mp4", "Cache-Control": "no-store", "Connection": "close", **security_headers(self.console.port)}.items():
                self.send_header(name, value)
            self.end_headers()
            while not preview.expired:
                data = preview.read()
                if not data:
                    break
                self.wfile.write(data)
                self.wfile.flush()
        except OSError:
            pass  # the page closed the player
        finally:
            preview.close()

    def send_snapshot(self, rest: str) -> None:
        """A picture or the clip of a room, made from its stream (the pictures are read whole and the file is closed at
        once: a file that a handler holds open cannot be replaced by the next picture on Windows)."""
        match = _SNAPSHOT_PATH.fullmatch(rest)
        if match is None:
            return self.respond_error(HTTPStatus.NOT_FOUND, tr(NOT_FOUND))
        key, what = match.group(1), match.group(2).split("/")[0]
        number = int(match.group(3) or match.group(4) or 0)
        path = self.console.backend.snapshot_file(key, what, number)
        if path is None:
            return self.respond_error(HTTPStatus.NOT_FOUND, tr(NOT_FOUND))
        try:
            with path.open("rb") as handle:
                body = handle.read(MAX_SNAPSHOT_BYTES + 1)
        except OSError:
            return self.respond_error(HTTPStatus.NOT_FOUND, tr(NOT_FOUND))
        if len(body) > MAX_SNAPSHOT_BYTES:
            return self.respond_error(HTTPStatus.NOT_FOUND, tr(NOT_FOUND))
        if what != "clip":  # the address carries a version (?v=): a cached picture is never a stale one
            return self.respond(HTTPStatus.OK, body, "image/jpeg", {"Cache-Control": "private, max-age=3600"})
        headers = {"Cache-Control": "private, max-age=31536000, immutable", "Accept-Ranges": "bytes"}
        try:
            wanted = byte_range(self.headers.get("Range") or "", len(body))
        except ValueError:
            return self.respond(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, b"", "video/mp4", {**headers, "Content-Range": f"bytes */{len(body)}"})
        if wanted is None:
            return self.respond(HTTPStatus.OK, body, "video/mp4", headers)
        first, last = wanted
        self.respond(HTTPStatus.PARTIAL_CONTENT, body[first:last + 1], "video/mp4", {**headers, "Content-Range": f"bytes {first}-{last}/{len(body)}"})

    def send_thumbnail(self, key: str) -> None:
        room = self.console.backend.room_by_key(key)
        found = self.console.backend.thumbnail(room) if room is not None else None
        if found is None:
            return self.respond(HTTPStatus.NOT_FOUND, b"", "text/plain; charset=utf-8")
        content, content_type = found
        self.respond(HTTPStatus.OK, content, content_type, {"Cache-Control": "private, max-age=30"})
