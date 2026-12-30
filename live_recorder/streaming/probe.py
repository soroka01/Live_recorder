"""Asking BIGO whether a room is on air: the page of the room, the public API and the HLS stream (through streamlink)."""
from __future__ import annotations

import html
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import rookie_cookies
import streamlink
from streamlink.plugins.bigo import BigoHLSStream

from ..core.http import USER_AGENT
from ..core.logging_setup import LOG
from ..i18n import mark, tr
from ..rooms import Room
from ..sites import SITE_BIGO
from .auth import ChromeCookies, TokenCache, TokenUnavailable

API_ATTEMPTS = 3
HTTP_TIMEOUT_SECONDS = 20  # one request of the probe to the site
BIGO_ORIGIN = "https://www.bigo.tv"
_LIVE_RE = re.compile(r'\.aliOSUrl="[^"]*roomid=(\d+)')
_OG_IMAGE_RES = (
    re.compile(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', re.IGNORECASE),
    re.compile(r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', re.IGNORECASE),
)


@dataclass(frozen=True)
class ProbeResult:
    is_live: bool
    stream: object | None = None
    cover: str = ""  # picture of the room (for the web dashboard); empty if the page gave none
    topic: str = ""  # what the broadcaster wrote as the title of the stream
    nick: str = ""
    private: bool = False  # on air, but a paid (Premium) show that an anonymous visitor cannot get into: Tango only (see PRIVATE_TEXT)


def page_reports_live(page_html: str) -> bool:
    match = _LIVE_RE.search(page_html)
    return bool(match and match.group(1) != "0")


def page_cover(page_html: str) -> str:
    """The room's picture from the page's og:image (the same still BIGO shows in its listings)."""
    for pattern in _OG_IMAGE_RES:
        match = pattern.search(page_html)
        if match:
            url = html.unescape(match.group(1)).strip()
            return url if url.startswith("https://") else ""
    return ""


@dataclass(frozen=True)
class HlsTiming:
    """How a streamlink session reads an HLS stream: the same for both sites (Tango adds the age of its CDN token, `tango/stream.py`)."""

    stream_timeout: float = 20.0  # no new segment for this long: the reader raises OSError("Read timeout") and the recording ends
    segment_timeout: float = 20.0  # one segment download
    segment_attempts: int = 3


def set_hls_options(session: streamlink.Streamlink, headers: dict[str, str], timing: HlsTiming) -> None:
    """The options both sites' sessions share: a browser's headers and the timeouts of the reader."""
    session.set_option("http-headers", headers)
    session.set_option("stream-timeout", timing.stream_timeout)
    session.set_option("stream-segment-timeout", timing.segment_timeout)
    session.set_option("stream-segment-attempts", timing.segment_attempts)


class RoomProbe(Protocol):
    """Asks BIGO whether a room is on air (the monitor's and the live view's source of truth; tests put a fake in its place)."""

    def probe(self, room: Room) -> ProbeResult: ...


class SiteDisabled(RuntimeError):
    """A room's site is switched off in config.json: the text is the room's status, the monitor logs it without a traceback."""


class SiteThrottled(RuntimeError):
    """A site pushed back: too many requests (429), a block (403, Bigo only) or a challenge page (`cf-mitigated: challenge`).
    The monitor keeps away from the site for `retry_after` seconds at least (None: the site named no time) and counts it."""

    def __init__(self, site: str, status: int, retry_after: float | None = None) -> None:
        super().__init__(tr("the site is limiting requests (HTTP {status})", status=status))
        self.site = site
        self.status = status
        self.retry_after = retry_after


# 403 is a block at Bigo; this file is Bigo's only (Tango has its own probe, and its tokens live seconds: a pause cannot save them).
_THROTTLE_STATUSES = (429, 403)
_CHALLENGE_HEADER = "cf-mitigated"  # "challenge" in the answer of a Cloudflare that wants a browser; judged by this header alone


def retry_after_seconds(value: str | None, now: datetime | None = None) -> float | None:
    """The `Retry-After` header: a number of seconds or an HTTP date; None when it is absent or makes no sense."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        seconds = (moment - (now or datetime.now(moment.tzinfo))).total_seconds()
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def throttled_by(site: str, response: object) -> SiteThrottled | None:
    """The answer of a site that is pushing back, or None when the response (anything with `status_code` and `headers`) is an
    ordinary one."""
    headers = getattr(response, "headers", None) or {}
    status = getattr(response, "status_code", 0)
    challenge = str(headers.get(_CHALLENGE_HEADER) or "").strip().lower() == "challenge"
    if status not in _THROTTLE_STATUSES and not challenge:
        return None
    return SiteThrottled(site, int(status), retry_after_seconds(headers.get("Retry-After")))


TANGO_DISABLED_TEXT = mark("Tango is off in config.json (tango.enabled)")  # a template: the status of such a room, and the refusal to add one
PRIVATE_TEXT = "PRIVATE"  # the label of a paid (Premium) Tango show: the status of the room, its topic and the log line


class SiteProbe:
    """The probe the monitor and the live view use: hands each room to the probe of its site (`Room.site_name`). `disabled` names the
    sites that are switched off, with the text to show for their rooms (`SiteDisabled`); a site with no probe at all is a plain error."""

    def __init__(self, probes: Mapping[str, RoomProbe], disabled: Mapping[str, str] | None = None) -> None:
        self.probes = dict(probes)
        self.disabled = dict(disabled or {})

    def probe(self, room: Room) -> ProbeResult:
        site = room.site_name
        if site in self.disabled:
            raise SiteDisabled(self.disabled[site])
        probe = self.probes.get(site)
        if probe is None:
            raise RuntimeError(tr("There is no broadcast check for the site “{site}”", site=site))
        return probe.probe(room)


class BigoProbe:
    """The real probe: the room's page, then the BIGO API with a shared token, the cookies of the local Chrome if enabled."""

    def __init__(self, cookies: ChromeCookies, tokens: TokenCache, http_timeout: float = HTTP_TIMEOUT_SECONDS) -> None:
        self.cookies = cookies
        self.tokens = tokens
        self.http_timeout = http_timeout

    def new_streamlink_session(self) -> streamlink.Streamlink:
        session = streamlink.Streamlink()
        set_hls_options(session, {"User-Agent": USER_AGENT, "Referer": BIGO_ORIGIN + "/"}, HlsTiming())
        cookies = self.cookies.get()
        if cookies:
            session.http.cookies.update(rookie_cookies.to_cookiejar(cookies))
        return session

    @staticmethod
    def _request(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """One HTTP call of the probe. A site that pushes back becomes `SiteThrottled`; any other failure goes on as it was.

        streamlink's session raises on an HTTP error status (`PluginError`, the `requests` error is in `.err`), so the answer
        of the site is looked for there as well as in a response that came back."""
        try:
            response = call(*args, **kwargs)
        except Exception as exc:
            answer = getattr(getattr(exc, "err", None), "response", None)  # (not `or`: a response of status 4xx is falsy)
            if answer is None:
                answer = getattr(exc, "response", None)
            pushed = throttled_by(SITE_BIGO, answer)
            if pushed is None:
                raise
            raise pushed from exc
        pushed = throttled_by(SITE_BIGO, response)
        if pushed is not None:
            raise pushed
        return response

    def _fetch_room_info(self, session: streamlink.Streamlink, plugin, room: Room) -> dict:
        """Ask the BIGO API for the room state, retrying with a fresh token on rejection."""
        info: dict = {}
        for attempt in range(1, API_ATTEMPTS + 1):
            token = self.tokens.get(plugin)
            response = self._request(
                session.http.post,
                plugin._URL_API,
                data={"siteId": room.room_id, "verify": "", "mk": "", "token": token, "supportHevc": "0"},
                headers={
                    "Origin": BIGO_ORIGIN,
                    "Referer": room.url,
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                timeout=self.http_timeout,
            )
            body = response.json()
            LOG.debug(
                "Bigo API: id=%s attempt=%d http=%s code=%r msg=%r",
                room.room_id, attempt, response.status_code, body.get("code"), body.get("msg"),
            )
            if body.get("code") != 0:
                self.tokens.invalidate(token)
                if attempt < API_ATTEMPTS:
                    continue
                raise RuntimeError(tr("Bigo API: {reason}", reason=body.get("msg") or body.get("code")))
            info = body.get("data") or {}
            LOG.debug(
                "Bigo state: id=%s alive=%r needLogin=%r roomId=%r hls=%s cdn_count=%d",
                room.room_id, info.get("alive"), info.get("needLogin"), info.get("roomId"),
                bool(info.get("hls_src")), len(info.get("cdn_src") or []),
            )
            if not info.get("needLogin"):
                break
        return info

    def probe(self, room: Room) -> ProbeResult:
        """Get status independently from stream availability.

        BIGO can report an active mobile-only/multi-guest room while withholding
        hls_src. Streamlink currently treats that case as offline, so use the
        site's room state for status and its protected HLS URL only for recording.
        """
        LOG.debug("Room check started: %s (%s)", room.folder_name, room.url)
        session = self.new_streamlink_session()
        keep = False  # only a session that a recording will read from stays open
        try:
            result = self._probe_with(session, room)
            keep = result.stream is not None
            return result
        finally:
            if not keep:
                session.http.close()  # (also when the check fails: connections would pile up with every poll)

    def _probe_with(self, session: streamlink.Streamlink, room: Room) -> ProbeResult:
        page = self._request(session.http.get, room.url, timeout=self.http_timeout)
        page_live = page_reports_live(page.text)
        LOG.debug(
            "Room page: id=%s http=%s bytes=%s page_live=%s",
            room.room_id, page.status_code, len(page.content), page_live,
        )
        cover = page_cover(page.text)
        if not page_live:
            LOG.debug("Room is offline by its page: %s", room.folder_name)
            return ProbeResult(False, None, cover=cover)

        try:
            _, plugin_class, resolved_url = session.resolve_url(room.url)
            info = self._fetch_room_info(session, plugin_class(session, resolved_url), room)
        except (SiteThrottled, TokenUnavailable):
            raise  # not "online, no HLS": the monitor keeps away from the site for a while and counts it
        except Exception:
            LOG.exception("Room %s is online, but its HLS could not be fetched", room.folder_name)
            return ProbeResult(True, None, cover=cover)

        snapshot = str(info.get("snapshot") or "").strip()
        cover = snapshot if snapshot.startswith("https://") else cover
        topic = " ".join(str(info.get("roomTopic") or "").split())[:200]
        nick = " ".join(str(info.get("nick_name") or "").split())[:80]
        hls_url = str(info.get("hls_src") or "").strip()
        if hls_url:
            LOG.info("Room is online, HLS is available: %s", room.folder_name)
            return ProbeResult(True, BigoHLSStream(session, hls_url), cover=cover, topic=topic, nick=nick)
        LOG.info("Room is online, but no public HLS is available: %s", room.folder_name)
        return ProbeResult(True, None, cover=cover, topic=topic, nick=nick)
