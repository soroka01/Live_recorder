"""The endpoints of the web dashboard as a table.

To add an endpoint: write one function that takes a `Call`, and add one `Route` row to the list of its concern.
A row names its method, a regular expression for the whole path, the protection it needs (`Access`) and the function.
`RequestHandler` does the rest: it reads the body of a POST, checks the Host, then the protection the row names, then calls the function.

A GET function sends its own answer (through `call.request`). A POST function returns the message of the success
answer (or a dict of the fields of the answer); an `ActionError` it raises becomes the error answer with its status, any
other exception becomes a 500.
"""
from __future__ import annotations

import enum
import re
import urllib.parse
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Callable

from ..backend import ActionError, Backend
from ..core.settings_editor import SettingsEditor, SettingsRefused
from ..i18n import tr

if TYPE_CHECKING:
    from .handler import RequestHandler


DEFAULT_BODY_LIMIT = 8 * 1024  # the largest JSON body of a POST (a row may ask for more with `max_body`)
ADD_BODY_LIMIT = 256 * 1024  # adding rooms: up to 100 inputs, which a pasted list of links can make long


class Access(enum.Enum):
    OPEN = "open"  # the page and its static files
    SITE = "site"  # pictures and clips: Sec-Fetch-Site must be same-origin/none (an <img> cannot send the token header)
    QUERY_TOKEN = "query_token"  # the live stream: the token is in the address, `?t=` (a <video> cannot send a header)
    TOKEN = "token"  # the token in the X-Live-Token header
    WRITE = "write"  # a POST: the token header, a same-origin request, and a JSON body no larger than the row's `max_body`


@dataclass(frozen=True)
class Call:
    """What a route function gets: the handler (to answer through), the match of its row and the parsed query/body."""
    request: RequestHandler
    match: re.Match[str]
    query: dict[str, list[str]]
    body: dict[str, Any]

    @property
    def backend(self) -> Backend:
        return self.request.console.backend

    @property
    def settings_editor(self) -> SettingsEditor:
        editor = self.request.console.settings_editor
        if editor is None:
            raise ActionError(tr("This program has no settings window"), HTTPStatus.NOT_FOUND)
        return editor

    def arg(self, group: int = 1) -> str:
        """A group of the path pattern, percent-decoded."""
        return urllib.parse.unquote(self.match.group(group))

    def param(self, name: str, default: str = "") -> str:
        return (self.query.get(name) or [default])[0]

    def text(self, name: str) -> str:
        """A text field of the JSON body: "" when it is not there, an error when it is anything but a string (a null or a
        list would otherwise become the text "None" or "[]", and "None" is a valid room id)."""
        value = self.body.get(name, "")
        if not isinstance(value, str):
            raise ActionError(tr("The field “{name}” must be a string", name=name))
        return value

    def flag(self, name: str) -> bool:
        """A true/false field of the JSON body: False when it is not there, an error when it is anything but a real boolean
        (the text "false" or the number 0 must not pass for an answer)."""
        value = self.body.get(name, False)
        if not isinstance(value, bool):
            raise ActionError(tr("The field “{name}” must be true or false", name=name))
        return value


@dataclass(frozen=True)
class Route:
    method: str
    pattern: str
    access: Access
    handler: Callable[[Call], Any]
    max_body: int = DEFAULT_BODY_LIMIT  # the largest JSON body this row takes (POST only)


def get(pattern: str, access: Access, handler: Callable[[Call], Any]) -> Route:
    return Route("GET", pattern, access, handler)


def post(pattern: str, handler: Callable[[Call], str | dict[str, Any]], max_body: int = DEFAULT_BODY_LIMIT) -> Route:
    return Route("POST", pattern, Access.WRITE, handler, max_body)


# --- the page ---------------------------------------------------------------------------------------------------
STATIC_FILES = {  # address -> content type; the file is the same name in the static folder (the page script: /js/main.js and what it imports)
    "/app.css": "text/css; charset=utf-8",
    "/favicon.svg": "image/svg+xml",
    "/js/actions.js": "text/javascript; charset=utf-8",
    "/js/api.js": "text/javascript; charset=utf-8",
    "/js/dialogs.js": "text/javascript; charset=utf-8",
    "/js/dom.js": "text/javascript; charset=utf-8",
    "/js/drawer.js": "text/javascript; charset=utf-8",
    "/js/drawer-files.js": "text/javascript; charset=utf-8",
    "/js/favorites.js": "text/javascript; charset=utf-8",
    "/js/feed.js": "text/javascript; charset=utf-8",
    "/js/format.js": "text/javascript; charset=utf-8",
    "/js/hash.js": "text/javascript; charset=utf-8",
    "/js/i18n.js": "text/javascript; charset=utf-8",
    "/js/i18n-ru.js": "text/javascript; charset=utf-8",
    "/js/main.js": "text/javascript; charset=utf-8",
    "/js/media.js": "text/javascript; charset=utf-8",
    "/js/media-urls.js": "text/javascript; charset=utf-8",
    "/js/player.js": "text/javascript; charset=utf-8",
    "/js/poll.js": "text/javascript; charset=utf-8",
    "/js/settings.js": "text/javascript; charset=utf-8",
    "/js/store.js": "text/javascript; charset=utf-8",
    "/js/summary.js": "text/javascript; charset=utf-8",
    "/js/telegram.js": "text/javascript; charset=utf-8",
    "/js/theme.js": "text/javascript; charset=utf-8",
    "/js/tiles.js": "text/javascript; charset=utf-8",
    "/js/toast.js": "text/javascript; charset=utf-8",
    "/js/toolbar.js": "text/javascript; charset=utf-8",
    "/js/wall.js": "text/javascript; charset=utf-8",
}


def _static(path: str, kind: str) -> Callable[[Call], None]:
    return lambda call: call.request.send_static(path, kind)


PAGE_ROUTES = [
    get("/", Access.OPEN, lambda call: call.request.send_index()),
    *(get(re.escape(path), Access.OPEN, _static(path, kind)) for path, kind in STATIC_FILES.items()),
]


# --- pictures and the live stream -------------------------------------------------------------------------------------
def _get_only(call: Call) -> None:
    call.request.respond(HTTPStatus.METHOD_NOT_ALLOWED, b"", "text/plain; charset=utf-8", {"Allow": "GET"})


# Everything under /api/preview/ is the stream of a room, except its /status (a token route of the data below).
_PREVIEW_STREAM = r"(?!.*/status\Z)/api/preview/(.*)"
MEDIA_ROUTES = [
    Route("HEAD", _PREVIEW_STREAM, Access.OPEN, _get_only),  # a HEAD must not start ffmpeg; it is refused before any token
    get(_PREVIEW_STREAM, Access.QUERY_TOKEN, lambda call: call.request.send_preview(call.arg(), call.query)),
    get(r"/api/thumb/(.*)", Access.SITE, lambda call: call.request.send_thumbnail(call.arg())),
    get(r"/api/snap/(.*)", Access.SITE, lambda call: call.request.send_snapshot(call.arg())),
]


# --- data (GET, token) ------------------------------------------------------------------------------------------------
def _state(call: Call) -> None:
    if call.param("v") != "0":  # a hidden tab says so: clips are not worth making for a page nobody sees
        call.backend.page_seen()
    call.request.respond_json(HTTPStatus.OK, call.backend.state())


def _log(call: Call) -> None:
    try:
        lines = int(call.param("lines", "200"))
    except ValueError:
        lines = 200
    level = call.param("level")
    needle = call.param("q")[:100]
    call.request.respond_json(HTTPStatus.OK, {"lines": call.backend.log_tail(lines, level, needle)})


def _room_files(call: Call) -> None:
    call.request.respond_json(HTTPStatus.OK, {"files": call.backend.room_files(call.arg())})  # (an ActionError is answered by the handler)


def _preview_status(call: Call) -> None:
    call.request.respond_json(HTTPStatus.OK, {"ok": True, **call.backend.preview_status(call.arg().lower())})


def _settings(call: Call) -> None:
    call.request.respond_json(HTTPStatus.OK, call.settings_editor.describe())


def _save_settings(call: Call) -> dict[str, Any]:
    """The settings window's save: the changes against the state of config.json that the window saw. The editor decides what is
    allowed; its refusal becomes the error answer with the key it is about (the page puts the text at that field)."""
    if call.backend.shutting_down:
        raise ActionError(tr("The program is shutting down: changes are not being accepted"), HTTPStatus.SERVICE_UNAVAILABLE)
    try:
        return call.settings_editor.save(call.text("version"), call.body.get("changes"))
    except SettingsRefused as exc:
        raise ActionError(str(exc), exc.status, {"key": exc.key} if exc.key else None) from None


DATA_ROUTES = [
    get("/api/state", Access.TOKEN, _state),
    get("/api/settings", Access.TOKEN, _settings),
    get("/api/log", Access.TOKEN, _log),
    get("/api/backlog", Access.TOKEN, lambda call: call.request.respond_json(HTTPStatus.OK, call.backend.backlog())),
    get(r"/api/rooms/([^/]+)/files", Access.TOKEN, _room_files),
    get(r"/api/preview/([^/]+)/status", Access.TOKEN, _preview_status),
]

# --- actions (POST, token + same origin + JSON body) ----------------------------------------------------------------------
def _add_room(call: Call) -> str:
    """Add one room or several. A Tango link or name is looked up over the network on this request thread, which then lets go of
    what the site client kept for it (as the console's and the bot's lookup threads do)."""
    backend, text = call.backend, call.text("input")
    try:
        return backend.add_room(text, call.text("name"), call.flag("favorite"))
    finally:
        if backend.needs_network(text):
            backend.release_lookup_thread()


ROOM_ROUTES = [
    post("/api/rooms/add", _add_room, ADD_BODY_LIMIT),
    post("/api/rooms/import", lambda call: call.backend.import_folders()),
    post("/api/rooms/bulk", lambda call: call.backend.bulk(call.text("action"), call.body.get("keys"))),
    post("/api/rooms/favorite", lambda call: call.backend.set_favorite(call.body.get("keys"), call.body.get("favorite"))),
    post("/api/rooms/favorites", lambda call: call.backend.favorites_monitor(call.text("mode"))),
    post("/api/recording/pause", lambda call: call.backend.set_recording_paused(call.body.get("paused"))),
    post(r"/api/rooms/([^/]+)/start", lambda call: call.backend.start_room(call.arg())),
    post(r"/api/rooms/([^/]+)/stop", lambda call: call.backend.stop_room(call.arg())),
    post(r"/api/rooms/([^/]+)/check", lambda call: call.backend.check_room(call.arg())),
    post(r"/api/rooms/([^/]+)/remove", lambda call: call.backend.remove_room(call.arg())),
    post(r"/api/rooms/([^/]+)/folder", lambda call: call.backend.open_folder(call.arg())),
]
APP_ROUTES = [
    post("/api/settings", _save_settings),
    post("/api/backlog/send", lambda call: call.backend.send_backlog()),
    post("/api/app/stop", lambda call: call.backend.exit_program("stop")),
    post("/api/app/restart", lambda call: call.backend.exit_program("restart")),
]

ROUTES = [*PAGE_ROUTES, *MEDIA_ROUTES, *DATA_ROUTES, *ROOM_ROUTES, *APP_ROUTES]


def find_route(method: str, path: str) -> tuple[Route, re.Match[str]] | None:
    """The row for a request. A HEAD is a GET unless the table has a row of its own for the address."""
    for wanted in ("HEAD", "GET") if method == "HEAD" else (method,):
        for route in ROUTES:
            if route.method == wanted and (match := re.fullmatch(route.pattern, path, re.DOTALL)):
                return route, match
    return None


def unknown_access(method: str, path: str) -> Access:
    """The protection that an address without a row gets (it is then answered 404, but never to a caller who lacks it)."""
    if method == "POST":
        return Access.WRITE
    return Access.TOKEN if path.startswith("/api/") else Access.OPEN
