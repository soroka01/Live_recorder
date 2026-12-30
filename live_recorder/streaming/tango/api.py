"""The calls to Tango (tango.me) that an anonymous visitor makes: check-in, alias -> account, "is the streamer live?", the join of a
broadcast (watch), the profile and the CDN token. Nothing is written to disk. The protocol is described in the project notes.

Threads: the monitor's room threads, the live view and the adding of rooms all call it at once. Every thread has its own HTTP session
(`requests.Session` is not meant to be shared), seeded with the visitor cookies of the current "generation". The check-in (one per
process, lazily) runs under a lock and bumps the generation; a 401 or 403 answer asks for a renewal of the generation the failed
session was seeded from (if another thread has already renewed it, no second check-in happens) and the call is repeated ONCE. A 403
is not always the visitor's fault (a region block lasts however often one checks in), so after a renewal the next 403 renews again only
when `TangoTiming.renew_min_interval` has passed; inside the interval it is an error at once. (A long-lived visitor can be refused by
the token endpoint while the polling calls still work, and a fresh visitor is served again: that is what the renewal is for.)

Time: every call has a timeout (`TangoTiming.request_timeout`, or the shorter `resolve_timeout` that the resolver passes) and may carry
an absolute `deadline` on the API's clock: it is checked before EVERY HTTP request the call makes (the check-in and the retry after
a 401/403 included), the timeout is cut to what is left, and an expired deadline raises `TangoBudgetError`. Polls ("is it live?") are
spaced by a global minimum gap so that many rooms cannot flood the gateway."""
from __future__ import annotations

import contextlib
import copy
import re
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from ...core.http import USER_AGENT
from ...core.logging_setup import LOG
from ...i18n import tr

_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")  # an account or a stream id as an answer of the gateway (22 characters in practice)
VISITOR_COOKIE = "Tango-VT"
CHECK_IN_PATH = "/visitor-lobby/api/public/visitors/v1/check-in"
ALIAS_PATH = "/visitors/profilealias/api/alias/convert"
LIVE_ID_PATH = "/showroom-streams/api/public/stream/v1/id"
WATCH_PATH = "/visitors/stream/client/v2/stream/{stream_id}/watch"
PROFILE_PATH = "/proxycador/api/profiles/v2/single"
TOKEN_PATH = "/stream/token-data/v1/web/visitor"


class TangoError(RuntimeError):
    """A call to Tango failed; the text is for the user (a `tr()` text, so that a status shows it in the language of whoever looks).
    `status` is the HTTP status when Tango answered with one, None for
    a network error, a timeout or an answer that could not be read."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def transient(self) -> bool:
        """The trouble may pass by itself (no network, a timeout, a server error, too many requests): not a verdict on the request."""
        return self.status is None or self.status >= 500 or self.status == 429


class TangoBudgetError(TangoError):
    """The deadline of the whole job has passed: the call was not made."""


@dataclass(frozen=True)
class TangoTiming:
    """The pauses and limits of the Tango client; the objects keep it as `timing` and read it when they need it."""

    resolve_timeout: float = 8.0  # connect + read of one call while a room is being added (a whole add has a deadline of its own)
    request_timeout: float = 20.0  # connect + read of every other call
    poll_gap: float = 0.4  # at least this long between two "is it live?" requests of all rooms together (~150 a minute)
    profile_ttl: float = 6 * 3600.0  # how long a profile (name, handle, picture) is reused by the probe
    rewatch_after: float = 45.0  # a watch verdict older than this is renewed when a stream is opened
    renew_min_interval: float = 30.0  # a 403 renews the visitor session only if the last renewal is older than this (a 401 always does)


@dataclass(frozen=True)
class TangoProfile:
    account_id: str
    first_name: str
    aliases: tuple[str, ...]
    picture_url: str
    thumbnail_url: str

    @property
    def handle(self) -> str:
        """The streamer's current name on tango.me: the first alias ("" if there is none)."""
        return self.aliases[0] if self.aliases else ""


@dataclass(frozen=True)
class WatchResult:
    """The answer of `watch`. `code` is "OK" or Tango's own failure code (FAILED_TERMINATED, FAILED_EXPIRED...): then there may be no
    details at all, and every other field is empty."""

    code: str
    stream_id: str = ""
    status: str = ""  # details.stream.status: "LIVING" while on air
    kind: str = ""  # details.stream.streamKind: "PUBLIC" can be watched anonymously
    account_id: str = ""
    thumbnail: str = ""
    master_url: str = ""
    viewer_count: int = 0

    @property
    def ok(self) -> bool:
        return self.code == "OK"


@dataclass(frozen=True)
class TokenData:
    token: str
    expire_at: int
    ttl_seconds: float
    username: str


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


class TangoApi:
    def __init__(
        self,
        gateway_url: str,
        web_url: str,
        session_factory: Callable[[], requests.Session] = requests.Session,
        timing: TangoTiming | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.gateway_url = gateway_url.rstrip("/")
        self.web_url = web_url.rstrip("/")
        self.session_factory = session_factory
        self.timing = timing if timing is not None else TangoTiming()
        self.clock = clock
        self.sleep = sleep
        parts = urlsplit(self.web_url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._local = threading.local()  # .session and .seeded (the generation its cookies come from) of the current thread
        self._sessions: "weakref.WeakSet[requests.Session]" = weakref.WeakSet()  # for close(); a thread that ends drops its session
        self._state = threading.Lock()  # guards the five fields below (never held across a network call)
        self._generation = 0  # 0 = no check-in yet; every check-in makes it one higher
        self._snapshot: list = []  # the visitor cookies of this generation (http.cookiejar.Cookie objects)
        self._analytics_key = ""
        self._last_renewal: float | None = None  # api.clock() of the last check-in that replaced a session (None: there was none yet)
        self.check_ins = 0
        self._check_in_lock = threading.Lock()  # one check-in at a time
        self._pace_lock = threading.Lock()
        self._next_poll = 0.0

    # ---- sessions ---------------------------------------------------------------------------------------------------------
    def _new_session(self) -> requests.Session:
        session = self.session_factory()
        session.headers.update({"User-Agent": USER_AGENT, "Origin": self._origin, "Referer": self._origin + "/"})
        return session

    def _thread_session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = self._new_session()
            self._local.seeded = -1
            self._sessions.add(session)
        return session

    def _seed(self, session: requests.Session, generation: int, snapshot: list) -> None:
        if getattr(self._local, "seeded", -1) == generation:
            return
        session.cookies.clear()
        for cookie in snapshot:
            session.cookies.set_cookie(copy.copy(cookie))
        self._local.seeded = generation

    def release_thread_session(self) -> None:
        """Close the session of the CALLING thread, if it has one. For a thread that does a few calls and ends (the lookup of an add):
        its session would otherwise live until the garbage collector finds it. A later call on the same thread just makes a new one."""
        session = getattr(self._local, "session", None)
        if session is None:
            return
        self._local.session = None
        self._local.seeded = -1
        self._sessions.discard(session)
        with contextlib.suppress(Exception):
            session.close()

    def close(self) -> None:
        for session in list(self._sessions):
            session.close()

    # ---- time -------------------------------------------------------------------------------------------------------------
    def _budget(self, timeout: float, deadline: float | None) -> float:
        """The timeout for the next request; raises when the deadline has passed (checked before every request)."""
        if deadline is None:
            return timeout
        left = deadline - self.clock()
        if left <= 0:
            raise TangoBudgetError(tr("Timed out: the request to Tango took too long"))
        return min(timeout, left)

    def _pace(self) -> None:
        """Reserve the next slot of the global poll schedule and wait for it."""
        with self._pace_lock:
            now = self.clock()
            slot = max(now, self._next_poll)
            self._next_poll = slot + self.timing.poll_gap
        if slot > now:
            self.sleep(slot - now)

    # ---- one HTTP request -------------------------------------------------------------------------------------------------
    def _send(self, session: requests.Session, method: str, url: str, timeout: float, deadline: float | None, **kwargs: Any) -> requests.Response:
        timeout = self._budget(timeout, deadline)
        try:
            return session.request(method, url, timeout=timeout, **kwargs)
        except requests.Timeout as exc:
            raise TangoError(tr("Tango did not respond within {seconds:g} s", seconds=timeout)) from exc
        except requests.ConnectionError as exc:
            raise TangoError(tr("Could not reach Tango (no network, or the site is down)")) from exc
        except requests.RequestException as exc:
            raise TangoError(tr("Error in the request to Tango: {error}", error=exc.__class__.__name__)) from exc

    @staticmethod
    def _http_error(response: requests.Response) -> TangoError:
        status = response.status_code
        if status == 401:
            return TangoError(tr("Tango rejected the request (401) even after signing in again"), status)
        if status == 403:
            return TangoError(tr("Tango denied access (403)"), status)
        if status == 429:
            return TangoError(tr("Tango is limiting requests (429), try again later"), status)
        if status >= 500:
            return TangoError(tr("Tango returned error {status}, try again later", status=status), status)
        return TangoError(tr("Tango returned code {status}", status=status), status)

    # ---- the visitor session ----------------------------------------------------------------------------------------------
    def _check_in(self, timeout: float, deadline: float | None) -> tuple[list, str]:
        session = self._new_session()
        try:
            response = self._send(
                session, "POST", self.gateway_url + CHECK_IN_PATH, timeout, deadline, params={"appId": "tango"}, data=b"",
                headers={"Content-Type": "application/json", "Accept": "application/json", "Content-Length": "0"},
            )
            if response.status_code != 200:
                raise TangoError(tr("Tango did not provide a visitor session (code {status})", status=response.status_code), response.status_code)
            cookies = list(session.cookies)
            if not any(cookie.name == VISITOR_COOKIE for cookie in cookies):
                raise TangoError(tr("Tango did not provide a visitor session (no cookie)"))
            try:
                analytics_key = _text(_dict(response.json()).get("analyticsKey"))
            except ValueError:
                analytics_key = ""
            return cookies, analytics_key
        finally:
            session.close()

    def _renew(self, seen: int, timeout: float, deadline: float | None, *, throttled: bool = False) -> str | None:
        """Make the visitor session newer than generation `seen`. Returns "made" when this call checked in, "shared" when another thread
        had already done it (the new cookies are there), None when `throttled` and the last renewal is younger than
        `timing.renew_min_interval` (nothing was done). The first check-in of a process is not a renewal."""
        wait = self._budget(timeout, deadline)
        if not self._check_in_lock.acquire(timeout=wait):
            raise TangoError(tr("Tango did not respond within {seconds:g} s (a visitor is signing in)", seconds=wait))
        try:
            with self._state:
                if self._generation != seen:
                    return "shared"  # somebody else was quicker: the new cookies are there
                last = self._last_renewal
            if throttled and last is not None and self.clock() - last < self.timing.renew_min_interval:
                return None
            cookies, analytics_key = self._check_in(timeout, deadline)
            with self._state:
                self._snapshot, self._analytics_key = cookies, analytics_key
                self._generation += 1
                self.check_ins += 1
                if seen > 0:
                    self._last_renewal = self.clock()
            return "made"
        finally:
            self._check_in_lock.release()

    def _visitor_session(self, timeout: float, deadline: float | None) -> tuple[requests.Session, int]:
        """This thread's session with the cookies of the current generation (the first call of the process checks in)."""
        session = self._thread_session()
        with self._state:
            generation = self._generation
        if generation == 0:
            self._renew(0, timeout, deadline)
        with self._state:
            generation, snapshot = self._generation, self._snapshot
        self._seed(session, generation, snapshot)
        return session, generation

    def _gateway(
        self, method: str, path: str, *, timeout: float | None = None, deadline: float | None = None,
        accept: tuple[int, ...] = (200,), as_player: bool = False, **kwargs: Any,
    ) -> requests.Response:
        """A call to the gateway as a visitor: after a 401 or 403 the visitor session is renewed (once; a 403 only when the last renewal
        is older than `timing.renew_min_interval`) and the call repeated (once); a second refusal is the error.
        `as_player` adds the header `username` (the analytics key from the check-in) that the web player sends with the token."""
        timeout = self.timing.request_timeout if timeout is None else timeout
        url = self.gateway_url + path

        def attempt() -> tuple[requests.Response, int]:
            session, generation = self._visitor_session(timeout, deadline)
            if as_player:
                with self._state:
                    key = self._analytics_key
                if key:
                    kwargs["headers"] = {**kwargs.get("headers", {}), "username": key}
            return self._send(session, method, url, timeout, deadline, **kwargs), generation

        response, generation = attempt()
        refused = response.status_code
        renewal = None
        if refused in (401, 403):
            renewal = self._renew(generation, timeout, deadline, throttled=refused == 403)
            if renewal is None:
                raise self._http_error(response)
            response, _ = attempt()
        if renewal == "made" and response.status_code in accept:
            LOG.info("Tango: the visitor session was renewed (code %d)", refused)  # (only the thread that really checked in says so)
        if response.status_code not in accept:
            raise self._http_error(response)
        return response

    @staticmethod
    def _json(response: requests.Response) -> dict:
        try:
            data = response.json()
        except ValueError as exc:
            raise TangoError(tr("Tango sent a response that cannot be understood"), response.status_code) from exc
        if not isinstance(data, dict):
            raise TangoError(tr("Tango sent a response that cannot be understood"), response.status_code)
        return data

    @staticmethod
    def _id_of(response: requests.Response) -> str:
        """The plain-text id of an answer: "" for an empty body, an error for anything that does not look like an id."""
        text = response.text.strip()
        if text and not _ID_RE.fullmatch(text):
            raise TangoError(tr("Tango sent an identifier that cannot be understood"), response.status_code)
        return text

    # ---- the calls --------------------------------------------------------------------------------------------------------
    def alias_to_account(self, alias: str, *, timeout: float | None = None, deadline: float | None = None) -> str | None:
        """The account id of a profile name (`alias` without a leading "@"), or None when Tango does not know the name."""
        response = self._gateway("GET", ALIAS_PATH, params={"alias": alias}, timeout=timeout, deadline=deadline)
        return self._id_of(response) or None

    def live_stream_id(self, account_id: str, *, timeout: float | None = None, deadline: float | None = None) -> str | None:
        """The id of the broadcast the streamer is live with now, or None when not live. The poll call: spaced by `poll_gap`; it does
        not join the broadcast as a viewer."""
        self._pace()
        response = self._gateway("GET", LIVE_ID_PATH, params={"broadcasterId": account_id}, timeout=timeout, deadline=deadline, accept=(200, 404))
        return (self._id_of(response) or None) if response.status_code == 200 else None

    def watch(self, stream_id: str, *, timeout: float | None = None, deadline: float | None = None) -> WatchResult:
        """Join a broadcast as a viewer (it raises the viewer count: ask only when about to record) and read its description.
        A failed watch (the broadcast has ended) is an ordinary answer: `ok` is False and `code` says why."""
        response = self._gateway(
            "POST", WATCH_PATH.format(stream_id=stream_id), params={"requestId": ""}, data=b"", timeout=timeout, deadline=deadline,
            headers={"Content-Type": "application/json", "Accept": "application/json", "Content-Length": "0"},
        )
        data = self._json(response)
        details = _dict(data.get("details"))
        stream = _dict(details.get("stream"))
        hls = _dict(_dict(details.get("viewInfo")).get("hlsStreamInfo"))
        viewers = details.get("viewerCount")
        return WatchResult(
            code=_text(data.get("code")) or "UNKNOWN",
            stream_id=_text(stream.get("streamId")) or stream_id,
            status=_text(stream.get("status")),
            kind=_text(stream.get("streamKind")),
            account_id=_text(stream.get("encryptedAccountId")),
            thumbnail=_text(stream.get("thumbnail")),
            master_url=_text(stream.get("masterListUrl")) or _text(hls.get("masterUrl")),
            viewer_count=viewers if isinstance(viewers, int) and not isinstance(viewers, bool) else 0,
        )

    def profile(self, account_id: str, *, timeout: float | None = None, deadline: float | None = None) -> TangoProfile | None:
        """The streamer's name, names on tango.me and pictures, or None when Tango has no such account."""
        response = self._gateway(
            "GET", PROFILE_PATH, params={"id": account_id, "basicProfile": "true", "liveStats": "true", "followStats": "true"},
            timeout=timeout, deadline=deadline, accept=(200, 404),
        )
        if response.status_code == 404:
            return None
        basic = _dict(self._json(response).get("basicProfile"))
        aliases = tuple(
            alias for alias in (_text(_dict(item).get("alias")).strip() for item in basic.get("aliases") or [] if isinstance(item, dict)) if alias
        )
        return TangoProfile(account_id, _text(basic.get("firstName")), aliases, _text(basic.get("profilePictureUrl")), _text(basic.get("profileThumbnailUrl")))

    def token(self, *, timeout: float | None = None, deadline: float | None = None) -> TokenData:
        """A CDN token (lives ~10 s; the values go to the cookies ttu/tt/tte). Not paced: the token service calls it every few seconds."""
        data = self._json(self._gateway("GET", TOKEN_PATH, timeout=timeout, deadline=deadline, as_player=True, headers={"Accept": "application/json"}))
        expire, ttl = data.get("expireAt"), data.get("ttlSeconds")
        token = _text(data.get("token"))
        if not token or not isinstance(expire, (int, float)) or isinstance(expire, bool):
            raise TangoError(tr("Tango sent a token that cannot be understood"))
        return TokenData(token, int(expire), float(ttl) if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) else 10.0, _text(data.get("username")))

    def stream_page(self, stream_id: str, *, timeout: float | None = None, deadline: float | None = None) -> str | None:
        """The HTML of the web page of a broadcast (www, no check-in, not a viewer join), or None when the page is not there."""
        timeout = self.timing.request_timeout if timeout is None else timeout
        response = self._send(
            self._thread_session(), "GET", f"{self.web_url}/stream/{stream_id}", timeout, deadline,
            headers={"Accept": "text/html", "Accept-Language": "en"},
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise self._http_error(response)
        return response.text
