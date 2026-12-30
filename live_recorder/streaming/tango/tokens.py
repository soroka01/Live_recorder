"""The CDN token of Tango. Its video servers (cinema-*.tango.me) want three cookies - `ttu`, `tt`, `tte` - made from a token that lives
only ~10 s, and refuse a playlist whose token is older than that. One token serves the whole process (it belongs to the visitor), so
ONE refresher thread keeps every reader that is running supplied with it: about 13 requests a minute, however many rooms are recorded.

The thread runs while at least one cookie jar is registered and ends by itself after the last `unregister`; it never raises (a failed
fetch is retried soon: the CDN keeps serving segments for a few seconds on an old token, and one missed fetch heals at the next one) and
is a daemon. Nothing here waits: `close()` and `unregister()` only set events."""
from __future__ import annotations

import ipaddress
import threading
from dataclasses import dataclass
from http.cookiejar import CookieJar
from urllib.parse import urlsplit

from requests.cookies import create_cookie

from ...core.logging_setup import LOG
from ...i18n import localize
from ...i18n.reasons import reason_of
from .api import TangoApi, TokenData

TANGO_COOKIE_DOMAIN = ".tango.me"


@dataclass(frozen=True)
class TokenTiming:
    """The pauses of the token service; the service keeps it as `timing` and reads it when it needs it."""

    interval: float = 4.5  # between two fetches while readers run (the CDN accepts a playlist token for 10 s)
    retry: float = 1.5  # after a failed fetch
    fresh_age: float = 3.0  # `fresh()` of a reader that is about to open: a cached token up to this old is good enough
    fetch_timeout: float = 8.0  # connect + read of one token request


def cookie_domain(url: str) -> str:
    """The domain for the CDN cookies of a master playlist at `url`: `.tango.me` for cinema-*.tango.me (as the web player sets
    them), the exact host for an address (127.0.0.1: the fake server of the tests) or any other host."""
    host = urlsplit(url).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if host == "tango.me" or host.endswith(".tango.me"):
            return TANGO_COOKIE_DOMAIN
    return host


def write_cookies(jar: CookieJar, domain: str, data: TokenData) -> None:
    """Put the token into a jar as the web player does. A jar's writes are lock-guarded; the readers' session uses the same jar."""
    for name, value in (("ttu", data.username), ("tt", data.token), ("tte", str(data.expire_at))):
        jar.set_cookie(create_cookie(name, value, domain=domain, path="/"))


class CdnTokenService:
    def __init__(self, api: TangoApi, timing: TokenTiming | None = None) -> None:
        self.api = api
        self.timing = timing if timing is not None else TokenTiming()
        self.fetches = 0  # token requests that were answered (the tests and the log count them)
        self._fetch_lock = threading.Lock()  # one token request at a time; held across the network call
        self._cached: tuple[TokenData, float] | None = None  # the last token and when it was fetched (api.clock)
        self._lock = threading.Lock()  # guards the fields below; never held across a network call
        self._jars: dict[int, tuple[CookieJar, str]] = {}  # id(jar) -> (jar, cookie domain)
        self._thread: threading.Thread | None = None
        self._closed = False
        self._wake = threading.Event()

    # ---- readers ---------------------------------------------------------------------------------------------------------
    def fresh(self, max_age: float | None = None) -> TokenData:
        """A token no older than `max_age` seconds (default `timing.fresh_age`): the cached one, or a new fetch. Raises
        TangoError when the fetch fails. A new token goes into every registered jar."""
        max_age = self.timing.fresh_age if max_age is None else max_age
        with self._fetch_lock:
            cached = self._cached
            if cached is not None and self.api.clock() - cached[1] <= max_age:
                return cached[0]
            data = self.api.token(timeout=self.timing.fetch_timeout)
            self._cached = (data, self.api.clock())
            self.fetches += 1
            self._push(data)  # inside the lock: an older token can never overwrite a newer one (the writes take no time)
        return data

    def register(self, jar: CookieJar, domain: str) -> None:
        """Keep `jar` supplied with the token (on `domain`) until `unregister`. The first jar starts the refresher thread."""
        with self._lock:
            if self._closed:
                return
            self._jars[id(jar)] = (jar, domain)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="tango-token", daemon=True)
                self._thread.start()

    def unregister(self, jar: CookieJar) -> None:
        with self._lock:
            self._jars.pop(id(jar), None)
            empty = not self._jars
        if empty:
            self._wake.set()  # the thread sees that nothing is left and ends

    @property
    def registered(self) -> int:
        with self._lock:
            return len(self._jars)

    @property
    def running(self) -> bool:
        """Whether the refresher thread is alive."""
        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    def close(self) -> None:
        """No more refreshing (the program exits). Never waits."""
        with self._lock:
            self._closed = True
            self._jars.clear()
        self._wake.set()

    # ---- the refresher ---------------------------------------------------------------------------------------------------
    def _push(self, data: TokenData) -> None:
        with self._lock:
            targets = list(self._jars.values())
        for jar, domain in targets:
            write_cookies(jar, domain, data)

    def _run(self) -> None:
        failures = 0  # in a row
        while True:
            with self._lock:
                if self._closed or not self._jars:
                    self._thread = None  # decided under the lock: a register after this starts a new thread
                    return
            try:
                self.fresh(self.timing.interval / 2)  # (a token that a reader fetched a moment ago is not fetched again)
                failures = 0
                age = self.api.clock() - self._cached[1] if self._cached else 0.0
                delay = max(0.05, self.timing.interval - age)
            except Exception as exc:  # never raises: the readers go on with the token they have
                failures += 1
                delay = self.timing.retry
                if failures == 1 or failures % 10 == 0:
                    LOG.warning("Tango: could not renew the CDN token (in a row: %d): %s", failures, localize(reason_of(exc), "en"))
                else:
                    LOG.debug("Tango: the CDN token was not renewed (in a row: %d): %s", failures, localize(reason_of(exc), "en"))
            self._wake.wait(delay)
            self._wake.clear()  # (a wake that came before this line is seen by the check at the top of the loop)
