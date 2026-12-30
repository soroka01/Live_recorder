"""One polling and recording thread per room: the monitor checks whether a room is on air, starts the recorder, and keeps
the status of each room and the feed of events the dashboards show. The status words are the `STATUS_*` below; the
pauses are `MonitorTiming`, defined here next to its only user.

A `STATUS_*` is an English TEMPLATE: it is what identifies a status (the key of the Russian catalog, the thing `classify` and the
bot compare), and the status of a room is kept as the `Msg` made from it (`status_msg`), which is shown in the language of whoever
looks. Nothing may compare the words on a screen: compare `status_key(status)` with a `STATUS_*`."""
from __future__ import annotations

import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from ..activity import Activity
from ..core.logging_setup import LOG
from ..core.paths import AppPaths
from ..i18n import Msg, default_language, joined, localize, mark, same_text, status_key, tr
from ..i18n.reasons import reason_of
from ..rooms import Room, RoomStore
from .probe import PRIVATE_TEXT, RoomProbe, SiteDisabled, SiteThrottled
from .recorder import Recorder, StreamRecorder
from .tango.api import TangoError

STATUS_STARTING = mark("starting")
STATUS_CHECKING = mark("checking")
STATUS_OFFLINE = mark("offline")
STATUS_NO_STREAM = mark("ONLINE, no stream available")
STATUS_PRIVATE = mark("PRIVATE")  # on air, but a paid (Premium) Tango show: online, not recorded (like STATUS_NO_STREAM for the rest)
STATUS_RECORDING = mark("RECORDING")
STATUS_FINISHED = mark("broadcast ended")
STATUS_CLOSING = mark("closing the recording…")
STATUS_STOPPED = mark("stopped")
STATUS_ERROR = mark("error: {reason}")  # the reason is a text or a Msg
STATUS_HELD = mark("paused: {reasons}")  # a live room that is not recorded because a hold is on: "paused: low disk space, manually"
STATUS_NOT_STARTED = mark("not started")  # a room that has no thread (yet, or any more)
assert STATUS_PRIVATE == PRIVATE_TEXT  # (the label is the same word in every language)

# The reasons that can hold recording back (`Monitor.set_hold`): the name keys the reason, the text goes into the status.
HOLD_DISK = "disk"
HOLD_FAVORITES = "disk_favorites"  # the early stage of the disk guard: holds only the rooms that are not favorites
HOLD_PAUSE = "pause"
HOLD_TEXTS = {HOLD_DISK: mark("low disk space"), HOLD_PAUSE: mark("manually"), HOLD_FAVORITES: mark("favorites only")}
_HOLD_ORDER = (HOLD_DISK, HOLD_FAVORITES, HOLD_PAUSE)  # the order the reasons are named in a status

EVENT_FEED_SIZE = 100  # events kept for the dashboards
WAIT_SLICE_SECONDS = 0.5  # a wait between two looks is cut into slices this long, to notice a stop or a "check now"
WATCH_TICK_SECONDS = 0.25  # how often the recording's watcher and the blocking stop look at their flags


def hold_text(name: str) -> Msg:
    """The text of the reason `name` (HOLD_DISK...) as the Msg that `set_hold` takes."""
    return Msg(HOLD_TEXTS[name], {}, default_language())


def status_msg(value: object, **params: object) -> Msg:
    """A status as the Msg that is kept for a room: `value` is a `STATUS_*` template (or any text, which then stands for itself).
    Its own text is in the program's language, whatever thread or request builds it; whoever shows it renders it again."""
    if isinstance(value, Msg) and not params:
        return value
    return Msg(status_key(value), params, default_language())


@dataclass(frozen=True)
class MonitorTiming:
    """The monitor's pauses; the monitor keeps this object and reads it every time (a test swaps it for a faster one)."""

    poll_seconds: float = 30
    # A stream that has just ended may still be live (a stalled reader, a dropped segment): look again soon, not after a
    # whole poll, so that the gap in the recording stays short.
    recheck_after_recording_seconds: float = 5
    error_backoff_max_seconds: float = 120  # repeated failures are retried less and less often, up to this
    heartbeat_seconds: float = 30  # a recording that goes on tells the activity record that the room is still on air
    # The rooms must not look at the site in step (a site that sees a burst every 30 s may push back on the address):
    # every wait between two looks at a room is lengthened or shortened by up to this share of it, ...
    poll_jitter_fraction: float = 0.15
    # ... and at the start the first looks are spread over this long, instead of all rooms asking at the same moment.
    # Only the polling waits are touched: a recording that is running is not.
    start_spread_seconds: float = 8
    # When the last reason that holds a room goes away, the held rooms are woken one by one this far apart (not all at once).
    release_stagger_seconds: float = 0.3
    # A recording shorter than this is a short one. The first short one is rechecked after `recheck_after_recording_seconds`
    # (a stalled reader of a live broadcast); every further one in a row waits `short_recording_step_seconds` longer than the
    # one before it, up to `short_recording_max_seconds` (a stream that drops again and again is not worth asking every 5 s).
    short_recording_seconds: float = 60
    short_recording_step_seconds: float = 30
    short_recording_max_seconds: float = 300
    # A site that pushes back (`SiteThrottled`): the room waits at least as long as the site asked (Retry-After), but not more than
    # this. The refusals are counted over the last `throttle_window_seconds` and written to the log once per `throttle_log_seconds`.
    throttle_pause_max_seconds: float = 600
    throttle_window_seconds: float = 3600
    throttle_log_seconds: float = 600


def stagger_offsets(count: int, spread_seconds: float) -> list[float]:
    """When each of `count` rooms makes its first look: room i of n at i * (spread / n), so the last one is always
    less than `spread_seconds` late and the first one is not late at all."""
    if count <= 0:
        return []
    step = max(0.0, spread_seconds) / count
    return [index * step for index in range(count)]


@dataclass(frozen=True)
class _Outcome:
    """What one look at a room decided: how long to wait before the next one, or that the room's thread is to end."""

    pause: float
    stop: bool = False


@dataclass
class _RoomCounters:
    """What a room's thread remembers between its looks."""

    failures: int = 0  # in a row
    short_recordings: int = 0  # in a row: recordings that ended within `short_recording_seconds`
    last_failure: type | None = None  # the kind (class) of the failure before, while failures go on

    def clear_failures(self) -> None:
        self.failures = 0
        self.last_failure = None

    def note_failure_type(self, exc: BaseException) -> bool:
        """True when this failure is the first of a run or of another kind than the one before it."""
        new_kind = self.failures == 1 or type(exc) is not self.last_failure
        self.last_failure = type(exc)
        return new_kind


@dataclass
class RoomRuntime:
    stop: threading.Event = field(default_factory=threading.Event)
    wake: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    status: Msg = field(default_factory=lambda: status_msg(STATUS_STARTING))
    changed_at: datetime = field(default_factory=datetime.now)
    cover: str = ""  # picture of the room from the last check (the web dashboard shows it)
    topic: str = ""
    nick: str = ""
    stream: object | None = None  # the stream being recorded right now: the live view reads it too
    announced: Msg | str = ""  # the last status that went to the activity feed
    finished: bool = False  # the thread has made its last decision: a new start must spawn a new thread
    # The three below are written under `Monitor.lock` (see `set_hold`): the hold and the room's thread decide together.
    recording: bool = False  # the thread has decided to record and has not yet come back from the recorder
    hold_stop: bool = False  # `stop` was set by a hold, not by the user: the recording is closed, the thread goes on polling
    held: bool = False  # the room is live but not recorded because a hold is on: the end of a hold wakes it


class Monitor:
    """One polling/recording thread per room."""

    def __init__(
        self,
        store: RoomStore,
        paths: AppPaths,
        probe: RoomProbe,
        recorder: Recorder,
        activity: Activity,
        timing: MonitorTiming = MonitorTiming(),
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.paths = paths
        self.probe = probe
        self.recorder = recorder
        if isinstance(recorder, StreamRecorder) and recorder.on_stall is None:
            recorder.on_stall = self._recording_stalled  # (a test's stand-in recorder has nothing to tell)
        self.timing = timing
        self._random = rng if rng is not None else random.Random()  # a test passes its own: the jitter is the only randomness
        self._clock = clock  # how long a recording lasted and when a site pushed back (the waits themselves use the real time)
        self._throttled: dict[str, deque[float]] = {}  # per site: when it pushed back, within `throttle_window_seconds`
        self._throttle_logged: dict[str, float] = {}  # per site: when the log last told about it
        self.activity = activity  # when each room was last on air (the order of the rooms in the dashboard)
        self.global_stop = threading.Event()
        self.lock = threading.RLock()
        self.runtimes: dict[str, RoomRuntime] = {}
        self.events: deque[tuple[datetime, str, Msg | str]] = deque(maxlen=EVENT_FEED_SIZE)  # the text is a Msg (or, from older callers, a plain text)
        self._restart_wanted: set[str] = set()  # started while the old thread was still closing its recording
        self._holds: dict[str, Msg] = {}  # the reasons that hold recording back right now: name -> text (see set_hold)
        self._sparing: set[str] = set()  # the names among `_holds` that do not touch the favorite rooms (always a subset of them)

    # --- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self.global_stop.clear()
        rooms = self.store.snapshot()
        LOG.info("Monitoring is starting, rooms=%d, switched off manually=%d", len(rooms), sum(not r.enabled for r in rooms))
        self.start_rooms([room for room in rooms if room.enabled])

    def start_rooms(self, rooms: list[Room]) -> None:
        """Start watching several rooms at once with their first looks spread over `start_spread_seconds` (the program's
        start, "start all", a batch of new rooms): the site must not get them all in the same moment."""
        for room, delay in zip(rooms, stagger_offsets(len(rooms), self.timing.start_spread_seconds)):
            self.start_room(room, first_poll_delay=delay)

    def start_room(self, room: Room, first_poll_delay: float = 0.0) -> str:
        """Start watching one room: "started", "running" (already is) or "closing".

        "closing" means the previous recording of the room is still being closed (or the program is exiting). In the
        first case the room starts by itself the moment that is done, so the caller has nothing to retry.
        `first_poll_delay` holds the thread's first look at the room back (a stop or "check now" ends the wait at once).
        """
        with self.lock:
            if self.global_stop.is_set():
                return "closing"
            runtime = self.runtimes.get(room.key)
            if runtime and runtime.thread and runtime.thread.is_alive() and not runtime.finished:
                if runtime.stop.is_set() and not runtime.hold_stop:
                    self._restart_wanted.add(room.key)
                    return "closing"
                return "running"  # (a recording that a hold is closing: the thread goes on by itself, nothing to restart)
            runtime = RoomRuntime()
            runtime.thread = threading.Thread(
                target=self._room_loop, args=(room, runtime, first_poll_delay), name=f"room-{room.key}", daemon=True
            )
            self.runtimes[room.key] = runtime
            runtime.thread.start()
            LOG.debug("Monitoring thread started: %s", room.folder_name)
            return "started"

    def stop_room(self, room: Room) -> None:
        with self.lock:
            self._restart_wanted.discard(room.key)
            runtime = self.runtimes.get(room.key)
            if runtime:
                # A user's stop wins over a hold, and both changes are made under the lock that `set_hold` takes: a hold
                # cannot turn this stop into "close the recording, keep polling" half way.
                runtime.hold_stop = False
                runtime.stop.set()

    def check_now(self, room: Room) -> None:
        with self.lock:
            runtime = self.runtimes.get(room.key)
        if runtime:
            runtime.wake.set()

    def request_stop(self) -> None:
        """Ask every room to stop without blocking; use `active()` to watch the progress."""
        LOG.info("Monitoring stop requested")
        self.global_stop.set()
        with self.lock:
            self._restart_wanted.clear()
            runtimes = list(self.runtimes.values())
        for runtime in runtimes:
            runtime.stop.set()

    def active(self) -> list[tuple[str, Msg]]:
        """(room folder, status) for rooms whose thread is still running."""
        with self.lock:
            return [
                (name, status_msg(runtime.status))
                for name, runtime in self._named_runtimes()
                if runtime.thread and runtime.thread.is_alive()
            ]

    def stop(self, timeout: float, on_tick: Callable[[int, float], None] | None = None) -> bool:
        """Blocking stop with a shared deadline. Returns True if every thread finished."""
        self.request_stop()
        started = time.monotonic()
        while True:
            remaining = len(self.active())
            elapsed = time.monotonic() - started
            if on_tick:
                on_tick(remaining, elapsed)
            if remaining == 0:
                LOG.info("Monitoring stopped in %.1f s", elapsed)
                return True
            if elapsed >= timeout:
                LOG.warning("Monitoring did not stop within %d s, threads left: %d", timeout, remaining)
                return False
            time.sleep(WATCH_TICK_SECONDS)

    # --- holds: reasons not to record ------------------------------------
    # A hold keeps NEW recordings from starting and closes the running ones through the same stop path a user's stop uses
    # (`runtime.stop`, which the recorder watches), but unlike a user's stop it leaves the room's thread alive: the room
    # keeps being looked at, and when the last reason goes away the held rooms are woken and record again. Any number of
    # reasons can be on at once (the disk is low, the user paused); a room is held while at least one of them applies to it.
    # A reason applies to every room, except one that `spare_favorites` (the early stage of the disk guard): that one leaves the
    # favorite rooms alone. Whether a room is a favorite is read from the room list at the moment of each decision.
    def set_hold(self, name: str, text: str, *, spare_favorites: bool = False) -> int:
        """Switch a reason on (or change its text or scope) and close the running recordings it applies to. Returns how many
        recordings this call began to close. Never blocks: it takes the lock for a few assignments and sets events.

        A room whose `stop` is already set is being stopped for a stronger reason (the user switched it off, it was removed,
        the program is exiting): it is left alone, so that the thread still ends."""
        closed = 0
        with self.lock:
            self._holds[name] = status_msg(text)  # (a `HOLD_TEXTS` template, or a Msg)
            if spare_favorites:
                self._sparing.add(name)
            else:
                self._sparing.discard(name)
            if self.global_stop.is_set():
                return 0
            spared = self.store.favorite_keys() if spare_favorites else frozenset()
            for key, runtime in self.runtimes.items():
                if runtime.recording and not runtime.stop.is_set() and key not in spared:
                    runtime.hold_stop = True
                    runtime.stop.set()
                    closed += 1
        return closed

    def clear_hold(self, name: str) -> None:
        """Switch a reason off. The rooms that no reason holds any more are woken, one after the other (a thread of its own:
        the caller never waits)."""
        with self.lock:
            if self._holds.pop(name, None) is None:
                return
            self._sparing.discard(name)
        self._start_release()

    def refresh_holds(self) -> None:
        """The stars have changed: look at every room again. A recording of a room that a reason applies to now (the star was
        taken off while the early stage of the disk guard is on) is closed the way `set_hold` closes it; a held room that no reason
        holds now (it got a star) is woken. Never blocks."""
        wake = False
        with self.lock:
            if not self._holds or self.global_stop.is_set():
                return
            favorites = self.store.favorite_keys()
            for key, runtime in self.runtimes.items():
                held = bool(self._hold_status(key, favorites))
                if held and runtime.recording and not runtime.stop.is_set():
                    runtime.hold_stop = True
                    runtime.stop.set()
                elif not held and runtime.held:
                    wake = True
        if wake:
            self._start_release()

    def has_favorites(self) -> bool:
        """Whether any room carries a star (the early stage of the disk guard has nobody to spare otherwise)."""
        return bool(self.store.favorite_keys())

    def hold_snapshot(self) -> dict[str, Msg]:
        """The reasons that are on now: name -> text, in the order a status names them."""
        with self.lock:
            return dict(self._ordered_holds())

    def _ordered_holds(self) -> list[tuple[str, Msg]]:
        return sorted(self._holds.items(), key=lambda item: _HOLD_ORDER.index(item[0]) if item[0] in _HOLD_ORDER else len(_HOLD_ORDER))

    def _holds_on(self, key: str, favorites: frozenset[str] | None = None) -> list[tuple[str, Msg]]:
        """Under the lock: the reasons that apply to the room `key`, in the order a status names them. The favorites are read from
        the room list unless the caller has them already, and only when a reason that spares them is on."""
        holds = self._ordered_holds()
        if not self._sparing:
            return holds
        if favorites is None:
            favorites = self.store.favorite_keys()
        if key not in favorites:
            return holds
        return [(name, text) for name, text in holds if name not in self._sparing]

    def _hold_status(self, key: str, favorites: frozenset[str] | None = None) -> Msg | str:
        """Under the lock: the status of a live room that must not be recorded now, or "" when nothing holds it back."""
        holds = self._holds_on(key, favorites)
        if not holds:
            return ""
        everything_held = any(name == HOLD_DISK for name, _text in holds)  # (then "favorites only" would only repeat it)
        reasons = joined(*(text for name, text in holds if not (everything_held and name == HOLD_FAVORITES)))
        return status_msg(STATUS_HELD, reasons=reasons)

    def _start_release(self) -> None:
        threading.Thread(target=self._release_held, name="release-holds", daemon=True).start()

    def _release_held(self) -> None:
        """Wake the held rooms that nothing holds any more, one by one. The list is taken under the lock, the waking is done
        outside it, and the question is asked again before each one (after the stagger): a reason that came back skips the room,
        an exit ends the release."""
        with self.lock:
            waiting = [(key, runtime) for key, runtime in self.runtimes.items() if runtime.held and runtime.thread and runtime.thread.is_alive()]
        woken = 0
        for key, runtime in waiting:
            if not self._free_to_wake(key):
                continue
            if woken and self.global_stop.wait(self.timing.release_stagger_seconds):
                return
            with self.lock:
                if self.global_stop.is_set():
                    return
                if self._hold_status(key):
                    continue
            runtime.wake.set()
            woken += 1

    def _free_to_wake(self, key: str) -> bool:
        with self.lock:
            return not self.global_stop.is_set() and not self._hold_status(key)

    # --- state accessors -------------------------------------------------
    def status_for(self, room: Room) -> Msg:
        """The status of a room as a Msg: compare it with `status_key`, show it with `localize` (or `process_text`)."""
        with self.lock:
            runtime = self.runtimes.get(room.key)
            return status_msg(runtime.status if runtime else STATUS_NOT_STARTED)

    def changed_at_for(self, room: Room) -> datetime | None:
        with self.lock:
            runtime = self.runtimes.get(room.key)
            return runtime.changed_at if runtime else None

    def meta_for(self, room: Room) -> tuple[str, str, str]:
        """(picture URL, stream title, broadcaster nickname) from the last check of the room."""
        with self.lock:
            runtime = self.runtimes.get(room.key)
            return (runtime.cover, runtime.topic, runtime.nick) if runtime else ("", "", "")

    def stream_for(self, room: Room) -> object | None:
        """The stream the room is being recorded from now, or None."""
        with self.lock:
            runtime = self.runtimes.get(room.key)
            return runtime.stream if runtime else None

    def _recording_stalled(self, room: Room) -> None:
        """The recorder killed an ffmpeg that took no data for minutes: the room's recording ends and its next look follows."""
        self.add_event(room.folder_name, tr("ffmpeg stopped taking data: the recording was ended"))

    def add_event(self, room_name: str, text: Msg | str) -> None:
        """Dashboard activity line from outside the room threads (the uploader). A `Msg` is shown in the language of whoever
        looks; the log gets it in English."""
        with self.lock:
            self.events.append((datetime.now(), room_name, text))
        LOG.info("Event: %s | %s", room_name, localize(text, "en"))

    def events_since(self, last_seen: datetime | None) -> list[tuple[datetime, str, Msg | str]]:
        with self.lock:
            return [event for event in self.events if last_seen is None or event[0] > last_seen]

    def recent_events(self, count: int) -> list[tuple[datetime, str, Msg | str]]:
        """The last `count` events (at least 1), the oldest first. The room threads append while this reads."""
        with self.lock:
            return list(self.events)[-count:]

    # --- internals -------------------------------------------------------
    def _named_runtimes(self) -> list[tuple[str, RoomRuntime]]:
        names = {room.key: room.folder_name for room in self.store.snapshot()}
        return [(names.get(key, key), runtime) for key, runtime in self.runtimes.items()]

    def _set_status(self, room: Room, runtime: RoomRuntime, status: Msg | str, announce: bool = True) -> None:
        """Every comparison is by the status itself (its template and its words in the program's language), never by the language of
        a viewer: a status that is set again is not a change, whoever happens to look."""
        status = status_msg(status)
        with self.lock:
            previous = runtime.status
            if same_text(previous, status):
                return
            runtime.status = status
            runtime.changed_at = datetime.now()
            # The feed tells what happened, not that a poll is running: "checking" is skipped, and so is "offline"
            # again right after "offline". What a hold does to every room ("closing", "paused") is not told room by room
            # (`announce=False`): the hold has one line of its own.
            if announce and status_key(status) != STATUS_CHECKING and not same_text(status, runtime.announced):
                runtime.announced = status
                self.events.append((runtime.changed_at, room.folder_name, status))
        LOG.info("Status: %s | %s -> %s", room.folder_name, localize(previous, "en"), localize(status, "en"))

    def _wait(self, runtime: RoomRuntime, seconds: float) -> bool:
        """Sleep until the next poll. True means the room must stop; False means poll again."""
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if runtime.stop.is_set() or self.global_stop.is_set():
                return True
            if runtime.wake.is_set():
                runtime.wake.clear()
                return False
            time.sleep(min(WAIT_SLICE_SECONDS, remaining))
        return False

    def _short_recording_pause(self, in_a_row: int) -> float:
        """The wait after the `in_a_row`-th short recording in a row (the second and later): a step longer each time, up to a limit."""
        return min(self.timing.short_recording_step_seconds * (in_a_row - 1), self.timing.short_recording_max_seconds)

    def _note_throttled(self, room: Room, exc: SiteThrottled) -> None:
        """A site pushed back: counted for the state, and told to the log the first time and then once per `throttle_log_seconds`
        for the whole site (the rooms of a site all fail at once; one line each would be a spam)."""
        with self.lock:
            now = self._clock()
            self._throttled.setdefault(exc.site, deque()).append(now)
            last = self._throttle_logged.get(exc.site)
            loud = last is None or now - last >= self.timing.throttle_log_seconds
            if loud:
                self._throttle_logged[exc.site] = now
            count = self.throttled_last_hour().get(exc.site, 0)
        retry = f"{exc.retry_after:.0f} s" if exc.retry_after else "not given"
        if loud:
            LOG.warning(
                "Site %s limited the requests (HTTP %s, Retry-After: %s), room %s; refusals in the last hour: %d",
                exc.site, exc.status, retry, room.folder_name, count,
            )
        else:
            LOG.debug("Site %s limited the requests (HTTP %s, Retry-After: %s), room %s", exc.site, exc.status, retry, room.folder_name)

    def throttled_last_hour(self) -> dict[str, int]:
        """Per site that pushed back within `throttle_window_seconds`: how many times (sites that did not are absent)."""
        with self.lock:
            now = self._clock()
            counts: dict[str, int] = {}
            for site, stamps in self._throttled.items():
                while stamps and now - stamps[0] > self.timing.throttle_window_seconds:
                    stamps.popleft()
                if stamps:
                    counts[site] = len(stamps)
            return counts

    def _jittered(self, seconds: float) -> float:
        """A wait between two looks at a room, lengthened or shortened by up to `poll_jitter_fraction` of it."""
        fraction = self.timing.poll_jitter_fraction
        if fraction <= 0 or seconds <= 0:
            return seconds
        return max(0.0, seconds * (1 + self._random.uniform(-fraction, fraction)))

    def _room_loop(self, room: Room, runtime: RoomRuntime, first_poll_delay: float = 0.0) -> None:
        counters = _RoomCounters()
        stopped = first_poll_delay > 0 and self._wait(runtime, first_poll_delay)
        while not stopped and not runtime.stop.is_set() and not self.global_stop.is_set():
            try:
                outcome = self._poll_once(room, runtime, counters)
                counters.clear_failures()
            except Exception as exc:
                outcome = _Outcome(self._on_failure(room, runtime, counters, exc))
            if outcome.stop or self._wait(runtime, self._jittered(outcome.pause)):
                break
        self._set_status(room, runtime, STATUS_STOPPED)
        self._leave(room, runtime)

    def _poll_once(self, room: Room, runtime: RoomRuntime, counters: _RoomCounters) -> _Outcome:
        """One look at the room and what follows from it (a recording, a status): how long to wait before the next look."""
        self._set_status(room, runtime, STATUS_CHECKING)
        result = self.probe.probe(room)
        if result.cover:
            runtime.cover = result.cover
        if result.is_live:
            runtime.topic, runtime.nick = result.topic, result.nick
            self._note_live(room)
        else:
            runtime.topic = ""
        if runtime.stop.is_set() or self.global_stop.is_set():
            return _Outcome(self.timing.poll_seconds, stop=True)  # stopped while the check was running: do not start a recording nobody wants
        runtime.held = False  # (decided again below if the room is live)
        pause = self.timing.poll_seconds
        if not result.is_live:
            self._set_status(room, runtime, STATUS_OFFLINE)
            counters.short_recordings = 0  # the broadcast is over: the next one starts afresh
        elif result.stream is None:
            self._set_status(room, runtime, STATUS_PRIVATE if result.private else STATUS_NO_STREAM)
        elif held_text := self._claim_recording(runtime, room.key):
            # Live, but a hold is on (the disk is low, the user paused): not recorded. The room is looked at again
            # after a normal pause, or at once when the last hold ends and wakes it.
            self._set_status(room, runtime, held_text, announce=False)
        else:
            pause = self._record_and_after(room, runtime, result.stream, counters)
        return _Outcome(pause)

    def _record_and_after(self, room: Room, runtime: RoomRuntime, stream, counters: _RoomCounters) -> float:
        """The room is live and nothing holds it: record until the broadcast ends or a stop comes, then settle the status and
        say how long to wait before looking again."""
        self._set_status(room, runtime, STATUS_RECORDING)
        runtime.stream = stream
        recording_began = self._clock()
        try:
            count = self._record(room, runtime, stream)
        finally:
            runtime.stream = None
            self._note_live(room)  # the broadcast was on until now
            closed_by_hold = self._end_recording(runtime)
        LOG.info("Recording of %s finished, files: %d", room.folder_name, count)
        pause = self.timing.poll_seconds
        if closed_by_hold:
            # A hold closed the recording; the broadcast has not ended (and if it had, the hold wins: the room
            # is not announced as "finished" and is looked at again after a normal pause).
            held_text = self._mark_held(runtime, room.key)
            self._set_status(room, runtime, held_text or STATUS_CHECKING, announce=False)
            counters.short_recordings = 0  # (the hold cut it short, not the stream)
            return self.timing.poll_seconds if held_text else self.timing.recheck_after_recording_seconds
        self._set_status(room, runtime, STATUS_FINISHED)
        if count:
            pause = self.timing.recheck_after_recording_seconds
        if self._clock() - recording_began < self.timing.short_recording_seconds:
            counters.short_recordings += 1
        else:
            counters.short_recordings = 0
        if counters.short_recordings > 1:  # the stream keeps dropping: ask less and less often, not every few seconds
            pause = max(pause, self._short_recording_pause(counters.short_recordings))
        return pause

    def _on_failure(self, room: Room, runtime: RoomRuntime, counters: _RoomCounters, exc: Exception) -> float:
        """A look at the room failed: the status, the log line (a traceback for the first failure of a kind, one line for a repeat)
        and the pause, longer for each failure in a row."""
        counters.failures += 1
        failures = counters.failures
        new_kind = counters.note_failure_type(exc)  # the first failure, or another kind than the one before: worth a full report
        pause = min(self.timing.poll_seconds * 2 ** (failures - 1), self.timing.error_backoff_max_seconds)
        if isinstance(exc, SiteThrottled):  # the site asked for a rest: at least as long as it said (but not for ever)
            pause = min(max(pause, exc.retry_after or 0.0), self.timing.throttle_pause_max_seconds)
        # A site that is switched off in config.json is not a failure: its text is the status, one line in the log, no traceback.
        self._set_status(room, runtime, status_msg(str(exc)) if isinstance(exc, SiteDisabled) else self._error_status(exc))
        if isinstance(exc, SiteDisabled):
            if new_kind:
                LOG.warning("Room %s is not checked: %s", room.folder_name, localize(reason_of(exc), "en"))
        elif isinstance(exc, SiteThrottled):
            self._note_throttled(room, exc)  # (counted, and told to the log once in a while: all the rooms of a site fail at once)
        elif isinstance(exc, TangoError) and exc.transient:
            # No network, a timeout, a server error: the text says it all, and with no network at start-up EVERY Tango room
            # fails at once - a traceback each would fill the log with identical ones. One line when the trouble begins.
            if new_kind:
                LOG.warning("Room %s: Tango is not responding, will retry: %s", room.folder_name, localize(reason_of(exc), "en"))
            else:
                LOG.debug("Room %s: Tango still does not answer (in a row: %d): %s", room.folder_name, failures, localize(reason_of(exc), "en"))
        elif new_kind:
            LOG.exception("Monitoring error in room %s", room.folder_name)
        else:  # the same failure again: the traceback is already in the log
            LOG.warning("Monitoring error in room %s (in a row: %d): %s", room.folder_name, failures, localize(reason_of(exc), "en"))
        return pause

    @staticmethod
    def _error_status(exc: BaseException) -> Msg:
        """"error: <why>": the reason keeps its own translation when the failure carries a Msg."""
        return status_msg(STATUS_ERROR, reason=reason_of(exc))

    def _leave(self, room: Room, runtime: RoomRuntime) -> None:
        """The room's thread is done. Decided under the lock, so a start request is never lost between "closing" and gone."""
        with self.lock:  # the whole decision, so that a stop request cannot slip in between "enabled?" and "start"
            runtime.finished = True
            wanted = room.key in self._restart_wanted
            self._restart_wanted.discard(room.key)
            rooms = self.store.snapshot()
            if wanted and not self.global_stop.is_set():
                current = next((item for item in rooms if item.key == room.key and item.enabled), None)
                if current is not None:
                    self.start_room(current)
                    return
            if self.runtimes.get(room.key) is runtime and all(item.key != room.key for item in rooms):
                del self.runtimes[room.key]  # a removed room leaves nothing behind (only if the runtime is still THIS one)

    def _claim_recording(self, runtime: RoomRuntime, key: str) -> Msg | str:
        """The decision to record the room `key`, made under the lock that `set_hold` takes, so that a hold cannot slip in between
        the decision and the recording: "" (and the runtime is marked as recording), or the status that says why not. Whether the
        room is a favorite is looked up now, in the room list (the thread's own `room` is as old as its start)."""
        with self.lock:
            text = self._hold_status(key)
            runtime.held = bool(text)
            runtime.recording = not text
            return text

    def _end_recording(self, runtime: RoomRuntime) -> bool:
        """The recorder has come back. True when the stop that ended it came from a hold (and not from the user or the exit):
        then the stop is taken back so that the thread goes on polling. Under the lock, together with the mark that the
        room records, so that a hold either sees the recording (and closes it) or does not see it at all."""
        with self.lock:
            runtime.recording = False
            by_hold = runtime.hold_stop and not self.global_stop.is_set()
            if by_hold:
                runtime.hold_stop = False
                runtime.stop.clear()
                runtime.announced = ""  # the hold closed it through statuses the feed did not hear: its resumption is news
            return by_hold

    def _mark_held(self, runtime: RoomRuntime, key: str) -> Msg | str:
        """After a recording closed by a hold: the status of the holds that apply to the room now ("" if they ended meanwhile)."""
        with self.lock:
            text = self._hold_status(key)
            runtime.held = bool(text)
            return text

    def _note_live(self, room: Room) -> None:
        self.activity.note_live(room.key)

    def _record(self, room: Room, runtime: RoomRuntime, stream) -> int:
        # Show "closing" as soon as a stop is requested, while ffmpeg finalizes the MP4; until then, keep telling that
        # the room is on air (a recording can go on for hours without a single check of the room).
        done = threading.Event()

        def watch_recording() -> None:
            beat = time.monotonic()
            while not done.is_set():
                if runtime.stop.is_set() or self.global_stop.is_set():
                    self._set_status(room, runtime, STATUS_CLOSING, announce=not runtime.hold_stop)
                    return
                if time.monotonic() - beat >= self.timing.heartbeat_seconds:
                    beat = time.monotonic()
                    self._note_live(room)
                done.wait(WATCH_TICK_SECONDS)

        watcher = threading.Thread(target=watch_recording, daemon=True)
        watcher.start()
        try:
            return self.recorder.record(room, stream, runtime.stop, self.paths.room_dir(room))
        finally:
            done.set()
            watcher.join(timeout=1)
