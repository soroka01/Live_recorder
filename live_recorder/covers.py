"""The pictures of the rooms that the dashboard and the bot show: fetched from BIGO on their behalf and kept for a while.

Only https addresses (port 443, no user name in them) that resolve to public internet hosts are ever fetched, with no
redirects and no proxy, and the address the connection really reached is checked again before anything is sent over it, so
a page (or a poisoned address, or a name that answers differently the second time) can never make the program ask for
something on the local network.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .core.logging_setup import LOG
from .sites import SITE_BIGO, site_info

DEFAULT_REFERER = site_info(SITE_BIGO).referer  # what the pictures of Bigo rooms are asked with; another site passes its own
THUMB_MAX_BYTES = 1_500_000
THUMB_LIVE_TTL = 60.0
THUMB_IDLE_TTL = 600.0
THUMB_FAILURE_TTL = 120.0
THUMB_PARALLEL_FETCHES = 4
THUMB_FETCH_TIMEOUT_SECONDS = 10
THUMB_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
THUMB_TYPE_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}  # non-standard names some servers (Tango) send for a JPEG


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # a redirect could lead to a private address
        return None


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])  # an IPv6 address may carry a scope id
    return (getattr(ip, "ipv4_mapped", None) or ip).is_global


class PrivatePeerError(OSError):
    """The connection reached an address that is not on the public internet."""


def _connect_to_public_peer(address: tuple[str, int], *args: Any, **kwargs: Any) -> socket.socket:
    """`socket.create_connection` that closes the connection, before anything is sent over it, when the other end is not public."""
    sock = socket.create_connection(address, *args, **kwargs)
    try:
        if not _is_public(str(sock.getpeername()[0])):
            raise PrivatePeerError("the server address is not public")
    except BaseException:
        sock.close()
        raise
    return sock


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """The address was checked with getaddrinfo, and the connection resolves the name once more (it could answer differently
    now): the address that is really connected to is checked, before the TLS handshake."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_to_public_peer  # type: ignore[assignment]


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


def public_https_url(url: str) -> bool:
    """Only https addresses that resolve to public internet hosts are ever fetched on behalf of the page."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            return False
        if "@" in parts.netloc or parts.port not in (None, 443):  # no user name, and no service on another port
            return False
        infos = socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)
        return bool(infos) and all(_is_public(str(info[4][0])) for info in infos)
    except (OSError, ValueError):
        return False


@dataclass
class _Thumb:
    url: str
    fetched: float
    content: bytes = b""
    content_type: str = ""
    failed: bool = False


class CoverCache:
    def __init__(self, user_agent: str, opener: Any = None) -> None:
        self.user_agent = user_agent
        # No proxy either: the address was checked from this machine, the request must be made from it too.
        self.opener = opener if opener is not None else urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect, _PublicHTTPSHandler
        )
        self._thumbs: dict[str, _Thumb] = {}
        self._thumb_lock = threading.Lock()
        self._thumb_fetching: dict[str, threading.Lock] = {}  # one fetch per room at a time
        self._thumb_slots = threading.Semaphore(THUMB_PARALLEL_FETCHES)

    def thumbnail(
        self, room_key: str, cover: str, live: bool, listed: Callable[[], Iterable[str]], referer: str = DEFAULT_REFERER
    ) -> tuple[bytes, str] | None:
        """The picture at `cover` of the room `room_key` (a room on air gets a fresher one), asked with the `referer` of the
        room's site; `listed` gives the keys of the rooms that are in the list now, the entries of the others are dropped."""
        ttl = THUMB_LIVE_TTL if live else THUMB_IDLE_TTL
        with self._thumb_lock:
            fetching = self._thumb_fetching.setdefault(room_key, threading.Lock())
        with fetching:  # several tabs asking at once make one request: the others find its result
            with self._thumb_lock:
                cached = self._thumbs.get(room_key)
            if cached and cached.url == cover and time.monotonic() - cached.fetched < (
                THUMB_FAILURE_TTL if cached.failed else ttl
            ):
                return None if cached.failed else (cached.content, cached.content_type)
            with self._thumb_slots:
                fresh = self.fetch(cover, referer)
            keys = set(listed())
            with self._thumb_lock:
                self._thumbs[room_key] = fresh
                for key in [key for key in (*self._thumbs, *self._thumb_fetching) if key not in keys]:
                    self._thumbs.pop(key, None)
                    self._thumb_fetching.pop(key, None)
        return None if fresh.failed else (fresh.content, fresh.content_type)

    def fetch(self, url: str, referer: str = DEFAULT_REFERER) -> _Thumb:
        failed = _Thumb(url, time.monotonic(), failed=True)
        if not public_https_url(url):
            LOG.debug("Room picture not loaded: the address is not https or not public")
            return failed
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent, "Referer": referer})
        try:
            with self.opener.open(request, timeout=THUMB_FETCH_TIMEOUT_SECONDS) as response:
                content_type = response.headers.get_content_type()
                content_type = THUMB_TYPE_ALIASES.get(content_type, content_type)
                data = response.read(THUMB_MAX_BYTES + 1)
        except (OSError, urllib.error.URLError, ValueError, http.client.HTTPException) as exc:
            LOG.debug("Room picture not loaded: %s", type(exc).__name__)
            return failed
        if content_type not in THUMB_TYPES or not data or len(data) > THUMB_MAX_BYTES:
            return failed
        return _Thumb(url, time.monotonic(), data, content_type)
