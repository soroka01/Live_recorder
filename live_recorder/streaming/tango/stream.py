"""The video of a Tango broadcast: `TangoStream` is what the monitor hands to the recorder and the live view (they call only `open()`,
then `read(n)` / `close()` on what it returns), `TangoReader` is the reader. Every `open()` is independent: it makes its own streamlink
session, fills its cookie jar with a FRESH CDN token before the first request to the CDN (the master playlist needs it), registers the
jar with the token service (which keeps the token fresh while the reader lives) and returns a reader whose `close()` stops that first.

`Verdict` / `WatchEntry`: what `watch` said about a broadcast (kind, status, master playlist URL). The probe makes one per broadcast and
shares it with every stream of that broadcast; `open()` asks `watch` again when the verdict is older than `TangoTiming.rewatch_after`
(the master URL is only known to be good for a while)."""
from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from typing import Any, Callable

import streamlink
from streamlink.stream.hls import HLSStream

from ...core.http import USER_AGENT
from ...core.logging_setup import LOG
from ...i18n import localize, tr
from ...i18n.reasons import reason_of
from ..probe import PRIVATE_TEXT, HlsTiming, set_hls_options
from .api import TangoApi, TangoError, TokenData, WatchResult
from .tokens import CdnTokenService, cookie_domain, write_cookies

KIND_PUBLIC = "PUBLIC"
STATUS_LIVING = "LIVING"
STATUS_UNAUTHORIZED = "FAILED_UNAUTHORIZED"  # `watch` code: this broadcast needs a Tango account


@dataclass(frozen=True)
class StreamTiming(HlsTiming):
    """How a reader is set up (the timeouts of the reader are `HlsTiming`'s, as at Bigo); a stream keeps it as `timing` and reads it when it opens."""

    token_max_age: float = 3.0  # the token a reader starts with is at most this old


@dataclass(frozen=True)
class Verdict:
    """The answer of `watch` for one broadcast and when it was asked (on the API's clock)."""

    stream_id: str
    account_id: str
    kind: str
    status: str
    master_url: str
    thumbnail: str
    watched_at: float
    # Only for a refusal (FAILED_UNAUTHORIZED): is it a paid Premium show? True/False from the stream page, None = not known (the page
    # could not be read: asked again at the next refresh). The page is read once per broadcast, see TangoProbe._entry.
    private: bool | None = None

    @classmethod
    def of(cls, result: WatchResult, stream_id: str, now: float) -> "Verdict":
        return cls(stream_id, result.account_id, result.kind, result.status, result.master_url, result.thumbnail, now)

    @property
    def problem(self) -> str:
        """Why this broadcast cannot be recorded ("" when it can): a short text (a `tr()` one) for the card of the room."""
        if self.status == STATUS_UNAUTHORIZED:  # the site asks a visitor to register: not a thing an anonymous viewer can get around
            if self.private:  # a paid (Premium) show: entering costs a gift
                return PRIVATE_TEXT
            return tr("broadcast only for signed-in Tango users (cannot be recorded anonymously)")
        if self.status.startswith("FAILED"):  # the code of a `watch` that failed (FAILED_TERMINATED...): the broadcast is over
            return tr("broadcast unavailable ({status})", status=self.status)
        if self.kind != KIND_PUBLIC:
            return tr("closed broadcast ({kind})", kind=self.kind or tr("kind unknown"))
        if self.status != STATUS_LIVING:
            return tr("broadcast is not on air ({status})", status=self.status or tr("status unknown"))
        if not self.master_url:
            return tr("Tango provided no link to the stream")
        return ""


class WatchEntry:
    """The current verdict of a broadcast, shared by the probe and by every stream of the broadcast."""

    def __init__(self, verdict: Verdict) -> None:
        self._verdict = verdict
        self._lock = threading.Lock()  # one `watch` at a time for this broadcast (held across the call)

    @property
    def verdict(self) -> Verdict:
        return self._verdict

    def update(self, verdict: Verdict) -> None:
        with self._lock:
            self._verdict = verdict

    def renew(self, api: TangoApi) -> Verdict | None:
        """The verdict to open a stream with: the stored one while it is younger than `rewatch_after`, else a new `watch`. None when
        the broadcast is over or cannot be recorded any more (the stored verdict says why). TangoError when `watch` fails."""
        with self._lock:
            current = self._verdict
            if api.clock() - current.watched_at <= api.timing.rewatch_after:
                return current
            result = api.watch(current.stream_id)
            now = api.clock()
            if not result.ok:
                self._verdict = replace(current, status=result.code, watched_at=now)
                return None
            self._verdict = Verdict.of(result, current.stream_id, now)
            return self._verdict if not self._verdict.problem else None


def _rank(stream: Any) -> tuple[int, int]:
    """(pixels, bandwidth) of a variant, from the master playlist it came from; (0, 0) if that is not known."""
    multivariant = getattr(stream, "multivariant", None)
    for playlist in getattr(multivariant, "playlists", ()):
        if playlist.uri == getattr(stream, "url", None):
            info = playlist.stream_info
            size = info.resolution
            return (size.width * size.height if size else 0, info.bandwidth or 0)
    return (0, 0)


def best_variant(streams: dict[str, Any]) -> Any:
    """The variant with the most pixels (then the highest bandwidth); the first one when nothing tells them apart."""
    return max(streams.values(), key=_rank)


class _NoData:
    """The reader of a broadcast that had ended by the time it was opened: it has nothing to give (the recorder finishes at once)."""

    def read(self, size: int = -1) -> bytes:
        return b""

    def close(self) -> None:
        pass


class TangoReader:
    """Wraps the reader of streamlink. `close()` first takes the session's cookie jar away from the token service (so that no refresher
    outlives its readers), then closes the inner reader (which can take a while: it waits for its download threads)."""

    def __init__(self, inner: Any, session: streamlink.Streamlink, tokens: CdnTokenService, jar: Any) -> None:
        self._inner = inner
        self._session = session
        self._tokens = tokens
        self._jar = jar
        self._closed = False
        self._lock = threading.Lock()

    def read(self, size: int = -1) -> bytes:
        return self._inner.read(size)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._tokens.unregister(self._jar)
        try:
            self._inner.close()
        finally:
            self._session.http.close()


class TangoStream:
    """A Tango broadcast that can be opened as often as needed (the recorder and every live view open it)."""

    def __init__(
        self,
        api: TangoApi,
        tokens: CdnTokenService,
        entry: WatchEntry,
        label: str,
        timing: StreamTiming | None = None,
        session_factory: Callable[[], streamlink.Streamlink] = streamlink.Streamlink,
    ) -> None:
        self.api = api
        self.tokens = tokens
        self.entry = entry
        self.label = label  # for the log: the room's folder name
        self.timing = timing if timing is not None else StreamTiming()
        self.session_factory = session_factory

    def new_streamlink_session(self) -> streamlink.Streamlink:
        """Set up like Bigo's (a browser's headers, 20 s timeouts, 3 attempts), but with Tango's headers and no Chrome cookies."""
        session = self.session_factory()
        set_hls_options(session, {"User-Agent": USER_AGENT, "Referer": "https://www.tango.me/", "Origin": "https://www.tango.me"}, self.timing)
        return session

    def _fresh_token(self) -> TokenData:
        """A token for the master playlist. One failed fetch is tried once more after `TokenTiming.retry`: a blip of the network or of
        the token endpoint must not cost the room a session (ffmpeg is already running here) and a 30 s backoff. A second failure
        is the caller's: TangoError."""
        try:
            return self.tokens.fresh(self.timing.token_max_age)
        except TangoError as exc:
            LOG.info("Tango: no CDN token when opening the stream %s (%s), trying once more", self.label, localize(reason_of(exc), "en"))
            self.api.sleep(self.tokens.timing.retry)
            return self.tokens.fresh(self.timing.token_max_age)

    def open(self) -> Any:
        """A new reader. May raise TangoError (no network, a refused token) or OSError (the CDN refused the master playlist); a
        broadcast that has ended gives a reader with no data (the recording ends and the room is looked at again). A failed token
        request is repeated once before it counts as an error."""
        verdict = self.entry.renew(self.api)
        if verdict is None:
            LOG.info("Tango: the broadcast %s ended before the stream was opened", self.label)
            return _NoData()
        token = self._fresh_token()
        session = self.new_streamlink_session()
        jar = session.http.cookies
        domain = cookie_domain(verdict.master_url)
        try:
            write_cookies(jar, domain, token)  # BEFORE the master playlist is fetched: the CDN refuses it without the cookies
            streams = HLSStream.parse_variant_playlist(session, verdict.master_url)
            if not streams:
                raise OSError(tr("Tango: there are no streams in the master playlist"))
            best = best_variant(streams)
            self.tokens.register(jar, domain)
            try:
                reader = best.open()
            except BaseException:
                self.tokens.unregister(jar)
                raise
        except BaseException:
            session.http.close()
            raise
        return TangoReader(reader, session, self.tokens, jar)
