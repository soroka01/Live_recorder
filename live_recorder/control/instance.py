"""Who is running: the pid file with the process creation time and a phase, and the Windows facts behind it."""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import time
from ctypes import wintypes
from dataclasses import dataclass

from ..core.atomic import write_atomic
from ..core.logging_setup import LOG
from ..core.paths import AppPaths
from ..core.process import PROCESS_QUERY_LIMITED_INFORMATION, process_times
from .timing import ControlTiming

_STILL_ACTIVE = 259


@dataclass(frozen=True)
class Instance:
    pid: int
    created: int  # process creation time, FILETIME ticks


# --- Windows process facts ---------------------------------------------------------------------------


def _kernel32() -> ctypes.WinDLL:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def creation_time(pid: int) -> int | None:
    """When the process started (FILETIME ticks), or None if there is no such running process."""
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return None
        times = process_times(kernel32, handle)
        return None if times is None else times[0]
    finally:
        kernel32.CloseHandle(handle)


def is_running(instance: Instance) -> bool:
    return creation_time(instance.pid) == instance.created


# --- the running recorder ----------------------------------------------------------------------------


class InstanceLock:
    """The claim "this recorder is running", kept in data/live.pid."""

    def __init__(self, paths: AppPaths, timing: ControlTiming = ControlTiming()) -> None:
        self.paths = paths
        self.timing = timing

    def read(self) -> Instance | None:
        """The recorder that is running right now, if the pid file is honest about it."""
        try:
            data = json.loads(self.paths.pid_file.read_text(encoding="utf-8"))
            instance = Instance(int(data["pid"]), int(data["created"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return instance if is_running(instance) else None

    def register(self) -> Instance | None:
        """Claim "the recorder is running". None means another recorder is already running: do not start a second."""
        pid = os.getpid()
        other = self.read()
        if other is not None and other.pid != pid:
            return None
        created = creation_time(pid)
        if created is None:
            return None
        # Leftovers of an earlier run go first: a stop.bat that sees the new pid file must find its request still there.
        for stale in (self.paths.request_file, self.paths.intent_file, self.paths.shutdown_status_file):
            with contextlib.suppress(OSError):
                stale.unlink(missing_ok=True)
        self._write_pid_file(pid, created, "starting")
        return Instance(pid, created)

    def _write_pid_file(self, pid: int, created: int, phase: str) -> None:
        write_atomic(self.paths.pid_file, json.dumps({"pid": pid, "created": created, "phase": phase}))

    def set_phase(self, phase: str) -> None:
        """starting -> running (the dashboard is up and reads requests) -> stopping. Only the registered process may."""
        current = self.read()
        if current is None or current.pid != os.getpid():
            return
        # On Windows the replace fails for a moment while someone (restart.bat polling the pid file) has it open.
        # A phase that is never written would leave "starting" in place and make stop.bat kill a healthy program.
        for _ in range(self.timing.replace_attempts):
            try:
                self._write_pid_file(current.pid, current.created, phase)
                return
            except OSError:
                time.sleep(self.timing.replace_pause)
        LOG.warning("Could not write the phase %s to %s: the file is busy", phase, self.paths.pid_file.name)

    def read_phase(self) -> str:
        """The recorder's phase (starting, running, stopping); "" when there is no readable pid file."""
        try:
            return str(json.loads(self.paths.pid_file.read_text(encoding="utf-8")).get("phase", ""))
        except (OSError, ValueError, AttributeError):
            return ""

    def unregister(self) -> None:
        current = self.read()
        if current is not None and current.pid != os.getpid():
            return
        with contextlib.suppress(OSError):
            self.paths.pid_file.unlink(missing_ok=True)
            self.paths.shutdown_status_file.unlink(missing_ok=True)
