"""BIGO sign-in: the cookies of the local Chrome profile and the cache of the tokens that the API calls need."""
from __future__ import annotations

import threading
import time

import rookie_cookies

from ..core.logging_setup import LOG
from ..i18n import localize, tr

BIGO_DOMAINS = ["bigo.tv", "bigolive.tv", "bigo.sg"]


class ChromeCookies:
    """BIGO cookies from the local Chrome profile, cached in memory only. Off by default (`auth.chrome_cookies`): public
    rooms need no sign-in; the cookies are for the rooms BIGO shows only to a signed-in viewer (the `needLogin` answer).

    Cookie values are deliberately never logged.
    """

    TTL = 5 * 60
    RETRY_AFTER_ERROR = 60

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled  # False: the profile of Chrome is never read (a test, or someone who does not want it)
        self._lock = threading.Lock()  # guards the fields below; it is never held while the profile is read (that takes seconds)
        self._loading = False  # one thread reads the profile, the others get what there was
        self._cookies: list[dict] = []
        self._expires_at = 0.0
        self._retry_at = 0.0
        self._last_error: str = ""  # a `tr()` text or the name of an exception class: shown by `status()` in the language of whoever asks

    def get(self) -> list[dict]:
        if not self.enabled:
            return []
        with self._lock:
            now = time.monotonic()
            if now < self._expires_at:  # also true after a load that found nothing: the profile is not re-read every probe
                return self._cookies
            if now < self._retry_at:
                return self._cookies  # the last refresh failed: what we had is still better than nothing
            if self._loading:
                return self._cookies  # another thread is reading the profile right now: do not queue behind it
            self._loading = True
            previous = self._cookies
        try:
            cookies = rookie_cookies.chrome(BIGO_DOMAINS)
        except Exception as exc:
            locked = "share-locked" in str(exc).lower()
            error = tr("the Cookies file is locked by Chrome") if locked else type(exc).__name__
            with self._lock:
                self._retry_at = time.monotonic() + self.RETRY_AFTER_ERROR
                self._last_error = error
                self._loading = False
            LOG.warning("Chrome cookies were not loaded: %s. Cookie values are not written to the log.", localize(error, "en"))
            return previous
        except BaseException:
            with self._lock:
                self._loading = False
            raise
        with self._lock:
            self._cookies = cookies
            self._expires_at = time.monotonic() + self.TTL
            self._retry_at = 0.0
            self._last_error = "" if cookies else tr("no cookies of the Bigo domains found")
            self._loading = False
        LOG.info("Chrome cookies for Bigo loaded into memory: count=%d; values are not written to the log", len(cookies))
        return cookies

    def status(self) -> str:
        if not self.enabled:
            return tr("○ Chrome cookies are off (auth.chrome_cookies) · public broadcasts are recorded")
        with self._lock:  # only a snapshot of the fields: a load in progress does not hold this lock
            cookies, error = len(self._cookies), self._last_error
        if cookies and error:
            return tr("● Chrome connected · Bigo cookies: {count} (refresh failed: {error})", count=cookies, error=error)
        if cookies:
            return tr("● Chrome connected · Bigo cookies: {count}", count=cookies)
        if error:
            return tr("! Chrome: {error} · public broadcasts will keep being recorded", error=error)
        return tr("… Checking the Bigo cookies in Chrome…")


class TokenUnavailable(RuntimeError):
    """Playback could not be authorized; no stream-availability verdict was obtained."""


class TokenCache:
    """Shared short-lived BIGO API token so parallel room probes don't each request one."""

    TTL = 20
    PAUSE_AFTER_FAILURE = 60  # after a round in which every try was refused; doubled for each further refused round
    MAX_PAUSE = 120  # ... up to this: a longer pause is shared by every room and made recordings start late
    RETRY_DELAYS = (0, 1, 3)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = ""
        self._expires_at = 0.0
        self._retry_at = 0.0
        self._refused_rounds = 0  # rounds in a row in which every try was refused

    def get(self, plugin) -> str:
        with self._lock:
            now = time.monotonic()
            if self._value and now < self._expires_at:
                LOG.debug("Using the shared cached Bigo token")
                return self._value
            if now < self._retry_at:
                raise TokenUnavailable(tr("Bigo token issuing is paused for another {seconds} s", seconds=max(1, int(self._retry_at - now))))
            last_error: Exception | None = None
            for attempt, delay in enumerate(self.RETRY_DELAYS, 1):
                if delay:
                    time.sleep(delay)
                try:
                    token = plugin._get_token()
                except Exception as exc:
                    last_error = exc
                    LOG.warning(
                        "Could not get a Bigo token, attempt=%d/%d", attempt, len(self.RETRY_DELAYS), exc_info=True
                    )
                    continue
                self._value = token
                self._expires_at = time.monotonic() + self.TTL
                self._retry_at = 0.0
                self._refused_rounds = 0
                LOG.debug("Got a new Bigo token, length=%d, attempt=%d", len(token), attempt)
                return token
            self._refused_rounds += 1
            pause = min(self.MAX_PAUSE, self.PAUSE_AFTER_FAILURE * 2 ** (self._refused_rounds - 1))
            self._retry_at = time.monotonic() + pause
            LOG.error("Bigo refused all token attempts; the next attempt is not sooner than in %d s", pause)
            assert last_error is not None
            raise TokenUnavailable(tr("Bigo playback token request failed; check playback in a signed-in browser")) from last_error

    def invalidate(self, token: str) -> None:
        with self._lock:
            if self._value == token:
                self._value = ""
                self._expires_at = 0.0
                LOG.debug("The Bigo token cache was reset after the API refused")

