"""Asking Tango whether a streamer is on air: the `RoomProbe` of Tango rooms (SiteProbe in streaming/probe.py hands them over).

One poll is one cheap request (is the streamer live? -> the id of the broadcast, or 404). Only when there is a broadcast the probe
joins it as a viewer (`watch`), ONCE per broadcast: the verdict (kind, status, master playlist) is kept per streamer and shared by the
probe and the streams it hands out, so a room that is held back (paused, low disk) or a non-public broadcast is not re-joined at every
poll. The profile (name, picture) is kept for `TangoTiming.profile_ttl`; it only serves the dashboard (cover, nick), so its failure
never fails a poll. Nothing here runs under the monitor's lock; the locks below are never held across a network call except the
per-streamer one, which only keeps two threads (the monitor and a live view) from joining the same broadcast twice.

What a poll answers:
  not live                                        -> ProbeResult(False), the profile picture as the cover
  live, PUBLIC + LIVING + master playlist         -> ProbeResult(True, TangoStream, cover, nick)
  live, any other kind / status                   -> ProbeResult(True, None, topic=the reason): "closed broadcast (PRIVATE)"
  live, `watch` refused with FAILED_UNAUTHORIZED  -> ProbeResult(True, None, topic="PRIVATE", private=True) when the page of the
                                                     broadcast is titled "... - Premium Live on Tango" (a paid show), else the
                                                     generic reason "broadcast only for signed-in Tango users (cannot be recorded anonymously)"
  live, `watch` says the broadcast has ended      -> ProbeResult(False) (FAILED_TERMINATED, asked again at every poll) / (True, None,
                                                     reason) (other codes: kept, looked at again after `blocked_recheck`)
  live, `watch` refused by HTTP (4xx, 5xx)        -> ProbeResult(True, None, reason) + a warning; the next poll asks again
  no network / a timeout / the id request failed  -> TangoError is raised ("error: ..." and the monitor's backoff)

`on_handle(room key, handle)`: a room imported from a folder has no handle (its link is just tango.me); when the profile that is fetched
anyway names the streamer, the callback is told - only for a room whose handle is empty, never for one that has a name."""
from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from typing import Callable

import streamlink

from ...core.logging_setup import LOG
from ...i18n import localize, tr
from ...i18n.reasons import reason_of
from ...rooms import Room
from ...sites import clean_display_name
from ..probe import ProbeResult
from .api import TangoApi, TangoError, TangoProfile
from .resolve import page_is_premium
from .stream import STATUS_UNAUTHORIZED, StreamTiming, TangoStream, Verdict, WatchEntry
from .tokens import CdnTokenService

NICK_LIMIT = 80  # as Bigo's nick on the dashboard (the 30-character cap is for the folder name)
WATCH_FAILED_CODES_OFFLINE = frozenset({"FAILED_TERMINATED"})  # `watch` says the broadcast is over: the streamer is not live


@dataclass(frozen=True)
class TangoProbeTiming:
    """The probe keeps this as `timing` and reads it when it needs it."""

    blocked_recheck: float = 60.0  # a broadcast that cannot be recorded (private, not LIVING yet) is looked at again this often


class TangoProbe:
    def __init__(
        self,
        api: TangoApi,
        tokens: CdnTokenService,
        timing: TangoProbeTiming | None = None,
        stream_timing: StreamTiming | None = None,
        *,
        https_only_covers: bool = True,
        session_factory: Callable[[], streamlink.Streamlink] = streamlink.Streamlink,
        on_handle: Callable[[str, str], None] | None = None,
    ) -> None:
        self.api = api
        self.tokens = tokens
        self.timing = timing if timing is not None else TangoProbeTiming()
        self.stream_timing = stream_timing if stream_timing is not None else StreamTiming()
        self.https_only_covers = https_only_covers  # the covers go to the dashboard over https only (a test on a local http server turns it off)
        self.session_factory = session_factory
        self.on_handle = on_handle  # (room key, handle): told the name of a streamer whose room has none yet (see _offer_handle)
        self._reported: set[tuple[str, str]] = set()  # (room key, handle) pairs on_handle has been told already
        self._lock = threading.Lock()  # guards the three dicts below (never held across a network call)
        self._profiles: dict[str, tuple[float, TangoProfile | None]] = {}  # account id -> (when asked, the profile; None = no such account)
        self._entries: dict[str, WatchEntry] = {}  # account id -> the verdict of the current (or last) broadcast
        self._account_locks: dict[str, threading.Lock] = {}
        self._noted: dict[str, tuple[str, str]] = {}  # account id -> (stream id, text) of the last problem that was written to the log

    # ---- the poll --------------------------------------------------------------------------------------------------------
    def probe(self, room: Room) -> ProbeResult:
        account = room.remote_id
        stream_id = self.api.live_stream_id(account)  # TangoError: the monitor shows it and backs off
        if stream_id is None:
            profile = self._profile(account)
            self._offer_handle(room, profile)
            return ProbeResult(False, None, cover=self._cover(profile, None))
        profile = self._profile(account)
        self._offer_handle(room, profile)
        nick = self._nick(profile)
        try:
            entry = self._entry(account, stream_id)
        except TangoError as exc:
            if exc.status is None:
                raise  # no network or a timeout: an error, with the backoff
            self._note(room, account, stream_id, f"Tango denied access to the broadcast (HTTP {exc.status})", warn=True)
            return ProbeResult(True, None, cover=self._cover(profile, None), topic=tr("Tango refused (HTTP {status})", status=exc.status), nick=nick)
        verdict = entry.verdict
        if verdict.status in WATCH_FAILED_CODES_OFFLINE:
            return ProbeResult(False, None, cover=self._cover(profile, None))
        cover = self._cover(profile, verdict)
        problem = verdict.problem
        if problem:
            self._note(room, account, stream_id, problem, warn=False)
            return ProbeResult(True, None, cover=cover, topic=problem, nick=nick, private=verdict.private is True)
        LOG.info("Tango: the broadcast is on, the stream is available: %s", room.folder_name)
        stream = TangoStream(self.api, self.tokens, entry, room.folder_name, self.stream_timing, self.session_factory)
        return ProbeResult(True, stream, cover=cover, nick=nick)

    # ---- the verdict of a broadcast ---------------------------------------------------------------------------------------
    def _account_lock(self, account: str) -> threading.Lock:
        with self._lock:
            return self._account_locks.setdefault(account, threading.Lock())

    def _entry(self, account: str, stream_id: str) -> WatchEntry:
        """The verdict entry of this broadcast: the stored one, or the result of ONE `watch` (under the streamer's lock, so that the
        monitor and a live view that probe at the same moment do not both join)."""
        with self._account_lock(account):
            with self._lock:
                entry = self._entries.get(account)
            now = self.api.clock()
            if entry is not None and entry.verdict.stream_id == stream_id:
                verdict = entry.verdict
                if not verdict.problem or now - verdict.watched_at < self.timing.blocked_recheck:
                    return entry
            result = self.api.watch(stream_id)  # TangoError: the caller decides
            now = self.api.clock()
            if result.ok:
                verdict = Verdict.of(result, stream_id, now)
            else:
                # A refusal (FAILED_UNAUTHORIZED, FAILED_EXPIRED...) is kept like any other verdict that cannot be recorded, so it is
                # looked at again after `blocked_recheck`, not at every poll. FAILED_TERMINATED means the streamer is not live: nothing
                # is kept (the id lingers for a while and the next poll asks again).
                verdict = Verdict(stream_id, "", "", result.code, "", "", now)
                if result.code in WATCH_FAILED_CODES_OFFLINE:
                    return WatchEntry(verdict)
                if result.code == STATUS_UNAUTHORIZED:
                    verdict = replace(verdict, private=self._is_premium(stream_id, entry))
            if entry is not None and entry.verdict.stream_id == stream_id:
                entry.update(verdict)
                return entry
            entry = WatchEntry(verdict)
            with self._lock:
                self._entries[account] = entry
            return entry

    def _is_premium(self, stream_id: str, entry: WatchEntry | None) -> bool | None:
        """Is the broadcast a paid (Premium) show? `watch` answers FAILED_UNAUTHORIZED for it exactly as for any broadcast an anonymous
        visitor may not watch; only the web page of the broadcast tells them apart. The page is read once per broadcast: a verdict
        of the same broadcast that already knows the answer keeps it (a show does not turn paid or free half way). When the page
        cannot be read (a failure, no such page) the answer is None, the generic reason is shown and the next refresh tries
        again. Never an error of the poll. Called under the streamer's lock, like `watch`."""
        if entry is not None and entry.verdict.stream_id == stream_id and entry.verdict.status == STATUS_UNAUTHORIZED:
            if entry.verdict.private is not None:
                return entry.verdict.private
        try:
            page = self.api.stream_page(stream_id, timeout=self.api.timing.resolve_timeout)
        except Exception as exc:
            LOG.debug("Tango: the page of the broadcast %s was not fetched: %s", stream_id, localize(reason_of(exc), "en"))
            return None
        return None if page is None else page_is_premium(page)

    def _note(self, room: Room, account: str, stream_id: str, text: str, *, warn: bool) -> None:
        """Write a problem to the log once per broadcast (a poll every 30 s must not repeat it)."""
        with self._lock:
            if self._noted.get(account) == (stream_id, text):
                return
            self._noted[account] = (stream_id, text)
        (LOG.warning if warn else LOG.info)("Tango: %s: %s", room.folder_name, localize(text, "en"))

    # ---- the profile ------------------------------------------------------------------------------------------------------
    def _profile(self, account: str) -> TangoProfile | None:
        """Name and pictures of the streamer, cached for `profile_ttl`. A failed request is not an error of the poll."""
        now = self.api.clock()
        with self._lock:
            cached = self._profiles.get(account)
        if cached is not None and now - cached[0] < self.api.timing.profile_ttl:
            return cached[1]
        try:
            profile = self.api.profile(account, timeout=self.api.timing.resolve_timeout)
        except TangoError as exc:
            LOG.debug("Tango: the profile %s was not fetched: %s", account, localize(reason_of(exc), "en"))
            return cached[1] if cached is not None else None
        with self._lock:
            self._profiles[account] = (now, profile)
        return profile

    def _offer_handle(self, room: Room, profile: TangoProfile | None) -> None:
        """A room imported from a folder has no handle (its link is just tango.me): when the profile that was fetched anyway names the
        streamer, tell `on_handle(room.key, handle)` - once per pair, so a poll with the room as it was before is quiet. Only for a
        room whose own handle is EMPTY: a streamer can have several names that change places, so a stored one is never replaced. A
        failing callback is a log line, never an error of the poll. No lock is held here."""
        if self.on_handle is None or profile is None or room.handle or not profile.handle:
            return
        pair = (room.key, profile.handle)
        with self._lock:
            if pair in self._reported:
                return
        try:
            self.on_handle(room.key, profile.handle)
        except Exception as exc:
            LOG.warning("Tango: the name %s was not saved for %s: %s", profile.handle, room.folder_name, localize(reason_of(exc), "en"))
            return
        with self._lock:
            self._reported.add(pair)

    def _nick(self, profile: TangoProfile | None) -> str:
        if profile is None:
            return ""
        return clean_display_name(profile.first_name, NICK_LIMIT) or profile.handle

    def _cover(self, profile: TangoProfile | None, verdict: Verdict | None) -> str:
        """The picture of the room: the thumbnail of the broadcast, else the profile's picture; https only (see __init__)."""
        candidates = [verdict.thumbnail] if verdict is not None else []
        if profile is not None:
            candidates += [profile.picture_url, profile.thumbnail_url]
        for url in candidates:
            if url.startswith("https://") or (not self.https_only_covers and url.startswith("http://")):
                return url
        return ""
