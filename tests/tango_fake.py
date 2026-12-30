"""A fake Tango (tango.me) for the tests: one local HTTP server that plays the web site, the gateway and the CDN of the protocol
described in the project notes (an anonymous visitor: check-in, alias, live id, watch, profile, CDN token, HLS over MPEG-TS).
No real network is involved. Every URL that Tango would give out points back at this server, so `base_url` is all a client needs:
gateway, www and CDN share the host and differ by path (the real design takes the CDN host from the `watch` answer).

    from tango_fake import TangoFake, ManualClock

    with TangoFake() as fake:                          # or fake.start() ... fake.stop()
        fake.add_streamer("DemoAccount01XXXXXXXXX", ["demostreamer01"], "Storm Tiger")      # live by default
        # client side: TangoApi(gateway_url=fake.base_url, web_url=fake.base_url, ...)

Setup / URLs
    TangoFake(clock=None, *, payload=None, cache_dir=None, token_ttl=10, playlist_max_age=10.0, segment_max_age=20.0,
              window=6, alias_case_sensitive=True, country="CH")
        clock: a callable returning unix seconds (default time.time); ManualClock(start).advance(s) is the injectable one. The clock
        drives token issue/age, the sliding playlist window, PROGRAM-DATE-TIME and the timed failures; nothing else reads real time.
        payload: a TsPayload to use instead of the cached ffmpeg one (see get_payload); cache_dir: where the generated TS lives
        (default <harness.WORK>/tango_fake_ts, so LIVE_TEST_SANDBOX moves it); the TS is generated ONCE and reused by every process.
    start() / stop() / `with`; base_url ("http://127.0.0.1:<port>"), gateway_url, web_url, cdn_url (all the same);
    stop() closes the listener and every open connection and joins the thread.

Streamers and scenarios (all thread-safe, all take effect on the next request)
    add_streamer(account_id=None, aliases=(), name="", live=True, kind="PUBLIC", landscape=False) -> Streamer
        account_id None = a generated 22-char id; `aliases` is a str or a list (several aliases per streamer, all convert to the
        same account; aliases[0] is "the handle"); live=True starts a broadcast with a fresh stream id.
    set_live(account_id, bool)            going live starts a NEW broadcast (new stream id, new master/playlist hashes, new sequence);
                                          going offline = end_stream(account_id) with its defaults
    end_stream(account_id, mode="endlist", stale_id=False)
                                          the broadcast ends: the live-id endpoint answers 404 (stale_id=True: it still answers the
                                          old id), watch answers FAILED_TERMINATED, the www page turns generic; the CDN either keeps
                                          serving a frozen playlist with #EXT-X-ENDLIST (mode "endlist") or answers 404 (mode "404")
    set_kind(account_id, "PRIVATE")       non-PUBLIC: watch still says code OK with that streamKind but gives NO masterListUrl, and
                                          the CDN answers 403 (an assumption, see the report); set_status(account_id, "PAUSED") changes
                                          details.stream.status; update_streamer(account_id, name=, aliases=, landscape=, kind=,
                                          status=, thumbnail=) edits the rest (a changed alias list shows in profile/alias at once)
    set_premium(account_id, hot=False)    the CURRENT broadcast becomes a paid (Premium) show, as seen on the real network: watch answers
                                          {"code": "FAILED_UNAUTHORIZED"} (no details, like for any broadcast an anonymous visitor may
                                          not watch), the www page is titled "<name> (@<alias0>) - Premium Live on Tango" ("Premium
                                          Hot Live" with hot=True) and has no VideoObject JSON-LD, the CDN answers 403; the live-id
                                          endpoint still gives the id. clear_premium(account_id) makes it a plain broadcast again;
                                          a NEW broadcast (set_live False/True) is never premium.
    fail(endpoint, seconds=None, status=503, count=None, drop=False)
                                          the endpoint answers `status` (or, drop=True, closes the connection without an answer)
                                          for `seconds` of the injectable clock and/or the next `count` requests; both None = until
                                          clear_failures(). `endpoint` is one name, a tuple of names, or "*" for all.
    clear_failures(endpoint=None)         remove the injected failure(s)
    invalidate_visitors()                 every issued visitor JWT is rejected from now on ("Jwt is invalid"): a client must check in
                                          again (the 401 -> renew -> retry path)
    block_visitor(endpoint=TOKEN, status=403)
                                          as seen on the real network after ~20 minutes: EVERY visitor that has checked in so far is
                                          refused with `status` by that endpoint (a name, a tuple, or "*" for every gateway call: alias,
                                          stream_id, watch, profile, token), while a visitor that checks in AFTER this call is served
                                          normally. The cookie decides, not the address: the same client with a new check-in works.
                                          Calls add up (per visitor, the union of the endpoints). unblock_visitors() lifts it for all.
    Endpoint names: CHECK_IN "check_in", ALIAS "alias", STREAM_ID "stream_id", WATCH "watch", PROFILE "profile", TOKEN "token",
    PAGE "page" (www stream page and profile page), MASTER "master", PLAYLIST "playlist", SEGMENT "segment", IMAGE "image",
    OTHER "other" (404). ENDPOINTS lists them.

Looking at what happened
    hits(endpoint=None) -> int            requests received (including failed/401 ones); None = all
    statuses(endpoint) -> {status: count}; reset_stats() clears counters and the request log (not the scenario state)
    requests(endpoint=None) -> [RequestRecord]   one record per request: endpoint, method, path, query, headers (lower-case names),
        cookies (what the client sent), at (clock), status, token_age (age in seconds of the `tt` token a CDN request carried, None
        if none/invalid), note ("stale token", "missing cookie tt", "visitor cookie missing", "injected failure", ...)
    cdn_requests() -> master/playlist/segment records (the cookies/tokens each CDN request carried)
    tokens_issued, visitors_issued          counters;  watches(account_id) -> number of watch calls for the CURRENT broadcast
    streamer(account_id) -> Streamer; stream_id(account_id) -> str | None (the live one); page_url(account_id) (the www
    /stream/<id> link); profile_url(alias); master_url(account_id); account_for_alias(alias)

Endpoints (paths as in the notes; every answer is HTTP/1.1 with Content-Length, keep-alive)
    POST /visitor-lobby/api/public/visitors/v1/check-in?appId=tango    411 without Content-Length; 200 {"analyticsKey","countryCode"}
        + Set-Cookie Tango-VT / Tango-SD (carries sessionTokenValidUntilSec) / Tango-DeviceId
    Every other gateway call needs a valid Tango-VT cookie: no cookie -> 401 "Jwt is missing", unknown/invalidated -> 401 "Jwt is invalid".
    GET /visitors/profilealias/api/alias/convert?alias=   200 account id | 200 EMPTY body (unknown alias; matching is exact case)
    GET /showroom-streams/api/public/stream/v1/id?broadcasterId=   200 stream id (live) | 404 empty
    POST /visitors/stream/client/v2/stream/<id>/watch?requestId=   GET -> 400 "method not supported"; JSON {"code": OK |
        FAILED_TERMINATED (ended) | FAILED_EXPIRED (never existed), "details": {stream{status, streamKind, encryptedAccountId,
        thumbnail, landscape, masterListUrl, ldUrl, sdUrl, hdUrl, previewUrl}, viewerCount, tags, nsfw, viewInfo{hlsStreamInfo{masterUrl}}}}
        (no `details` key on a FAILED_* answer); every call raises viewerCount (a viewer join)
    GET /proxycador/api/profiles/v2/single?id=   basicProfile{accountId, firstName, aliases[{alias, aliasType}], profilePictureUrl,
        profileThumbnailUrl}, liveStats, followStats; unknown id -> 404
    GET /stream/token-data/v1/web/visitor   {"token","expireAt","ttlSeconds":10,"username": analyticsKey}; token = a signed base64
        string (with '=' padding) of its issue time, so the CDN knows its age
    GET /stream/<22 chars>   the www page: live broadcast -> og:title "<name> (@<alias0>) is Live on Tango", og:image, JSON-LD
        VideoObject with isLiveBroadcast/startDate; otherwise the generic "Tango - Live Video Chat" page. GET /<alias> -> 302 to
        /stream/<id> while live, else the generic page. (No check-in needed for pages.)
    CDN: GET /v2/<hash>/master.m3u8 (version 7, 2 variants with BANDWIDTH/RESOLUTION: 1280x720 and 640x360, 720x1280 / 360x640 when
        not landscape, relative variant URLs /v2/<hash>/live.m3u8?m=..&tech=lhls); GET /v2/<hash>/live.m3u8 (TARGETDURATION 1,
        MEDIA-SEQUENCE, a sliding window of `window` 1-second segments, PROGRAM-DATE-TIME + EXTINF:1.000 per segment); GET
        /v2/sh/<h>/<h>/<n>.ts (MPEG-TS). Master and playlists need the cookies ttu, tt, tte with a `tt` issued by this server not
        older than playlist_max_age (10 s) else 401 "Error 54113 Varnish"; segments need the same cookies and accept a token up to
        segment_max_age (20 s). Query strings (username=, tech=, m=) are ignored. Both variants serve the same TS payload.
    GET /img/{thumb,profile}/<x>.png   a small PNG (cover images)
The TS payload: ffmpeg (the harness one) generates ~32 s of 640x360 H.264 + AAC cut into 1-second segments once and caches it in
cache_dir; the segments are served cyclically with PTS/DTS/PCR and continuity counters rewritten for every loop, so the stream is
seamless for as long as a test runs and the media sequence keeps growing.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, urlsplit

CHECK_IN, ALIAS, STREAM_ID, WATCH, PROFILE, TOKEN = "check_in", "alias", "stream_id", "watch", "profile", "token"
PAGE, MASTER, PLAYLIST, SEGMENT, IMAGE, OTHER = "page", "master", "playlist", "segment", "image", "other"
ENDPOINTS = (CHECK_IN, ALIAS, STREAM_ID, WATCH, PROFILE, TOKEN, PAGE, MASTER, PLAYLIST, SEGMENT, IMAGE, OTHER)
CDN_ENDPOINTS = (MASTER, PLAYLIST, SEGMENT)

PAYLOAD_SECONDS = 32
TS_PACKET = 188
TICKS = 90000  # MPEG-TS clock
KEEP_BEHIND = 10  # segments older than the window that are still served (a slow client)
VARIANTS = (("hd", 1280, 720, 2_300_000), ("sd", 640, 360, 900_000))
BAD_TOKEN_BODY = "<html><body><h1>Error 54113 Varnish</h1><p>Error 54113 Varnish cache server: access denied</p></body></html>"


class ManualClock:
    """The injectable clock: `clock()` returns the unix time it holds; `advance(seconds)` moves it."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self.now += seconds
            return self.now


# ----------------------------------------------------------------------------------------------------------------------------
# The TS payload: generated once by ffmpeg, served as an endless stream by rewriting the timestamps of every loop.
# ----------------------------------------------------------------------------------------------------------------------------
def _ffmpeg() -> str:
    try:
        from harness import ffmpeg_exe  # the tests folder is on sys.path in every suite

        return ffmpeg_exe()
    except ImportError:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()


def default_cache_dir() -> Path:
    try:
        from harness import WORK

        return WORK / "tango_fake_ts"
    except ImportError:
        return Path(tempfile.gettempdir()) / "live_tests" / "tango_fake_ts"


@dataclass
class _Segment:
    data: bytes
    cc: list  # offsets of every packet whose continuity counter must be shifted: (offset, pid)
    pcr: list  # offsets of the packets that carry a PCR
    pts: list  # (offset of the PTS, offset of the DTS or -1)


class TsPayload:
    """A cycle of 1-second MPEG-TS segments; `segment(index)` renders segment `index` of the endless stream."""

    def __init__(self, raw: list[bytes], durations: list[float], generated_seconds: float = 0.0) -> None:
        self.generated_seconds = generated_seconds  # how long ffmpeg took in THIS process (0 = read from the cache)
        self.load_seconds = 0.0
        self.count = len(raw)
        self.cycle_ticks = int(round(sum(durations) * TICKS))
        raw = self._trim_audio(raw, self.cycle_ticks)
        self._segments = [self._parse(item) for item in raw]
        first: dict[int, int] = {}
        last: dict[int, int] = {}
        for segment in self._segments:
            for offset, pid in segment.cc:
                cc = segment.data[offset + 3] & 15
                first.setdefault(pid, cc)
                last[pid] = cc
        self._cc_shift = {pid: (last[pid] + 1 - first[pid]) & 15 for pid in first}
        self._rendered: dict[int, bytes] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _pes_pts(data: bytes, offset: int) -> tuple[int, int] | None:
        """(stream id, PTS) of the PES that starts in the packet at `offset`, if the packet starts one."""
        if not data[offset + 1] & 0x40:
            return None
        control = (data[offset + 3] >> 4) & 3
        at = offset + 4
        if control & 2:
            at += 1 + data[at]
        if control & 1 and at + 14 <= offset + TS_PACKET and data[at:at + 3] == b"\x00\x00\x01" and 0xC0 <= data[at + 3] <= 0xEF and data[at + 7] >> 6:
            return data[at + 3], (((data[at + 9] >> 1) & 7) << 30) | (data[at + 10] << 22) | ((data[at + 11] >> 1) << 15) | (data[at + 12] << 7) | (data[at + 13] >> 1)
        return None

    @classmethod
    def _trim_audio(cls, raw: list[bytes], cycle_ticks: int) -> list[bytes]:
        """Drop the audio frames whose PTS lies a whole cycle after the first one: the next loop starts with that very frame
        (the audio of a cycle is not cut at the video boundary, so without this a frame would be delivered twice)."""
        first = None
        for data in raw:
            for offset in range(0, len(data), TS_PACKET):
                found = cls._pes_pts(data, offset)
                if found and 0xC0 <= found[0] <= 0xDF:
                    first = found[1]
                    break
            if first is not None:
                break
        if first is None:
            return raw
        limit = first + cycle_ticks
        dropping: dict[int, bool] = {}
        result = []
        for data in raw:
            kept = bytearray()
            for offset in range(0, len(data), TS_PACKET):
                pid = ((data[offset + 1] & 0x1F) << 8) | data[offset + 2]
                found = cls._pes_pts(data, offset)
                if found and 0xC0 <= found[0] <= 0xDF:
                    dropping[pid] = found[1] >= limit
                elif found:
                    dropping[pid] = False
                if not dropping.get(pid, False):
                    kept += data[offset:offset + TS_PACKET]
            result.append(bytes(kept))
        return result

    @staticmethod
    def _parse(data: bytes) -> _Segment:
        cc, pcr, pts = [], [], []
        for offset in range(0, len(data) - TS_PACKET + 1, TS_PACKET):
            if data[offset] != 0x47:
                raise ValueError("not an MPEG-TS segment")
            pid = ((data[offset + 1] & 0x1F) << 8) | data[offset + 2]
            if pid == 0x1FFF:
                continue
            start = bool(data[offset + 1] & 0x40)
            control = (data[offset + 3] >> 4) & 3
            cc.append((offset, pid))
            at = offset + 4
            if control & 2:
                length = data[at]
                if length >= 7 and data[at + 1] & 0x10:
                    pcr.append(offset + 6)
                at += 1 + length
            if control & 1 and start and at + 14 <= offset + TS_PACKET and data[at:at + 3] == b"\x00\x00\x01" and 0xC0 <= data[at + 3] <= 0xEF:
                flags = data[at + 7] >> 6
                if flags >= 2:
                    pts.append((at + 9, at + 14 if flags == 3 else -1))
        return _Segment(data, cc, pcr, pts)

    def segment(self, index: int) -> bytes:
        """Segment number `index` (0-based since the broadcast started) of the endless stream."""
        loop, slot = divmod(index, self.count)
        source = self._segments[slot]
        if loop == 0:
            return source.data
        with self._lock:
            cached = self._rendered.get(index)
        if cached is not None:
            return cached
        data = bytearray(source.data)
        delta = loop * self.cycle_ticks
        for offset, pid in source.cc:
            data[offset + 3] = (data[offset + 3] & 0xF0) | (((data[offset + 3] & 15) + loop * self._cc_shift[pid]) & 15)
        for offset in source.pcr:
            base = (data[offset] << 25) | (data[offset + 1] << 17) | (data[offset + 2] << 9) | (data[offset + 3] << 1) | (data[offset + 4] >> 7)
            base = (base + delta) & 0x1FFFFFFFF
            data[offset] = (base >> 25) & 0xFF
            data[offset + 1] = (base >> 17) & 0xFF
            data[offset + 2] = (base >> 9) & 0xFF
            data[offset + 3] = (base >> 1) & 0xFF
            data[offset + 4] = ((base & 1) << 7) | (data[offset + 4] & 0x7F)
        for pts_at, dts_at in source.pts:
            for at in (pts_at, dts_at):
                if at < 0:
                    continue
                value = (((data[at] >> 1) & 7) << 30) | (data[at + 1] << 22) | ((data[at + 2] >> 1) << 15) | (data[at + 3] << 7) | (data[at + 4] >> 1)
                value = (value + delta) & 0x1FFFFFFFF
                data[at] = (data[at] & 0xF0) | (((value >> 30) & 7) << 1) | 1
                data[at + 1] = (value >> 22) & 0xFF
                data[at + 2] = (((value >> 15) & 0x7F) << 1) | 1
                data[at + 3] = (value >> 7) & 0xFF
                data[at + 4] = ((value & 0x7F) << 1) | 1
        rendered = bytes(data)
        with self._lock:
            if len(self._rendered) > 80:
                self._rendered.clear()
            self._rendered[index] = rendered
        return rendered


_PAYLOADS: dict[tuple, TsPayload] = {}
_PAYLOAD_LOCK = threading.Lock()


def _generate(directory: Path, seconds: int) -> None:
    """Run ffmpeg into `directory`: seg_000.ts ... and out.m3u8 (1-second segments, a key frame at every segment start)."""
    command = [
        _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", str(seconds + 3),  # a few seconds more than the cycle: the audio of the last kept segment must be complete
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0",
        "-b:v", "700k", "-maxrate", "700k", "-bufsize", "1400k",
        "-c:a", "aac", "-b:a", "64k", "-ar", "48000", "-ac", "1",
        "-f", "hls", "-hls_time", "1", "-hls_list_size", "0", "-hls_segment_type", "mpegts", "-hls_flags", "independent_segments", "-hls_segment_options", "pes_payload_size=1",
        "-hls_segment_filename", str(directory / "seg_%03d.ts"), str(directory / "out.m3u8"),
    ]
    subprocess.run(command, check=True, timeout=180, capture_output=True)


def get_payload(cache_dir: Path | None = None, seconds: int = PAYLOAD_SECONDS) -> TsPayload:
    """The TS payload of this process: read from `cache_dir` when an earlier run generated it, else generated by ffmpeg (a few
    seconds, once) and cached there."""
    cache_dir = Path(cache_dir) if cache_dir is not None else default_cache_dir()
    key = (str(cache_dir), seconds)
    with _PAYLOAD_LOCK:
        if key in _PAYLOADS:
            return _PAYLOADS[key]
        started = time.monotonic()
        directory = cache_dir / f"v4_{seconds}s"
        generated = 0.0
        if not (directory / "out.m3u8").is_file():
            cache_dir.mkdir(parents=True, exist_ok=True)
            work = cache_dir / f"v4_{seconds}s.tmp{os.getpid()}"
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir()
            _generate(work, seconds)
            generated = time.monotonic() - started
            try:
                os.replace(work, directory)
            except OSError:  # another process finished first
                shutil.rmtree(work, ignore_errors=True)
        durations = [float(item) for item in re.findall(r"#EXTINF:([\d.]+)", (directory / "out.m3u8").read_text())]
        raw, kept = [], []
        for number, duration in enumerate(durations[:seconds]):
            if duration < 0.95:
                break
            raw.append((directory / f"seg_{number:03d}.ts").read_bytes())
            kept.append(duration)
        if len(raw) < seconds:
            raise RuntimeError("the generated TS payload is too short")
        payload = TsPayload(raw, kept, generated)
        payload.load_seconds = time.monotonic() - started
        _PAYLOADS[key] = payload
        return payload


def _png(width: int = 16, height: int = 16, shade: int = 90) -> bytes:
    import zlib

    def chunk(kind: bytes, body: bytes) -> bytes:
        return len(body).to_bytes(4, "big") + kind + body + (zlib.crc32(kind + body) & 0xFFFFFFFF).to_bytes(4, "big")

    rows = b"".join(b"\x00" + bytes([shade, 120, 200]) * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x02\x00\x00\x00") + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


# ----------------------------------------------------------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------------------------------------------------------
def make_id(seed: str) -> str:
    """A 22-char base64url id (the shape of Tango's account and stream ids), deterministic for a seed."""
    return base64.urlsafe_b64encode(hashlib.sha256(seed.encode("utf-8")).digest()).decode("ascii")[:22]


@dataclass
class Broadcast:
    stream_id: str
    account_id: str
    started_at: float
    number: int
    seq0: int
    master_hash: str
    stream_hash: str
    variant_hashes: dict  # variant name -> hash
    premium: str = ""  # "" | "Premium" | "Premium Hot": a paid show (see set_premium)
    ended: str | None = None  # None while live; "endlist" | "404" once over
    stale_id: bool = False
    final_head: int = 0
    watches: int = 0


@dataclass
class Streamer:
    account_id: str
    aliases: list
    name: str
    kind: str = "PUBLIC"
    landscape: bool = False
    status: str = "LIVING"
    thumbnail: str = ""
    broadcast: Broadcast | None = None  # the latest one (live or ended)

    @property
    def live(self) -> bool:
        return self.broadcast is not None and self.broadcast.ended is None


@dataclass
class RequestRecord:
    endpoint: str
    method: str
    path: str
    query: dict
    headers: dict
    cookies: dict
    at: float
    status: int = 0
    token_age: float | None = None
    note: str = ""


@dataclass
class Request:
    method: str
    path: str
    query: dict
    headers: dict
    cookies: dict
    has_length: bool
    body: bytes = b""


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    content_type: str = "text/plain; charset=utf-8"
    headers: list = field(default_factory=list)


@dataclass
class _Failure:
    status: int
    drop: bool
    until: float | None
    count: int | None


def _json(data, status: int = 200) -> Reply:
    return Reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")


def _text(text: str, status: int = 200) -> Reply:
    return Reply(status, text.encode("utf-8"))


_ROUTES = (
    (CHECK_IN, re.compile(r"^/visitor-lobby/api/public/visitors/v1/check-in$")),
    (ALIAS, re.compile(r"^/visitors/profilealias/api/alias/convert$")),
    (STREAM_ID, re.compile(r"^/showroom-streams/api/public/stream/v1/id$")),
    (WATCH, re.compile(r"^/visitors/stream/client/v2/stream/([^/]+)/watch$")),
    (PROFILE, re.compile(r"^/proxycador/api/profiles/v2/single$")),
    (TOKEN, re.compile(r"^/stream/token-data/v1/web/visitor$")),
    (PAGE, re.compile(r"^/stream/([^/]+)$")),
    (MASTER, re.compile(r"^/v2/([0-9a-f]+)/master\.m3u8$")),
    (PLAYLIST, re.compile(r"^/v2/([0-9a-f]+)/live\.m3u8$")),
    (SEGMENT, re.compile(r"^/v2/sh/([0-9a-f]+)/([0-9a-f]+)/(\d+)\.ts$")),
    (IMAGE, re.compile(r"^/img/(thumb|profile)/([^/]+)\.png$")),
    (PAGE, re.compile(r"^/([^/]*)$")),  # "/" and "/<alias>"
)


class TangoFake:
    """The fake server. See the module docstring for the API."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        *,
        payload: TsPayload | None = None,
        cache_dir: Path | None = None,
        token_ttl: int = 10,
        playlist_max_age: float = 10.0,
        segment_max_age: float = 20.0,
        window: int = 6,
        alias_case_sensitive: bool = True,
        country: str = "CH",
    ) -> None:
        self.clock = clock or time.time
        self.token_ttl = token_ttl
        self.playlist_max_age = playlist_max_age
        self.segment_max_age = segment_max_age
        self.window = window
        self.alias_case_sensitive = alias_case_sensitive
        self.country = country
        self._payload = payload
        self._cache_dir = cache_dir
        self._lock = threading.RLock()
        self._secret = secrets.token_bytes(16)
        self._streamers: dict[str, Streamer] = {}
        self._broadcasts: dict[str, Broadcast] = {}
        self._by_master: dict[str, Broadcast] = {}
        self._by_variant: dict[str, tuple[Broadcast, tuple]] = {}
        self._visitors: dict[str, str] = {}  # Tango-VT value -> analytics key
        self._failures: dict[str, _Failure] = {}
        self._blocked: dict[str, tuple[frozenset, int]] = {}  # Tango-VT value -> (endpoints that refuse it, status): see block_visitor
        self._hits: Counter = Counter()
        self._statuses: dict[str, Counter] = defaultdict(Counter)
        self._log: list[RequestRecord] = []
        self._broadcast_counter = 0
        self.tokens_issued = 0
        self.visitors_issued = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""
        self.start_seconds = 0.0  # how long start() took (the payload load/generation is reported separately)
        self.png = _png()

    # ---- lifecycle -------------------------------------------------------------------------------------------------------
    gateway_url = property(lambda self: self.base_url)
    web_url = property(lambda self: self.base_url)
    cdn_url = property(lambda self: self.base_url)

    @property
    def payload(self) -> TsPayload:
        if self._payload is None:
            self._payload = get_payload(self._cache_dir)
        return self._payload

    def start(self) -> "TangoFake":
        began = time.monotonic()
        _ = self.payload  # a TS generation (first run only) happens here, before the listener exists
        loaded = time.monotonic()
        server = _Server(("127.0.0.1", 0), _Handler)
        server.fake = self
        self._server = server
        self.base_url = f"http://127.0.0.1:{server.server_address[1]}"
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, name="tango-fake", daemon=True)
        self._thread.start()
        self.start_seconds = time.monotonic() - loaded
        self.payload_seconds = loaded - began
        return self

    def stop(self) -> None:
        server, thread = self._server, self._thread
        if server is None:
            return
        self._server = None
        server.shutdown()
        server.server_close()
        server.close_connections()
        if thread is not None:
            thread.join(5)
        self._thread = None

    def __enter__(self) -> "TangoFake":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---- scenario API ----------------------------------------------------------------------------------------------------
    def add_streamer(self, account_id: str | None = None, aliases=(), name: str = "", live: bool = True, kind: str = "PUBLIC", landscape: bool = False) -> Streamer:
        if isinstance(aliases, str):
            aliases = [aliases]
        with self._lock:
            account_id = account_id or make_id(f"account-{len(self._streamers)}-{secrets.token_hex(4)}")
            if account_id in self._streamers:
                raise ValueError(f"streamer {account_id} already exists")
            streamer = Streamer(account_id, list(aliases), name, kind, landscape)
            self._streamers[account_id] = streamer
            if live:
                self._start_broadcast(streamer)
            return streamer

    def _start_broadcast(self, streamer: Streamer) -> Broadcast:
        self._broadcast_counter += 1
        number = self._broadcast_counter
        stream_id = make_id(f"stream-{streamer.account_id}-{number}")
        digest = hashlib.sha1(stream_id.encode()).hexdigest()
        variants = {name: hashlib.sha1(f"{stream_id}/{name}".encode()).hexdigest()[:24] for name, *_ in VARIANTS}
        broadcast = Broadcast(stream_id, streamer.account_id, self.clock(), number, 1000 + 100 * number, digest[:24], digest[24:36] + "ab", variants)
        streamer.broadcast = broadcast
        streamer.status = "LIVING"
        self._broadcasts[stream_id] = broadcast
        self._by_master[broadcast.master_hash] = broadcast
        for variant in VARIANTS:
            self._by_variant[variants[variant[0]]] = (broadcast, variant)
        return broadcast

    def set_live(self, account_id: str, live: bool) -> None:
        with self._lock:
            streamer = self._need(account_id)
            if live and not streamer.live:
                self._start_broadcast(streamer)
            elif not live and streamer.live:
                self.end_stream(account_id)

    def end_stream(self, account_id: str, mode: str = "endlist", stale_id: bool = False) -> None:
        if mode not in ("endlist", "404"):
            raise ValueError("mode is 'endlist' or '404'")
        with self._lock:
            broadcast = self._need(account_id).broadcast
            if broadcast is None or broadcast.ended is not None:
                return
            broadcast.final_head = self._head(broadcast)
            broadcast.ended = mode
            broadcast.stale_id = stale_id

    def set_premium(self, account_id: str, hot: bool = False) -> None:
        with self._lock:
            broadcast = self._need(account_id).broadcast
            if broadcast is None or broadcast.ended is not None:
                raise ValueError(f"streamer {account_id} is not live")
            broadcast.premium = "Premium Hot" if hot else "Premium"

    def clear_premium(self, account_id: str) -> None:
        with self._lock:
            broadcast = self._need(account_id).broadcast
            if broadcast is not None:
                broadcast.premium = ""

    def set_kind(self, account_id: str, kind: str) -> None:
        self.update_streamer(account_id, kind=kind)

    def set_status(self, account_id: str, status: str) -> None:
        self.update_streamer(account_id, status=status)

    def update_streamer(self, account_id: str, **fields) -> None:
        with self._lock:
            streamer = self._need(account_id)
            for key, value in fields.items():
                if key not in ("name", "aliases", "kind", "landscape", "status", "thumbnail"):
                    raise TypeError(f"unknown streamer field {key}")
                setattr(streamer, key, [value] if key == "aliases" and isinstance(value, str) else value)

    def fail(self, endpoint, seconds: float | None = None, status: int = 503, count: int | None = None, drop: bool = False) -> None:
        names = ENDPOINTS if endpoint == "*" else (endpoint,) if isinstance(endpoint, str) else tuple(endpoint)
        with self._lock:
            until = None if seconds is None else self.clock() + seconds
            for name in names:
                if name not in ENDPOINTS:
                    raise ValueError(f"unknown endpoint {name}")
                self._failures[name] = _Failure(status, drop, until, count)

    def clear_failures(self, endpoint=None) -> None:
        with self._lock:
            if endpoint is None:
                self._failures.clear()
            else:
                for name in ((endpoint,) if isinstance(endpoint, str) else endpoint):
                    self._failures.pop(name, None)

    def invalidate_visitors(self) -> None:
        with self._lock:
            self._visitors.clear()

    def block_visitor(self, endpoint=TOKEN, status: int = 403) -> int:
        """Refuse the visitors that exist NOW on `endpoint` (see the module docstring); returns how many visitors are blocked."""
        gateway = (ALIAS, STREAM_ID, WATCH, PROFILE, TOKEN)
        names = gateway if endpoint == "*" else (endpoint,) if isinstance(endpoint, str) else tuple(endpoint)
        for name in names:
            if name not in gateway:
                raise ValueError(f"{name} is not a gateway endpoint that needs a visitor")
        with self._lock:
            for value in self._visitors:
                known = self._blocked.get(value, (frozenset(), status))[0]
                self._blocked[value] = (known | frozenset(names), status)
            return len(self._visitors)

    def unblock_visitors(self) -> None:
        with self._lock:
            self._blocked.clear()

    # ---- inspection ------------------------------------------------------------------------------------------------------
    def hits(self, endpoint: str | None = None) -> int:
        with self._lock:
            return sum(self._hits.values()) if endpoint is None else self._hits[endpoint]

    def statuses(self, endpoint: str) -> dict:
        with self._lock:
            return dict(self._statuses[endpoint])

    def requests(self, endpoint: str | None = None) -> list[RequestRecord]:
        with self._lock:
            return [item for item in self._log if endpoint is None or item.endpoint == endpoint]

    def cdn_requests(self) -> list[RequestRecord]:
        with self._lock:
            return [item for item in self._log if item.endpoint in CDN_ENDPOINTS]

    def reset_stats(self) -> None:
        with self._lock:
            self._hits.clear()
            self._statuses.clear()
            self._log.clear()

    def streamer(self, account_id: str) -> Streamer:
        with self._lock:
            return self._need(account_id)

    def stream_id(self, account_id: str) -> str | None:
        with self._lock:
            streamer = self._need(account_id)
            return streamer.broadcast.stream_id if streamer.live else None

    def watches(self, account_id: str) -> int:
        with self._lock:
            broadcast = self._need(account_id).broadcast
            return broadcast.watches if broadcast else 0

    def page_url(self, account_id: str) -> str:
        return f"{self.base_url}/stream/{self.stream_id(account_id) or self._need(account_id).broadcast.stream_id}"

    def profile_url(self, alias: str) -> str:
        return f"{self.base_url}/{alias}"

    def master_url(self, account_id: str) -> str:
        with self._lock:
            broadcast = self._need(account_id).broadcast
            return self._master_url(broadcast)

    def account_for_alias(self, alias: str) -> str | None:
        with self._lock:
            return self._convert(alias)

    def _need(self, account_id: str) -> Streamer:
        try:
            return self._streamers[account_id]
        except KeyError:
            raise KeyError(f"no streamer {account_id}") from None

    def _convert(self, alias: str) -> str | None:
        wanted = alias if self.alias_case_sensitive else alias.lower()
        for streamer in self._streamers.values():
            for known in streamer.aliases:
                if (known if self.alias_case_sensitive else known.lower()) == wanted:
                    return streamer.account_id
        return None

    # ---- serving ---------------------------------------------------------------------------------------------------------
    def _route(self, path: str):
        for endpoint, pattern in _ROUTES:
            match = pattern.match(path)
            if match:
                return endpoint, match
        return OTHER, None

    def _serve(self, request: Request) -> Reply | None:
        """One request in, one reply out (None = drop the connection)."""
        endpoint, match = self._route(request.path)
        record = RequestRecord(endpoint, request.method, request.path, dict(request.query), dict(request.headers), dict(request.cookies), self.clock())
        with self._lock:
            self._hits[endpoint] += 1
            self._log.append(record)
            failure = self._active_failure(endpoint)
        if failure is not None:
            record.note = "injected failure"
            record.status = -1 if failure.drop else failure.status
            self._count(endpoint, record.status)
            return None if failure.drop else _text(f"injected failure {failure.status}", failure.status)
        if request.method == "POST" and not request.has_length:
            reply = _text("Length Required", 411)
        else:
            try:
                reply = getattr(self, f"_ep_{endpoint}")(request, match, record)
            except Exception as error:  # a bug in the fake must be loud for the test, not a hang
                reply = _text(f"fake error: {error!r}", 500)
        record.status = reply.status
        self._count(endpoint, reply.status)
        return reply

    def _count(self, endpoint: str, status: int) -> None:
        with self._lock:
            self._statuses[endpoint][status] += 1

    def _active_failure(self, endpoint: str) -> _Failure | None:
        failure = self._failures.get(endpoint)
        if failure is None:
            return None
        if failure.until is not None and self.clock() >= failure.until:
            del self._failures[endpoint]
            return None
        if failure.count is not None:
            if failure.count <= 0:
                del self._failures[endpoint]
                return None
            failure.count -= 1
        return failure

    # -- visitors --
    def _visitor(self, request: Request, record: RequestRecord) -> tuple[str | None, Reply | None]:
        value = request.cookies.get("Tango-VT")
        if not value:
            record.note = "visitor cookie missing"
            return None, _text("Jwt is missing", 401)
        with self._lock:
            key = self._visitors.get(value)
            blocked = self._blocked.get(value)
        if key is None:
            record.note = "visitor cookie invalid"
            return None, _text("Jwt is invalid", 401)
        if blocked is not None and record.endpoint in blocked[0]:
            record.note = "visitor blocked"
            return None, _text("Forbidden", blocked[1])
        return key, None

    def _ep_check_in(self, request: Request, match, record: RequestRecord) -> Reply:
        if request.method != "POST":
            return _text("Method Not Allowed", 405)
        with self._lock:
            self.visitors_issued += 1
            number = self.visitors_issued
            key = secrets.token_hex(16)
            vt = ".".join(base64.urlsafe_b64encode(part).decode().rstrip("=") for part in (b'{"alg":"HS256"}', json.dumps({"vid": number, "ak": key}).encode(), secrets.token_bytes(24)))
            self._visitors[vt] = key
        valid_until = int(self.clock()) + 90 * 86400
        sd = base64.urlsafe_b64encode(json.dumps({"sessionTokenValidUntilSec": valid_until}).encode()).decode().rstrip("=")
        reply = _json({"analyticsKey": key, "countryCode": self.country})
        reply.headers += [
            ("Set-Cookie", f"Tango-VT={vt}; Path=/; Max-Age=7776000; HttpOnly"),
            ("Set-Cookie", f"Tango-SD={sd}; Path=/; Max-Age=7776000"),
            ("Set-Cookie", f"Tango-DeviceId={secrets.token_hex(16)}; Path=/; Max-Age=31536000"),
        ]
        return reply

    def _ep_alias(self, request: Request, match, record: RequestRecord) -> Reply:
        _, denied = self._visitor(request, record)
        if denied:
            return denied
        if request.method != "GET":
            return _text("Method Not Allowed", 405)
        with self._lock:
            return _text(self._convert(request.query.get("alias", "")) or "")

    def _ep_stream_id(self, request: Request, match, record: RequestRecord) -> Reply:
        _, denied = self._visitor(request, record)
        if denied:
            return denied
        if request.method != "GET":
            return _text("Method Not Allowed", 405)
        account = request.query.get("broadcasterId")
        if not account:
            return _text("broadcasterId is required", 400)
        with self._lock:
            streamer = self._streamers.get(account)
            broadcast = streamer.broadcast if streamer else None
            if broadcast is not None and (broadcast.ended is None or broadcast.stale_id):
                return _text(broadcast.stream_id)
        return Reply(404, b"", "text/plain; charset=utf-8")

    def _ep_watch(self, request: Request, match, record: RequestRecord) -> Reply:
        _, denied = self._visitor(request, record)
        if denied:
            return denied
        if request.method != "POST":
            return _text("Request method 'GET' not supported" if request.method == "GET" else "method not supported", 400)
        with self._lock:
            broadcast = self._broadcasts.get(match.group(1))
            if broadcast is None:
                return _json({"code": "FAILED_EXPIRED", "message": "stream expired"})
            if broadcast.ended is not None:
                return _json({"code": "FAILED_TERMINATED", "message": "stream terminated"})
            if broadcast.premium:
                return _json({"code": "FAILED_UNAUTHORIZED"})
            broadcast.watches += 1
            streamer = self._streamers[broadcast.account_id]
            public = streamer.kind == "PUBLIC"
            master = self._master_url(broadcast) if public else ""
            stream = {
                "streamId": broadcast.stream_id,
                "status": streamer.status,
                "streamKind": streamer.kind,
                "encryptedAccountId": streamer.account_id,
                "thumbnail": streamer.thumbnail or self._thumbnail_url(broadcast),
                "landscape": streamer.landscape,
            }
            details = {"stream": stream, "viewerCount": 3 + broadcast.watches, "tags": [], "nsfw": False}
            if public:
                stream.update(masterListUrl=master, ldUrl=master, sdUrl=master, hdUrl=master, previewUrl=self._thumbnail_url(broadcast))
                details["viewInfo"] = {"hlsStreamInfo": {"masterUrl": master}}
            else:
                details["viewInfo"] = {}
        return _json({"code": "OK", "details": details})

    def _ep_profile(self, request: Request, match, record: RequestRecord) -> Reply:
        _, denied = self._visitor(request, record)
        if denied:
            return denied
        if request.method != "GET":
            return _text("Method Not Allowed", 405)
        with self._lock:
            streamer = self._streamers.get(request.query.get("id", ""))
            if streamer is None:
                return _json({"error": "profile not found"}, 404)
            picture = f"{self.base_url}/img/profile/{streamer.account_id}.png"
            return _json({
                "basicProfile": {
                    "accountId": streamer.account_id,
                    "firstName": streamer.name,
                    "lastName": "",
                    "aliases": [{"alias": alias, "aliasType": "SYSTEM" if number == 0 else "USER"} for number, alias in enumerate(streamer.aliases)],
                    "profilePictureUrl": picture,
                    "profileThumbnailUrl": picture,
                },
                "liveStats": {"live": streamer.live},
                "followStats": {"followers": 123, "following": 4},
            })

    def _ep_token(self, request: Request, match, record: RequestRecord) -> Reply:
        key, denied = self._visitor(request, record)
        if denied:
            return denied
        if request.method != "GET":
            return _text("Method Not Allowed", 405)
        issued = self.clock()
        stamp = f"{int(issued * 1000)}:{key}"
        signature = hmac.new(self._secret, stamp.encode(), hashlib.sha256).hexdigest()[:24]
        token = base64.b64encode(f"{stamp}:{signature}".encode()).decode()
        with self._lock:
            self.tokens_issued += 1
        return _json({"token": token, "expireAt": int(issued) + self.token_ttl, "ttlSeconds": self.token_ttl, "username": key})

    # -- www pages --
    def _ep_page(self, request: Request, match, record: RequestRecord) -> Reply:
        if request.method not in ("GET", "HEAD"):
            return _text("Method Not Allowed", 405)
        target = match.group(1) if match.re.pattern.startswith("^/stream/") else None
        with self._lock:
            if target is None:  # "/" or "/<alias>"
                account = self._convert(match.group(1)) if match.group(1) else None
                streamer = self._streamers.get(account) if account else None
                if streamer is not None and streamer.live:
                    return Reply(302, b"", "text/plain; charset=utf-8", [("Location", f"/stream/{streamer.broadcast.stream_id}")])
                return self._page(None, None)
            broadcast = self._broadcasts.get(target)
            if broadcast is not None and broadcast.ended is None:
                return self._page(self._streamers[broadcast.account_id], broadcast)
            return self._page(None, None)

    def _page(self, streamer: Streamer | None, broadcast: Broadcast | None) -> Reply:
        if streamer is None:
            title = "Tango - Live Video Chat"
            head = f'<title>{title}</title><meta property="og:title" content="{title}">'
        else:
            handle = streamer.aliases[0] if streamer.aliases else streamer.account_id
            title = f"{streamer.name} (@{handle}) is Live on Tango"
            if broadcast.premium:  # a paid show: another title, and no VideoObject
                title = f"{streamer.name} (@{handle}) - {broadcast.premium} Live on Tango"
            image = streamer.thumbnail or self._thumbnail_url(broadcast)
            started = datetime.fromtimestamp(broadcast.started_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            video = {"@context": "https://schema.org", "@type": "VideoObject", "name": title, "thumbnailUrl": image,
                     "publication": {"@type": "BroadcastEvent", "isLiveBroadcast": True, "startDate": started}}
            head = (f'<title>{html.escape(title)}</title><meta property="og:title" content="{html.escape(title, quote=True)}">'
                    f'<meta property="og:image" content="{html.escape(image, quote=True)}">')
            if not broadcast.premium:
                head += f'<script type="application/ld+json">{json.dumps(video)}</script>'
        page = f'<!doctype html><html lang="en"><head><meta charset="utf-8">{head}</head><body><div id="root"></div></body></html>'
        return Reply(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def _ep_image(self, request: Request, match, record: RequestRecord) -> Reply:
        return Reply(200, self.png, "image/png")

    def _ep_other(self, request: Request, match, record: RequestRecord) -> Reply:
        return _text("Not Found", 404)

    # -- the CDN --
    def _master_url(self, broadcast: Broadcast) -> str:
        return f"{self.base_url}/v2/{broadcast.master_hash}/master.m3u8"

    def _thumbnail_url(self, broadcast: Broadcast) -> str:
        return f"{self.base_url}/img/thumb/{broadcast.stream_id}.png"

    def _head(self, broadcast: Broadcast) -> int:
        if broadcast.ended is not None:
            return broadcast.final_head
        return int(max(0.0, self.clock() - broadcast.started_at)) + self.window

    def _token_age(self, request: Request, record: RequestRecord) -> tuple[float | None, str]:
        """(age of the tt token in seconds, "") or (None, why not)."""
        for name in ("ttu", "tt", "tte"):
            if not request.cookies.get(name):
                return None, f"missing cookie {name}"
        try:
            raw = base64.b64decode(request.cookies["tt"], validate=True).decode()
            stamp, _, signature = raw.rpartition(":")
            issued, _, user = stamp.partition(":")
            good = hmac.new(self._secret, stamp.encode(), hashlib.sha256).hexdigest()[:24]
            if not hmac.compare_digest(signature, good):
                return None, "forged token"
            if request.cookies["ttu"] != user:
                return None, "ttu does not match the token"
            int(request.cookies["tte"])
            age = self.clock() - int(issued) / 1000
        except (ValueError, UnicodeDecodeError):
            return None, "unreadable token"
        record.token_age = age
        return age, ""

    def _cdn_gate(self, request: Request, record: RequestRecord, limit: float) -> Reply | None:
        age, why = self._token_age(request, record)
        if age is None:
            record.note = why
            return Reply(401, BAD_TOKEN_BODY.encode(), "text/html; charset=utf-8")
        if age > limit:
            record.note = "stale token"
            return Reply(401, BAD_TOKEN_BODY.encode(), "text/html; charset=utf-8")
        return None

    def _cdn_stream(self, broadcast: Broadcast | None, record: RequestRecord) -> Reply | None:
        if broadcast is None:
            record.note = "unknown hash"
            return _text("Not Found", 404)
        if broadcast.ended == "404":
            record.note = "ended (404)"
            return _text("Not Found", 404)
        if self._streamers[broadcast.account_id].kind != "PUBLIC" or broadcast.premium:
            record.note = "not public"
            return _text("Forbidden", 403)
        return None

    def _ep_master(self, request: Request, match, record: RequestRecord) -> Reply:
        denied = self._cdn_gate(request, record, self.playlist_max_age)
        if denied:
            return denied
        with self._lock:
            broadcast = self._by_master.get(match.group(1))
            problem = self._cdn_stream(broadcast, record)
            if problem:
                return problem
            streamer = self._streamers[broadcast.account_id]
            lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
            for name, width, height, bandwidth in VARIANTS:
                size = f"{width}x{height}" if streamer.landscape else f"{height}x{width}"
                lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},AVERAGE-BANDWIDTH={bandwidth * 9 // 10},RESOLUTION={size},FRAME-RATE=25.000,CODECS="avc1.64001f,mp4a.40.2"')
                lines.append(f"/v2/{broadcast.variant_hashes[name]}/live.m3u8?m={broadcast.master_hash}&tech=lhls")
        return Reply(200, ("\n".join(lines) + "\n").encode(), "application/vnd.apple.mpegurl")

    def _ep_playlist(self, request: Request, match, record: RequestRecord) -> Reply:
        denied = self._cdn_gate(request, record, self.playlist_max_age)
        if denied:
            return denied
        with self._lock:
            found = self._by_variant.get(match.group(1))
            problem = self._cdn_stream(found[0] if found else None, record)
            if problem:
                return problem
            broadcast, variant = found
            head = self._head(broadcast)
            first = max(0, head - self.window + 1)
            lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{broadcast.seq0 + first}"]
            for index in range(first, head + 1):
                moment = datetime.fromtimestamp(broadcast.started_at + index - self.window, timezone.utc)
                lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{moment.strftime('%Y-%m-%dT%H:%M:%S')}.{moment.microsecond // 1000:03d}Z")
                lines.append("#EXTINF:1.000,")
                lines.append(f"/v2/sh/{broadcast.stream_hash}/{broadcast.variant_hashes[variant[0]]}/{broadcast.seq0 + index}.ts?tech=lhls")
            if broadcast.ended is not None:
                lines.append("#EXT-X-ENDLIST")
        return Reply(200, ("\n".join(lines) + "\n").encode(), "application/vnd.apple.mpegurl")

    def _ep_segment(self, request: Request, match, record: RequestRecord) -> Reply:
        denied = self._cdn_gate(request, record, self.segment_max_age)
        if denied:
            return denied
        with self._lock:
            found = self._by_variant.get(match.group(2))
            broadcast = found[0] if found and found[0].stream_hash == match.group(1) else None
            problem = self._cdn_stream(broadcast, record)
            if problem:
                return problem
            index = int(match.group(3)) - broadcast.seq0
            head = self._head(broadcast)
            if index < 0 or index > head or index < head - self.window - KEEP_BEHIND:
                record.note = "segment out of range"
                return _text("Not Found", 404)
        return Reply(200, self.payload.segment(index), "video/MP2T")


# ----------------------------------------------------------------------------------------------------------------------------
# HTTP plumbing
# ----------------------------------------------------------------------------------------------------------------------------
class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    fake: TangoFake

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._connections: set = set()
        self._connections_lock = threading.Lock()

    def track(self, connection) -> None:
        with self._connections_lock:
            self._connections.add(connection)

    def untrack(self, connection) -> None:
        with self._connections_lock:
            self._connections.discard(connection)

    def close_connections(self) -> None:
        with self._connections_lock:
            connections, self._connections = list(self._connections), set()
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle_error(self, request, client_address) -> None:  # a client that went away is not news
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TangoFake/1"
    timeout = 60

    def log_message(self, *args) -> None:
        pass

    def setup(self) -> None:
        super().setup()
        self.server.track(self.connection)

    def finish(self) -> None:
        try:
            super().finish()
        finally:
            self.server.untrack(self.connection)

    def _drain_body(self) -> tuple[bytes, bool]:
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        length = self.headers.get("Content-Length")
        if "chunked" in encoding:
            body = b""
            while True:
                size = int(self.rfile.readline().strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    return body, True
                body += self.rfile.read(size)
                self.rfile.readline()
        if length is not None and length.strip().isdigit():
            return self.rfile.read(int(length)), True
        return b"", False

    def _handle(self) -> None:
        try:
            body, has_length = self._drain_body()
            parts = urlsplit(self.path)
            cookies: dict[str, str] = {}
            for line in self.headers.get_all("Cookie") or []:
                for piece in line.split(";"):
                    name, sep, value = piece.strip().partition("=")
                    if sep:
                        cookies[name] = value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else value
            headers = {key.lower(): value for key, value in self.headers.items()}
            request = Request(self.command, parts.path, dict(parse_qsl(parts.query, keep_blank_values=True)), headers, cookies, has_length, body)
            reply = self.server.fake._serve(request)
            if reply is None:
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
            for key, value in reply.headers:
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(reply.body)
        except (ConnectionError, TimeoutError, OSError):
            self.close_connection = True

    do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = _handle
