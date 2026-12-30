"""The pause-recording mode: one switch that holds NEW recordings (and closes the running ones cleanly) while the rooms keep
being looked at and the uploads go on; the same switch brings recording back. It is a reason on the monitor's hold list
(`Monitor.set_hold`), next to the disk guard's, so a room is held while either is on.

Unlike "Stop all" it does not write `enabled: false` into every room, so there is no list of rooms to switch on again, and
a room that was off stays off. The switch survives a restart (`data\\recording_pause.json`, written whole and put in place, the
way `bot.json` is): a pause the user forgot is shown at every start so it cannot go unnoticed.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from ..core.atomic import write_atomic
from ..core.logging_setup import LOG
from ..i18n import mark, tr
from .monitor import HOLD_PAUSE, Monitor, hold_text

EVENT_ROOM = mark("Recording")  # the pseudo-room of the events the switch adds to the feed (shown with `tr(EVENT_ROOM)`)
EVENT_PAUSED = mark("recording paused manually")
EVENT_PAUSED_EARLIER = mark("recording paused manually (carried over from the last run)")
EVENT_RESUMED = mark("recording resumed")


class PauseMode:
    def __init__(self, path: Path, monitor: Monitor) -> None:
        self._path = path
        self._monitor = monitor
        # One change at a time, from the first assignment to the call on the monitor: two front ends (the site and the bot) that
        # press at the same moment cannot leave the monitor holding while the switch says "resumed". Taken before the
        # monitor's lock and never the other way round (the monitor knows nothing of this object), so there is no cycle.
        self._lock = threading.Lock()
        self._paused = False

    @property
    def paused(self) -> bool:
        return self._paused

    def restore(self) -> bool:
        """At the start of the program, before the rooms: take up the switch as it was left. Returns whether it is on.

        A file that is not there is the normal case (silent). A file that cannot be read, or that says something other than a
        real `true`/`false`, means "not paused" and a warning."""
        with self._lock:
            paused = self._read()
            if not paused:
                return False
            self._paused = True
            self._monitor.set_hold(HOLD_PAUSE, hold_text(HOLD_PAUSE))
        LOG.warning("Recording has been paused by hand since the last run: resume it with the Pause button")
        self._monitor.add_event(tr(EVENT_ROOM), tr(EVENT_PAUSED_EARLIER))
        return True

    def set(self, paused: bool) -> bool:
        """Switch the pause on or off. Returns whether anything changed. Running recordings are closed through the stop path
        of a user's stop; nothing here waits for them."""
        with self._lock:
            if paused == self._paused:
                return False
            self._paused = paused
            self._write(paused)
            if paused:
                self._monitor.set_hold(HOLD_PAUSE, hold_text(HOLD_PAUSE))
            else:
                self._monitor.clear_hold(HOLD_PAUSE)
        self._monitor.add_event(tr(EVENT_ROOM), tr(EVENT_PAUSED) if paused else tr(EVENT_RESUMED))
        return True

    # --- the file ---------------------------------------------------------
    def _read(self) -> bool:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        except OSError as exc:
            LOG.warning("%s cannot be read (%s): recording is not paused", self._path.name, exc)
            return False
        try:
            value = json.loads(text).get("paused")
        except (ValueError, AttributeError):
            LOG.warning("%s is damaged: recording is not paused", self._path.name)
            return False
        if not isinstance(value, bool):  # "true" in quotes, 1, null: only a real boolean counts
            LOG.warning("%s: paused must be true or false: recording is not paused", self._path.name)
            return False
        return value

    def _write(self, paused: bool) -> None:
        try:  # written whole, then put in place: a crash never leaves a half file
            write_atomic(self._path, json.dumps({"paused": paused}), temp_suffix=".json.tmp")
        except OSError as exc:
            LOG.warning("%s cannot be written (%s): the pause will not survive a restart", self._path.name, exc)
