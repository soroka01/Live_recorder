"""The read side of the backend: what the program looks like right now, as the site, the bot and the console show it.

`StateProjection` only reads (the store, the monitor, the uploader, the activity record, the registry of the running
sessions, the pictures); every change of the room list is a command of the Backend. `classify` turns a room's status
into its kind (core/vocabulary.py has the words) by the status's template, so a room has the same kind in every language;
the texts of the state (the statuses, the events, the reasons of a hold) are written in the language of the request."""
from __future__ import annotations

import contextlib
import dataclasses
import shutil
import time
from pathlib import Path
from typing import Any

from .activity import Activity, display_key
from .core.paths import AppPaths
from .core.registry import RecordingRegistry
from .core.settings import DiskSettings
from .core.vocabulary import (
    KIND_CHECKING,
    KIND_CLOSING,
    KIND_ERROR,
    KIND_FINISHED,
    KIND_HELD,
    KIND_NO_STREAM,
    KIND_OFF,
    KIND_OFFLINE,
    KIND_RECORDING,
    KIND_STOPPED,
    KINDS_ONLINE,
    KINDS_RECORDED,
    EVENT_ERROR,
    EVENT_INFO,
    EVENT_RECORDING,
    EVENT_SENT,
)
from .delivery.uploads import UploadService
from .i18n import localize, status_key
from .live_view import LiveViewManager
from .rooms import Room, RoomStore
from .snapshots import SnapshotService
from .streaming.auth import ChromeCookies
from .streaming.disk_guard import DiskGuard, drive_to_measure
from .streaming.monitor import (
    STATUS_CHECKING,
    STATUS_CLOSING,
    STATUS_ERROR,
    STATUS_FINISHED,
    STATUS_HELD,
    STATUS_NO_STREAM,
    STATUS_OFFLINE,
    STATUS_PRIVATE,
    STATUS_RECORDING,
    STATUS_STARTING,
    STATUS_STOPPED,
    Monitor,
)
from .streaming.pause import PauseMode
from .streaming.probe import TANGO_DISABLED_TEXT
from .streaming.recorder import session_start
from .usage import ResourceMeter

PROCESS_STARTED = time.time()
_SINCE_KINDS = (*KINDS_ONLINE, KIND_FINISHED, KIND_CHECKING)  # the last two: a dropped stream is picked up again
LOW_DISK_BYTES = DiskSettings().reserve_bytes  # where the guard is off the page still warns below the guard's default reserve


# --- status classification -----------------------------------------------------------------------------


def classify(room: Room, status: object) -> str:
    """recording | closing | nostream | checking | offline | finished | error | stopped | off | held

    `status` is the status of the room as the monitor keeps it (a Msg); it is judged by its template (`status_key`), never by
    the words it is shown in, so the answer is the same in English and in Russian."""
    key = status_key(status)
    if not room.enabled and key not in (STATUS_RECORDING, STATUS_CLOSING):
        return KIND_OFF
    if key == TANGO_DISABLED_TEXT:
        return KIND_OFF  # a Tango room while tango.enabled is false: not looked at, shown as switched off
    if key == STATUS_RECORDING:
        return KIND_RECORDING
    if key == STATUS_CLOSING:
        return KIND_CLOSING
    if key in (STATUS_NO_STREAM, STATUS_PRIVATE):  # (a paid show is shown by `private` in the row, the kind is the same)
        return KIND_NO_STREAM
    if key in (STATUS_CHECKING, STATUS_STARTING):
        return KIND_CHECKING
    if key == STATUS_OFFLINE:
        return KIND_OFFLINE
    if key == STATUS_FINISHED:
        return KIND_FINISHED
    if key == STATUS_ERROR:
        return KIND_ERROR
    if key == STATUS_HELD:  # (after the check of `enabled`: a room switched off stays "off")
        return KIND_HELD
    if key == STATUS_STOPPED:
        return KIND_STOPPED
    return KIND_CHECKING


# The kind of an event of the feed, which the page colours by. It is judged by the same words the page always judged by, in
# the Russian text of the event (the catalog is the one place that has them): the colour of an event is then the same in
# either language, and an event that is still a plain Russian text is judged as it always was. Order matters.
def event_kind(text: object) -> str:
    """error | recording | sent | info"""
    lower = localize(text, "ru").lower()
    if "ошибк" in lower:  # i18n: keep (the words an event is judged by, not a text)
        return EVENT_ERROR
    if "запись" in lower and "остановлен" not in lower:  # i18n: keep
        return EVENT_RECORDING
    if "отправлено" in lower:  # i18n: keep
        return EVENT_SENT
    return EVENT_INFO


class StateProjection:
    def __init__(
        self,
        store: RoomStore,
        monitor: Monitor,
        uploads: UploadService,
        paths: AppPaths,
        registry: RecordingRegistry,
        cookies: ChromeCookies,
        activity: Activity,
        snapshots: SnapshotService | None,
        meter: ResourceMeter | None,
        live_views: LiveViewManager,
        pause: PauseMode | None = None,
        disk_guard: DiskGuard | None = None,
    ) -> None:
        self.store = store
        self.monitor = monitor
        self.uploads = uploads
        self.paths = paths
        self.registry = registry  # the sessions that ffmpeg is writing into right now (shared with the recorder)
        self.cookies = cookies  # their status goes into the state
        self.activity = activity  # when each room was last on air: the order of the rooms
        self.snapshots = snapshots  # clips and pictures of the rooms (None: the web dashboard is off, so there are none)
        self.meter = meter  # CPU and memory of the program (None together with the snapshots)
        self.live_views = live_views
        self.pause = pause  # the pause-recording switch, for the "hold" part of the state
        self.disk_guard = disk_guard  # the guard whose levels go into the disk part of the state
        self._disk: tuple[float, dict[str, int]] = (0.0, {})

    def _recording_info(self) -> dict[str, dict[str, Any]]:
        """Per room folder: when the running session started, how big its open part is, how many parts it has."""
        info: dict[str, dict[str, Any]] = {}
        for session_dir in self.registry.snapshot():
            parts = []
            with contextlib.suppress(OSError):
                parts = sorted(session_dir.glob("*.mp4"))
            size = 0
            if parts:
                with contextlib.suppress(OSError):
                    size = parts[-1].stat().st_size
            info[str(session_dir.parent).lower()] = {"started": self._session_started(session_dir), "part_bytes": size, "parts": len(parts)}
        return info

    @staticmethod
    def _session_started(session_dir: Path) -> float | None:
        """When a recording session started: the stamp that ends the name of its folder (no file is looked at)."""
        return session_start(session_dir.name)

    def _session_starts(self) -> dict[str, float | None]:
        """Per room folder: when the running session started. Memory only: the registry and the folder names."""
        return {str(session_dir.parent).lower(): self._session_started(session_dir) for session_dir in self.registry.snapshot()}

    def _last_live(self, room: Room) -> float | None:
        return self.activity.last_live(room.key)

    def _live_since(self, room: Room, kind: str, session_started: float | None) -> float | None:
        """The start of the broadcast that is on now; the start of the running session when the activity record has none."""
        if kind not in _SINCE_KINDS:
            return None
        since = self.activity.live_since(room.key)
        return since if since is not None else session_started

    def room_order(self) -> list[str]:
        """The keys of the rooms in the order of the state (the dashboards and the bot show the list in it).

        Memory only, no lock of the state: the console asks for it on its own thread twice a second, and neither a slow
        disk nor the state that the site is building may hold it up. The same inputs and the same sort key as the
        state's, so the order is the same; what the state would look up on disk first (`seed_activity`) is not done here."""
        starts = self._session_starts()
        keyed = []
        for room in self.store.snapshot():
            kind = classify(room, self.monitor.status_for(room))
            session = starts.get(str(self.paths.room_dir(room)).lower()) if kind in KINDS_RECORDED else None
            key = display_key(kind, self._live_since(room, kind, session), self._last_live(room), room.name or room.room_id)
            keyed.append((key, room.key))
        keyed.sort(key=lambda item: item[0])
        return [key for _sort_key, key in keyed]

    def _disk_usage(self) -> dict[str, int]:
        """Free and total bytes of the recordings drive. The guard's own measurement is taken when it has a fresh one (it is made
        in the guard's thread, so a stalled drive stalls nobody here); otherwise the drive is asked, at most every 5 seconds."""
        guard = self.disk_guard
        reading = guard.reading if guard is not None and not guard.stale else None
        if reading is not None:
            return {"free": reading.free, "total": reading.total}
        at, cached = self._disk
        if cached and time.monotonic() - at < 5:
            return cached
        try:
            usage = shutil.disk_usage(drive_to_measure(self.paths.output_root))
            cached = {"free": usage.free, "total": usage.total}
        except OSError:
            cached = {}
        self._disk = (time.monotonic(), cached)
        return cached

    def build(self, shutting_down: bool, web_url: str, bot_status: str) -> dict[str, Any]:
        """The whole state for the site and the bot; `shutting_down`, `web_url` and `bot_status` are the Backend's own."""
        rooms = self.store.snapshot()
        self.activity.seed(rooms)  # a room that was added or imported just now has its history too
        recording = self._recording_info()
        slow_parts = self.uploads.slow_part_counts()
        rows: list[dict[str, Any]] = []
        for room in rooms:
            status = self.monitor.status_for(room)
            kind = classify(room, status)
            changed = self.monitor.changed_at_for(room)
            cover, topic, nick = self.monitor.meta_for(room)
            row: dict[str, Any] = {
                "key": room.key,
                "id": room.display_id,  # the room id for Bigo; `@handle` for Tango (the key is the room's identity, not this)
                "site": room.site_name,
                "site_label": room.site_label,
                "name": room.name or room.room_id,
                "folder": room.folder_name,
                "url": room.url,
                "enabled": room.enabled,
                "kind": kind,
                "status": localize(status),  # (in the language of the request)
                "private": kind == KIND_NO_STREAM and status_key(status) == STATUS_PRIVATE,  # a paid Tango show: the label says PRIVATE, not "no HLS"
                "since": changed.timestamp() if changed else None,
                "cover": bool(cover),
                "topic": localize(topic),  # (a Msg for a Tango room: the language of the request)
                "nick": nick,
                "recording": None,
                "favorite": room.favorite,
                "live_since": None,
                "last_live": self._last_live(room),
                "snap": self._snap_view(room.key),
                "slow_parts": slow_parts.get(room.key, 0),  # parts of the last 24 hours that took far longer to fill than their length
            }
            if kind in KINDS_RECORDED:
                row["recording"] = recording.get(str(self.paths.room_dir(room)).lower())
            # no record of the broadcast: the start of this recording
            row["live_since"] = self._live_since(room, kind, row["recording"].get("started") if row["recording"] else None)
            rows.append(row)
        # The longest recorded broadcast first, then the other rooms on air, then the rest from the one that was on air
        # most recently down to the one that was on air longest ago; the dashboard and the bot show the list as it is.
        rows.sort(key=lambda row: display_key(row["kind"], row["live_since"], row["last_live"], row["name"]))
        kinds = [row["kind"] for row in rows]
        view = self.uploads.view()
        uploads = dataclasses.asdict(view)
        uploads["note"] = localize(view.note)  # (asdict makes plain text of a Msg: the language of the process, not of the request)
        uploads["transfers"] = [
            {**transfer, "fraction": (transfer["sent"] / transfer["total"]) if transfer["total"] else 0.0}
            for transfer in uploads["transfers"]
        ]
        uploads["active"] = self.uploads.active
        uploads["enabled"] = self.uploads.settings.enabled
        disk = dict(self._disk_usage())
        if disk and self.disk_guard is not None:
            disk.update(self.disk_guard.view())  # reserve and resume (bytes) when the guard is on, `stale` when it cannot measure
        if disk:
            disk["warn_below"] = disk.get("reserve", LOW_DISK_BYTES)  # the free space (bytes) under which the page shows the disk as low
        hold = {  # why recording is held back, if it is: the page and the bot show banners from it
            "paused": self.pause is not None and self.pause.paused,
            "disk_low": self.disk_guard is not None and self.disk_guard.low,
            "reasons": [localize(text) for text in self.monitor.hold_snapshot().values()],
        }
        throttled = self.monitor.throttled_last_hour()  # per site, only the sites that refused
        events = [
            {"ts": stamp.timestamp(), "room": localize(room_name), "text": localize(text), "kind": event_kind(text)}
            for stamp, room_name, text in self.monitor.recent_events(80)
        ]
        return {
            "now": time.time(),
            "started": PROCESS_STARTED,
            "summary": {
                "recording": sum(kind in KINDS_RECORDED for kind in kinds),
                "online": sum(kind in KINDS_ONLINE for kind in kinds),
                "total": len(rows),
                "off": sum(kind == KIND_OFF for kind in kinds),
                "errors": sum(kind == KIND_ERROR for kind in kinds),
                "slow_parts": sum(row["slow_parts"] for row in rows),  # (24 hours; only the rooms that are in the list)
                "throttled": sum(throttled.values()),  # how many times a site refused a look in the last hour
            },
            "rooms": rows,
            "uploads": uploads,
            "disk": disk,
            "hold": hold,
            "throttled": throttled,
            "cookies": self.cookies.status(),
            "events": events,
            "web": {"url": web_url},
            "bot": bot_status,
            "previews": {
                "active": self.live_views.active,
                "limit": self.live_views.max_sessions,
                "clips": self.snapshots is not None and self.snapshots.clip_seconds > 0,
            },
            "process": self.meter.usage if self.meter else None,
            "shutting_down": shutting_down,
        }

    def _snap_view(self, key: str) -> dict[str, Any]:
        snap = self.snapshots.view(key) if self.snapshots else None
        if snap is None:
            return {"still": None, "clip": None, "frames": 0, "frames_ts": 0}
        return {"still": snap.still, "clip": snap.clip, "frames": snap.frames, "frames_ts": snap.frames_ts}
