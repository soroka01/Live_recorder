"""What the recorder can do and show, shared by the web dashboard and the Telegram bot.

One `Backend` per process: both front ends read the same state and change the room list through the same methods,
under the same lock, so they can never disagree or step on each other.
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from .activity import Activity
from .core.logging_setup import LOG
from .core.paths import AppPaths
from .core.registry import RecordingRegistry
from .core.vocabulary import KINDS_ONLINE
from .covers import CoverCache
from .delivery.uploads import UploadService
from .i18n import language, mark, tr, use_language
from .live_view import SHUTTING_DOWN, LiveViewError, LiveViewManager
from .logs import LogReader
from .resolver import RoomResolver, split_inputs
from .rooms import Room, RoomStore, import_existing_folders
from .sites import site_info
from .snapshots import GALLERY_SIZE, SnapshotService
from .state import StateProjection, classify
from .streaming.auth import ChromeCookies
from .streaming.disk_guard import DiskGuard
from .streaming.monitor import Monitor
from .streaming.pause import PauseMode
from .streaming.probe import RoomProbe
from .usage import ResourceMeter

STATE_CACHE_SECONDS = 0.5
MAX_ADD_AT_ONCE = 100
NO_SUCH_ROOM = mark("There is no such room in the list")  # a template: shown with tr(NO_SUCH_ROOM)
RECENT_FILES = 15
MAX_KEYS = 500  # the most room keys one call of set_favorite / bulk takes (the page sends longer lists in pieces)


def open_live_stream(probe: RoomProbe, room: Room) -> Any:
    """A fresh stream object of a room that is on air now, for a live view in the browser."""
    result = probe.probe(room)
    if not result.is_live:
        raise LiveViewError(tr("The room is not on air right now"))
    if result.stream is None:
        raise LiveViewError(tr("{site} did not provide a public stream for this room", site=room.site_label))
    return result.stream


def _listed(problems: list[str]) -> str:
    """The first three problems of an add, one after another, and how many more there are."""
    more = f" {tr('… ({count} more)', count=len(problems) - 3)}" if len(problems) > 3 else ""
    return "; ".join(problems[:3]) + more


class ActionError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.details = details or {}  # more fields of the error answer (the setting a message is about)


# --- the shared backend ---------------------------------------------------------------------------------------


class Backend:
    def __init__(
        self,
        store: RoomStore,
        monitor: Monitor,
        uploads: UploadService,
        paths: AppPaths,
        registry: RecordingRegistry,
        probe: RoomProbe,
        cookies: ChromeCookies,
        request_exit: Callable[[str], None],
        activity: Activity,
        snapshots: SnapshotService | None,
        meter: ResourceMeter | None,
        *,
        covers: CoverCache,
        logs: LogReader,
        live_views: LiveViewManager,
        pause: PauseMode | None = None,
        disk_guard: DiskGuard | None = None,
        resolver: RoomResolver | None = None,
    ) -> None:
        self.store = store
        self.monitor = monitor
        self.uploads = uploads
        self.paths = paths
        self.registry = registry  # the sessions that ffmpeg is writing into right now (shared with the recorder)
        self.probe = probe  # for the live view of a room that is not being recorded
        self.cookies = cookies  # their status goes into the state
        self._request_exit = request_exit
        self.activity = activity  # when each room was last on air: the order of the rooms
        self.snapshots = snapshots  # clips and pictures of the rooms (None: the web dashboard is off, so there are none)
        self.meter = meter  # CPU and memory of the program (None together with the snapshots)
        self._web_url = ""  # the web dashboard says it through set_web_url once it listens
        self._bot_status = ""  # the Telegram bot says it through set_bot_status: "@name" while it works
        self.covers = covers  # the pictures of the rooms
        self.logs = logs  # the end of the log file
        self.live_views = live_views  # the live views of rooms in the browser
        self.pause = pause  # the pause-recording switch (None: this backend has none, the state says "not paused")
        self.disk_guard = disk_guard  # the free-space guard (None: none; its levels are then not in the state)
        self.resolver = resolver if resolver is not None else RoomResolver()  # what a typed link or id becomes (no sites: Bigo only)
        self.shutting_down = False  # set by begin_shutdown (Application calls it when the exit begins): the room list is no longer changed
        self._state_lock = threading.Lock()
        self._states: dict[str, tuple[float, dict[str, Any]]] = {}  # per language: the texts of the state are in the language of the asker
        self._generation = 0  # counts invalidate() calls: a state built while one happened is never cached
        self._ops = threading.Lock()  # one change of the room list at a time
        self.projection = StateProjection(
            store, monitor, uploads, paths, registry, cookies, activity, snapshots, meter, live_views, pause=pause, disk_guard=disk_guard,
        )

    # --- what the front ends say about themselves --------------------------------------------------------------
    @property
    def web_url(self) -> str:
        return self._web_url

    @property
    def bot_status(self) -> str:
        return self._bot_status

    def set_web_url(self, url: str) -> None:
        self._web_url = url

    def set_bot_status(self, text: str) -> None:
        self._bot_status = text

    # --- reading ---------------------------------------------------------------------------------------------
    def room_by_key(self, key: str) -> Room | None:
        wanted = key.lower()
        return next((room for room in self.store.snapshot() if room.key == wanted), None)

    def state(self, lang: str | None = None) -> dict[str, Any]:
        """The state for a front end, with its texts in `lang` (the language of the current request or, outside a request, of the
        program, when none is given). A snapshot is kept per language: the answer for one viewer is never shown to another."""
        with use_language(lang):
            code = language()
            with self._state_lock:  # (held only for the lookup: the build below reads folders and the drive and may be slow)
                at, cached = self._states.get(code, (0.0, {}))
                if cached and time.monotonic() - at < STATE_CACHE_SECONDS:
                    return cached
                generation = self._generation
            fresh = self.projection.build(self.shutting_down, self._web_url, self._bot_status)
            with self._state_lock:
                if generation == self._generation:  # nothing was invalidated meanwhile: otherwise this state is already out of date
                    self._states[code] = (time.monotonic(), fresh)
            return fresh

    def room_order(self) -> list[str]:
        """The keys of the rooms in the order of the state (see StateProjection.room_order)."""
        return self.projection.room_order()

    def seed_activity(self) -> None:
        """Fill in the history of rooms that have none yet (reads the upload journal and the folders: not for a UI thread)."""
        self.activity.seed(self.store.snapshot())

    def log_tail(self, lines: int, level: str = "", query: str = "") -> list[str]:
        return self.logs.tail(lines, level, query)

    def backlog(self) -> dict[str, int]:
        summary = self.uploads.backlog_summary()
        return {
            "backlog_files": len(summary.backlog_paths),
            "backlog_bytes": summary.backlog_bytes,
            "failed_files": len(summary.failed_paths),
            "failed_bytes": summary.failed_bytes,
            "delete_after_upload": int(self.uploads.settings.delete_after_upload),
        }

    # --- pictures ----------------------------------------------------------------------------------------
    def thumbnail(self, room: Room) -> tuple[bytes, str] | None:
        cover, _topic, _nick = self.monitor.meta_for(room)
        if not cover:
            return None
        kind = classify(room, self.monitor.status_for(room))
        live = kind in KINDS_ONLINE
        return self.covers.thumbnail(
            room.key, cover, live, lambda: [item.key for item in self.store.snapshot()], site_info(room.site_name).referer
        )

    def snapshot_file(self, key: str, what: str, number: int = 0) -> Path | None:
        """The file of a room's still ("still"), clip ("clip", its version) or gallery frame ("frame", its slot).

        The path is built from the key of a room that is in the list, never from the request itself."""
        room = self.room_by_key(key)
        if room is None or self.snapshots is None:
            return None
        if what == "still":
            return self.snapshots.still_path(room.key)
        if what == "clip":
            return self.snapshots.clip_path(room.key, number)
        if what == "frame" and 0 <= number < GALLERY_SIZE:
            return self.snapshots.frame_path(room.key, number)
        return None

    # --- actions ---------------------------------------------------------------------------------------------
    def _room(self, key: str) -> Room:
        room = self.room_by_key(key)
        if room is None:
            raise ActionError(tr(NO_SUCH_ROOM), HTTPStatus.NOT_FOUND)
        return room

    def needs_network(self, text: str) -> bool:
        """Whether `add_room(text, …)` has to ask a site (a Tango link or name): then call it off the UI thread, it can take
        tens of seconds. Adding a Bigo room never does."""
        return self.resolver.needs_network(text)

    def release_lookup_thread(self) -> None:
        """For the thread that ran `add_room` because `needs_network` was true: call it when that thread is done (in a `finally`).
        Never an error of the add: a failure to let go of the site client's resources is logged and nothing more."""
        try:
            self.resolver.release_thread()
        except Exception:
            LOG.exception("Could not release the resources of the lookup thread")

    def add_room(self, text: str, name: str, favorite: bool = False) -> str:
        """One room (with a name for its folder) or several at once, separated by spaces, commas or new lines. `favorite` marks
        the rooms that THIS call adds with a star (a room that was in the list already is left as it is).

        What a Tango link or name means is found out over the network BEFORE the room list is locked (`_changing`): only the
        cheap change of the list is made under the lock, so a slow site never holds up the other actions."""
        self._guard()
        tokens = split_inputs(text)
        if len(tokens) > 1:
            return self._add_rooms(tokens, favorite)
        try:
            room = self.resolver.resolve_one(text, name)
        except ValueError as exc:  # a wrong input, or ResolveError / ResolveTimeout: the site could not say (both are ValueErrors)
            raise ActionError(str(exc)) from exc
        if favorite:
            room = dataclasses.replace(room, favorite=True)
        with self._changing():
            if not self.store.add(room):
                raise ActionError(tr("This room is already in the list"), HTTPStatus.CONFLICT)
            with contextlib.suppress(OSError):
                self.paths.room_dir(room).mkdir(parents=True, exist_ok=True)
            self.monitor.start_room(room)
        self.invalidate()
        return tr("Added: {name}", name=room.folder_name)

    def _add_rooms(self, tokens: list[str], favorite: bool = False) -> str:
        if len(tokens) > MAX_ADD_AT_ONCE:
            raise ActionError(tr("You can add at most {limit} rooms at a time", limit=MAX_ADD_AT_ONCE))
        wanted, problems = self.resolver.resolve_many(tokens)  # before the lock: Tango inputs are resolved over the network
        if favorite:
            wanted = [dataclasses.replace(room, favorite=True) for room in wanted]
        added: list[Room] = []
        with self._changing():
            for room in wanted:
                if self.store.add(room):
                    with contextlib.suppress(OSError):
                        self.paths.room_dir(room).mkdir(parents=True, exist_ok=True)
                    added.append(room)
            self.monitor.start_rooms(added)  # the first looks are spread, not made in the same moment
        self.invalidate()
        if not added:
            if problems:
                raise ActionError(_listed(problems))
            raise ActionError(tr("All these rooms are already in the list"), HTTPStatus.CONFLICT)
        message = tr("Rooms added: {count}", count=len(added))
        if len(wanted) > len(added):
            message += tr(". Already in the list: {count}", count=len(wanted) - len(added))
        if problems:
            message += tr(". Not added: {problems}", problems=_listed(problems))
        return message

    def start_room(self, key: str) -> str:
        return self.start_room_with_result(key)[0]

    def start_room_with_result(self, key: str) -> tuple[str, str]:
        """Start a room: the message, and what the monitor answered ("started", "running" or "closing")."""
        self._guard()
        with self._changing():
            room = self._room(key)  # looked up under the lock: a room removed a moment ago is not started
            self._set_enabled(room, True)  # first: a room whose recording is still closing restarts only if enabled
            result = self.monitor.start_room(room)
        self.invalidate()
        if result == "closing":
            return tr("Monitoring on: {name} (starts once the previous recording is closed)", name=room.folder_name), result
        return tr("Monitoring on: {name}", name=room.folder_name), result

    def stop_room(self, key: str) -> str:
        self._guard()
        with self._changing():
            room = self._room(key)
            self._set_enabled(room, False)
            self.monitor.stop_room(room)
        self.invalidate()
        return tr("Monitoring off: {name}", name=room.folder_name)

    def check_room(self, key: str) -> str:
        self._guard()
        with self._changing():
            room = self._room(key)
            if not room.enabled:
                raise ActionError(tr("Monitoring is off: press “Start” first"), HTTPStatus.CONFLICT)
            self.monitor.check_now(room)
        return tr("Checking {name}", name=room.folder_name)

    def remove_room(self, key: str) -> str:
        self._guard()
        with self._changing():
            room = self._room(key)
            if not self.store.remove(room):  # first: a room that is still closing must not find itself in the list and restart
                raise ActionError(tr(NO_SUCH_ROOM), HTTPStatus.NOT_FOUND)
            self.monitor.stop_room(room)
        if self.snapshots is not None:
            self.snapshots.forget(room.key)  # its pictures go with it; what the room was is still in the activity record
        self.invalidate()
        return tr("{name} removed from the list (the recordings on disk are kept)", name=room.folder_name)

    def set_favorite(self, keys: object, favorite: object) -> str:
        self._guard()
        if isinstance(keys, list) and len(keys) > MAX_KEYS:
            raise ActionError(tr("Too many rooms at once: at most {limit}", limit=MAX_KEYS))
        if not isinstance(keys, list) or not keys or not all(isinstance(key, str) for key in keys):
            raise ActionError(tr("No rooms given"))
        if not isinstance(favorite, bool):
            raise ActionError(tr("Specify whether to add to favorites or to remove"))
        wanted = {key.lower() for key in keys}
        with self._changing():
            rooms = [room for room in self.store.snapshot() if room.key in wanted]
            if not rooms:
                raise ActionError(tr(NO_SUCH_ROOM), HTTPStatus.NOT_FOUND)
            changed = self.store.set_favorite(rooms, favorite)
            if changed:
                self.monitor.refresh_holds()  # the early stage of the disk guard spares the stars: a changed star changes who is held
        self.invalidate()
        if len(rooms) == 1:
            name = rooms[0].folder_name
            return tr("{name}: in favorites", name=name) if favorite else tr("{name}: removed from favorites", name=name)
        if not changed:
            return tr("No changes: the stars are already set")
        return tr("Added to favorites: {count}", count=len(changed)) if favorite else tr("Removed from favorites: {count}", count=len(changed))

    def favorites_monitor(self, mode: str) -> str:
        """Monitoring by the stars: "enable" switches the favorites on, "only" also switches everybody else off,
        "others_off" switches the others off and leaves the favorites as they are."""
        self._guard()
        if mode not in ("enable", "only", "others_off"):
            raise ActionError(tr("Unknown action"))
        with self._changing():
            rooms = self.store.snapshot()  # taken under the lock: it is what the changes below are made to
            favorites = [room for room in rooms if room.favorite]
            if not favorites:
                raise ActionError(tr("No favorites yet: mark rooms with a star"))
            to_enable = [room for room in favorites if not room.enabled] if mode in ("enable", "only") else []
            to_disable = [room for room in rooms if not room.favorite and room.enabled] if mode in ("only", "others_off") else []
            for room in to_enable:
                self.store.set_enabled(room, True)
            self.monitor.start_rooms(to_enable)
            for room in to_disable:
                self.store.set_enabled(room, False)
                self.monitor.stop_room(room)
        self.invalidate()
        parts = []
        if to_enable:
            parts.append(tr("favorites turned on: {count}", count=len(to_enable)))
        if to_disable:
            parts.append(tr("others turned off: {count}", count=len(to_disable)))
        return tr("Done: {parts}", parts=", ".join(parts)) if parts else tr("Nothing needed changing")

    def set_recording_paused(self, paused: object) -> str:
        """Pause or resume recording (the monitor holds new recordings and closes the running ones; uploads go on). It does not
        touch the rooms' own on/off switches, so it needs no `_changing()`: it only has to refuse once the exit has begun."""
        self._guard()
        if not isinstance(paused, bool):
            raise ActionError(tr("Specify whether to pause or to resume recording"))
        if self.pause is None:
            raise ActionError(tr("Recording pause is not available here"), HTTPStatus.NOT_IMPLEMENTED)
        changed = self.pause.set(paused)
        self.invalidate()
        if paused:
            if changed:
                return tr("Recording paused: recordings in progress are being closed, new ones will not start")
            return tr("Recording is already paused")
        return tr("Recording is resuming") if changed else tr("Recording was not paused")

    def room_files(self, key: str) -> list[dict[str, Any]]:
        """The newest recordings of a room and what became of them (empty while the uploader has no journal)."""
        room = self._room(key)
        return [
            {"name": record.path.name, "size": record.size, "mtime": record.mtime, "state": record.state,
             "local": record.local, "error": record.last_error}
            for record in self.uploads.recent_files(room.key, RECENT_FILES)
        ]

    def open_folder(self, key: str) -> str:
        return self._open_in_explorer(self.paths.room_dir(self._room(key)))

    def open_root_folder(self) -> str:
        """The folder with all the recordings."""
        return self._open_in_explorer(self.paths.output_root)

    def _open_in_explorer(self, folder: Path) -> str:
        with contextlib.suppress(OSError):
            folder.mkdir(parents=True, exist_ok=True)
        explorer = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")  # not a search through the app folder
        try:
            subprocess.Popen([explorer, str(folder)])
        except OSError as exc:
            LOG.warning("Could not open the folder %s in Explorer: %s", folder, exc)
            raise ActionError(tr("Could not open the folder in Explorer"), HTTPStatus.INTERNAL_SERVER_ERROR) from exc
        return tr("Folder opened in Explorer")

    def bulk(self, action: str, keys: object = None) -> str:
        """Switch monitoring on ("start") or off ("stop") for the rooms. `keys` (at most 500, like `set_favorite`) limits it
        to those rooms - the ones a page shows after its filter; keys that are not in the list are skipped. No `keys` at all
        (None): all the rooms; an empty list: none (a page whose filter shows nothing must not switch everything)."""
        self._guard()
        if action not in ("start", "stop"):
            raise ActionError(tr("Unknown action"))
        if keys is not None and (not isinstance(keys, list) or len(keys) > MAX_KEYS or not all(isinstance(key, str) for key in keys)):
            raise ActionError(tr("The list of rooms is invalid"))
        wanted = {key.lower() for key in keys} if keys is not None else None
        changed: list[Room] = []
        with self._changing():
            for room in self.store.snapshot():
                if wanted is not None and room.key not in wanted:
                    continue
                if action == "start" and not room.enabled:
                    self.store.set_enabled(room, True)
                    changed.append(room)
                elif action == "stop" and room.enabled:
                    self.store.set_enabled(room, False)
                    self.monitor.stop_room(room)
                    changed.append(room)
            if action == "start":
                self.monitor.start_rooms(changed)  # the first looks are spread, not made in the same moment
        self.invalidate()
        if action == "start":
            return tr("Monitoring on: {count} room(s)", count=len(changed))
        return tr("Monitoring off: {count} room(s)", count=len(changed))

    def import_folders(self) -> str:
        self._guard()
        with self._changing():
            added = import_existing_folders(self.store, self.paths.output_root)
            self.monitor.start_rooms(added)
        self.invalidate()
        return tr("Rooms added: {count}", count=len(added)) if added else tr("No new rooms in the recordings folder")

    def send_backlog(self) -> str:
        self._guard()
        count = self.uploads.requeue(self.uploads.backlog_summary())
        return tr("Added to the upload queue: {count}", count=count)

    def _guard(self) -> None:
        if self.shutting_down:
            raise ActionError(tr("The program is shutting down: changes are not being accepted"), HTTPStatus.SERVICE_UNAVAILABLE)

    @contextlib.contextmanager
    def _changing(self) -> Iterator[None]:
        """One change of the room list at a time, and none once the exit has begun (checked again under the lock: the flag
        may have been set while this change waited for the one before it)."""
        with self._ops:
            self._guard()
            yield

    def _set_enabled(self, room: Room, enabled: bool) -> None:
        if self.store.set_enabled(room, enabled) is None:  # removed meanwhile: nothing may be started for it
            raise ActionError(tr(NO_SUCH_ROOM), HTTPStatus.NOT_FOUND)

    def start_background(self) -> None:
        """Start what works beside the recordings: the activity record, the clips and pictures, the CPU meter."""
        self.activity.start()
        if self.snapshots is not None:
            self.snapshots.start()
        if self.meter is not None:
            self.meter.start()

    def stop_background(self) -> None:
        """Stop them (again: harmless). Never waits for a picture that is being cut."""
        if self.snapshots is not None:
            self.snapshots.stop()
        if self.meter is not None:
            self.meter.stop()
        self.activity.stop()  # writes the record once more

    def page_seen(self) -> None:
        """A visible page of the dashboard asked for the state: clips are worth making for it."""
        if self.snapshots is not None:
            self.snapshots.touch()

    def begin_shutdown(self) -> None:
        """The exit has begun: refuse changes, end the live views (they would only hold the stream and the CPU)."""
        self.shutting_down = True
        self.close_live_views()
        if self.snapshots is not None:
            self.snapshots.request_stop()  # a picture that is being cut is dropped, the exit does not wait for it
        self.invalidate()

    def exit_program(self, kind: str) -> str:
        if kind not in ("stop", "restart"):
            raise ActionError(tr("Unknown action"))
        if self.shutting_down:
            return tr("The program is already shutting down")
        self._request_exit(kind)
        return tr("The program is stopping…") if kind == "stop" else tr("The program is restarting…")

    def open_stream(self, room: Room) -> Any:
        """The stream for a live view: the one already being recorded (no extra request to BIGO), else a fresh look."""
        if self.shutting_down:
            raise LiveViewError(tr(SHUTTING_DOWN))
        stream = self.monitor.stream_for(room)
        return stream if stream is not None else open_live_stream(self.probe, room)

    def close_live_views(self) -> None:
        self.live_views.close_all()

    @property
    def preview_limit(self) -> int:
        return self.live_views.max_sessions

    def open_preview(self, room: Room, mode: str) -> Any:
        """A live view of a room in the browser (raises LiveViewError when it cannot be opened)."""
        return self.live_views.open(room, mode)

    def preview_status(self, key: str) -> dict[str, Any]:
        return {"error": self.live_views.last_error(key), "active": self.live_views.active, "limit": self.preview_limit}

    def invalidate(self) -> None:
        with self._state_lock:
            self._generation += 1
            self._states.clear()
