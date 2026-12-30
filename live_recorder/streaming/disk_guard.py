"""The disk guard: below a reserve of free space the recordings are closed cleanly and held, and they resume by themselves
when the space is back above the reserve plus a margin (hysteresis, so a disk hovering around the limit does not flap).

An earlier stage can be switched on (`disk.favorites_only_free_gb`, above the reserve): below it only the favorite rooms are
recorded, the others are closed and wait; it ends at its own level plus the same margin. The two stages are independent: the
reserve stops everything, favorites included, and when it ends the early stage (if the space is still below its level) goes on.

A recording that runs into a full disk is not just lost: ffmpeg dies in the middle of a part and leaves an MP4 without its
index, which is never uploaded. With `delete_after_upload` the disk fills only when delivery stalls (a lost login, a flood
wait, a wrong group), which is when the protection matters.

The guard measures in a thread of its own (a hung network drive can block `shutil.disk_usage` for ever, and nothing may wait
for it) and acts through `Monitor.set_hold` / `clear_hold`, which close recordings through the stop path a user's stop uses.
It deletes nothing and never touches the recording pump. With the guard off (`min_free_gb: 0`) there is no thread and no
measurement.
"""
from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.logging_setup import LOG
from ..core.settings import GB, DiskSettings
from ..delivery.notices import EVENT_DISK_FAVORITES, EVENT_DISK_LOW, EVENT_DISK_NO_FAVORITES, EVENT_DISK_RESTORED
from ..i18n import localize, mark, tr
from .monitor import HOLD_DISK, HOLD_FAVORITES, Monitor, hold_text

EVENT_ROOM = mark("Disk")  # the pseudo-room of the events the guard adds to the feed (shown with `tr(EVENT_ROOM)`)


def drive_to_measure(output_root: Path) -> Path:
    """The path whose drive is measured: the recordings folder, or its drive root while the folder is not made yet."""
    return output_root if output_root.exists() else Path(output_root.anchor or ".")


def size_text(size: float) -> str:
    return tr("{gigabytes:.1f} GB", gigabytes=size / GB)


@dataclass(frozen=True)
class DiskReading:
    free: int
    total: int
    at: float  # wall clock


@dataclass(frozen=True)
class DiskGuardTiming:
    """The guard's pauses; it keeps this object and reads it every time (a test swaps it for a faster one)."""

    interval_seconds: float = 5.0  # between two measurements
    warn_after_failures: int = 3  # failed measurements in a row before one warning goes to the log


class DiskGuard:
    def __init__(
        self,
        settings: DiskSettings,
        monitor: Monitor,
        target: Callable[[], Path],
        usage: Callable[[Path], Any] = shutil.disk_usage,
        clock: Callable[[], float] = time.time,
        timing: DiskGuardTiming = DiskGuardTiming(),
    ) -> None:
        self.settings = settings
        self.monitor = monitor
        self.timing = timing
        self._target = target
        self._usage = usage
        self._clock = clock
        self.reading: DiskReading | None = None  # the last successful measurement (assigned whole: readers need no lock)
        self.low = False  # recording is held for lack of space
        self.favorites_only = False  # the early stage is on: only the favorite rooms are recorded
        self._no_favorites_told = False  # the feed has said that the early stage could not begin (nobody to spare), for this fall
        self.stale = False  # the last measurement failed: `low` is the last decision, not a fresh one
        self._failures = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._crashed = False

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    # --- lifecycle -------------------------------------------------------
    def start(self) -> None:
        """Begin measuring in a thread of its own. Nothing at all when the guard is off."""
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="disk-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Never waits: the thread is a daemon, and a measurement stuck on a dead drive must not hold the exit."""
        self._stop.set()

    def _run(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # the guard must outlive any slip of its own; the traceback goes to the log once
                if not self._crashed:
                    self._crashed = True
                    LOG.exception("Disk guard: the free-space check failed")
            if self._stop.wait(self.timing.interval_seconds):
                return

    # --- one look ---------------------------------------------------------
    def tick(self) -> None:
        """Measure once and decide. Not low -> low when the free space falls below the reserve; low -> not low only when it is
        back at the reserve plus the margin; the early stage the same way with its own two levels. A failed measurement keeps
        the last decisions (and says so in `stale`); a guard that never measured holds nothing."""
        settings = self.settings
        if not settings.enabled:
            return
        try:
            usage = self._usage(self._target())
            reading = DiskReading(int(usage.free), int(usage.total), self._clock())
        except (OSError, ValueError, AttributeError) as exc:
            self._failures += 1
            self.stale = True
            if self._failures == self.timing.warn_after_failures:
                LOG.warning("Disk guard: cannot measure the free space (failures in a row: %d, %s); the previous decision stays", self._failures, exc)
            return
        self._failures = 0
        self.stale = False
        self.reading = reading
        free = reading.free
        reserve_begins = not self.low and free < settings.reserve_bytes
        reserve_ends = self.low and free >= settings.resume_bytes
        stage_begins = stage_ends = False
        if settings.favorites_only_enabled:
            if self.favorites_only:
                stage_ends = free >= settings.favorites_only_resume_bytes
            elif free < settings.favorites_only_bytes:
                if self.monitor.has_favorites():
                    stage_begins = True
                elif not reserve_begins:  # (when the reserve begins at the same time, its line says it all)
                    self._tell_nobody_to_spare(free)
            elif free >= settings.favorites_only_resume_bytes:
                self._no_favorites_told = False  # the fall is over: the next one is told again
        elif self.favorites_only:
            stage_ends = True  # the stage was switched off in the settings while it was on
        # The new holds go on before the old ones are lifted (a rise from the reserve to the early stage must not wake the
        # rooms that the early stage holds), and one measurement tells one thing, whatever number of levels it has crossed.
        closed = 0
        if stage_begins:
            self.favorites_only = True
            self._no_favorites_told = False
            closed += self.monitor.set_hold(HOLD_FAVORITES, hold_text(HOLD_FAVORITES), spare_favorites=True)
        if reserve_begins:
            self.low = True
            closed += self.monitor.set_hold(HOLD_DISK, hold_text(HOLD_DISK))
        if reserve_ends:
            self.low = False
            self.monitor.clear_hold(HOLD_DISK)
        if stage_ends:
            self.favorites_only = False
            self.monitor.clear_hold(HOLD_FAVORITES)
        if reserve_begins:
            self._say_low(free, closed)
        elif stage_begins:
            self._say_favorites_only(free, closed)
        elif reserve_ends or stage_ends:
            self._say_restored(free, everything=not self.favorites_only)

    def _say_low(self, free: int, closed: int) -> None:
        text = tr(EVENT_DISK_LOW, free=size_text(free), closed=closed)
        LOG.warning(
            "Disk guard: %s (reserve %s, resumes at %s)",
            localize(text, "en"), localize(size_text(self.settings.reserve_bytes), "en"), localize(size_text(self.settings.resume_bytes), "en"),
        )
        self.monitor.add_event(tr(EVENT_ROOM), text)

    def _say_favorites_only(self, free: int, closed: int) -> None:
        text = tr(EVENT_DISK_FAVORITES, free=size_text(free), closed=closed)
        settings = self.settings
        LOG.warning(
            "Disk guard: %s (level %s, resumes at %s)",
            localize(text, "en"), localize(size_text(settings.favorites_only_bytes), "en"), localize(size_text(settings.favorites_only_resume_bytes), "en"),
        )
        self.monitor.add_event(tr(EVENT_ROOM), text)

    def _say_restored(self, free: int, *, everything: bool) -> None:
        """The space is back above a level: `everything` when no stage is left, else the favorites are recorded again but the others wait."""
        tail = tr("recordings resume") if everything else tr("recordings resume, but only for the favorites for now")
        self.monitor.add_event(tr(EVENT_ROOM), tr(EVENT_DISK_RESTORED, free=size_text(free), tail=tail))

    def _tell_nobody_to_spare(self, free: int) -> None:
        """Below the early level with no favorite in the list: the stage would hold everybody, which is the reserve's job at the
        reserve's level, so it does not begin. Told once per fall; the stage begins by itself when a star appears."""
        if self._no_favorites_told:
            return
        self._no_favorites_told = True
        text = tr(EVENT_DISK_NO_FAVORITES, free=size_text(free))
        LOG.warning("Disk guard: %s", localize(text, "en"))
        self.monitor.add_event(tr(EVENT_ROOM), text)

    # --- for the state ----------------------------------------------------
    def view(self) -> dict[str, Any]:
        """What the state adds to the disk numbers: the reserve and the level that ends the hold (bytes), `stale`, and with the
        early stage switched on its state, its level and the level that ends it."""
        if not self.enabled:
            return {}
        info: dict[str, Any] = {"reserve": self.settings.reserve_bytes, "resume": self.settings.resume_bytes}
        if self.settings.favorites_only_enabled:
            info["favorites_only"] = self.favorites_only
            info["favorites_only_below"] = self.settings.favorites_only_bytes
            info["favorites_only_resume"] = self.settings.favorites_only_resume_bytes
        if self.stale:
            info["stale"] = True
        return info
