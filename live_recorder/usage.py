"""CPU and memory of the program: this process plus the ffmpeg processes it started, measured the way Task Manager does.

The CPU figure is the processor time the program's processes spent, as a share of the whole processor (every logical
core busy = 100 %). The numbers come from Windows, as the program does; elsewhere they are absent. Reading them takes a
few milliseconds, so the meter does it in its own thread every couple of seconds. Beside them runs the delay meter of the
threads (`LagMeter`): a sleeping thread that wakes ten times a second, which costs nothing.
"""
from __future__ import annotations

import ctypes
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from .core.logging_setup import LOG
from .core.process import PROCESS_QUERY_LIMITED_INFORMATION, process_times

SAMPLE_SECONDS = 2.0
_FILETIME_UNIX_OFFSET = 116_444_736_000_000_000  # 100 ns ticks between 1601-01-01 and 1970-01-01


@dataclass(frozen=True)
class _Process:
    pid: int
    parent_pid: int
    name: str


def descendants(processes: list[_Process], root: int) -> list[_Process]:
    """The process `root` and everything it started, however deep."""
    children: dict[int, list[_Process]] = {}
    by_pid: dict[int, _Process] = {}
    for process in processes:
        children.setdefault(process.parent_pid, []).append(process)
        by_pid[process.pid] = process
    found: list[_Process] = []
    seen = {root}
    pending = [root]
    while pending:
        pid = pending.pop()
        if pid in by_pid:
            found.append(by_pid[pid])
        for child in children.get(pid, ()):
            if child.pid not in seen:  # a reused pid could otherwise make the walk circular
                seen.add(child.pid)
                pending.append(child.pid)
    return found


if os.name == "nt":
    from ctypes import wintypes

    _TH32CS_SNAPPROCESS = 0x2
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    class _Counters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    try:
        _psapi: ctypes.WinDLL | None = ctypes.WinDLL("psapi", use_last_error=True)
        _psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
        _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    except (AttributeError, OSError):  # pragma: no cover - a Windows without psapi
        _psapi = None

    def _processes() -> list[_Process]:
        snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snapshot in (None, _INVALID_HANDLE):
            return []
        found: list[_Process] = []
        try:
            entry = _ProcessEntry()
            entry.dwSize = ctypes.sizeof(_ProcessEntry)
            more = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                found.append(_Process(int(entry.th32ProcessID), int(entry.th32ParentProcessID), entry.szExeFile))
                more = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snapshot)
        return found

    def _times(pid: int) -> tuple[float, float] | None:
        """(started at - unix time, processor seconds spent so far) of a process; None if it is gone or closed to us."""
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            times = process_times(_kernel32, handle)
        finally:
            _kernel32.CloseHandle(handle)
        if times is None:
            return None
        created, kernel, user = times
        return (created - _FILETIME_UNIX_OFFSET) / 1e7, (kernel + user) / 1e7

    def process_memory_bytes() -> int | None:
        """Private memory of this process."""
        if _psapi is None:
            return None
        counters = _Counters()
        counters.cb = ctypes.sizeof(_Counters)
        if _psapi.GetProcessMemoryInfo(_kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return int(counters.PrivateUsage)
        return None
else:  # pragma: no cover - the program is for Windows
    def _processes() -> list[_Process]:
        return []

    def _times(pid: int) -> tuple[float, float] | None:
        return None

    def process_memory_bytes() -> int | None:
        return None


class LagMeter:
    """How late the threads of this process get the processor: a thread of its own sleeps `interval` seconds over and over
    and notes how much longer than that the sleep took. A busy interpreter (a thread that holds the GIL, a CPU that is taken)
    shows as a long overrun here before it shows anywhere else. Keeps the last `window_seconds` of overruns.

    The clock and the wait are parameters so that a test can run it on a clock of its own; `wait(seconds)` sleeps and returns
    True when the meter has been stopped."""

    def __init__(
        self,
        interval: float = 0.1,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        self.interval = interval
        self.window_seconds = window_seconds
        self._clock = clock
        self._stop = threading.Event()
        self._wait = wait if wait is not None else self._stop.wait
        self._lock = threading.Lock()
        self._overruns: deque[tuple[float, float]] = deque()  # (when it was noted, seconds late), oldest first
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, name="lag-meter", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.is_set():
            began = self._clock()
            if self._wait(self.interval):
                return
            ended = self._clock()
            self.note(ended, ended - began - self.interval)

    def note(self, now: float, overrun: float) -> None:
        """One measurement: at `now` a sleep took `overrun` seconds longer than it should have."""
        with self._lock:
            self._overruns.append((now, max(0.0, overrun)))
            while self._overruns and now - self._overruns[0][0] > self.window_seconds:
                self._overruns.popleft()

    def snapshot(self) -> dict[str, float | None]:
        """{"lag_ms": 95th percentile, "lag_max_ms": the worst} of the last minute; both None before the first measurement."""
        with self._lock:
            values = sorted(overrun for _at, overrun in self._overruns)
        if not values:
            return {"lag_ms": None, "lag_max_ms": None}
        p95 = values[max(0, math.ceil(0.95 * len(values)) - 1)]  # nearest rank
        return {"lag_ms": round(p95 * 1000, 1), "lag_max_ms": round(values[-1] * 1000, 1)}


class ResourceMeter:
    """`usage` is {"cpu", "cpu_ffmpeg", "memory", "lag_ms", "lag_max_ms"}: percent of the whole processor, bytes, and the
    scheduling delay of threads in milliseconds (see `LagMeter`); None until the first measurement is ready (a rate needs two
    points). The lag meter starts and stops with the meter."""

    def __init__(self, lag: LagMeter | None = None) -> None:
        self.usage: dict[str, float | None] | None = None
        self.lag = lag if lag is not None else LagMeter()
        self._cores = os.cpu_count() or 1
        self._previous: dict[tuple[int, float], float] | None = None
        self._previous_wall = 0.0
        self._previous_at = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.lag.start()
        if os.name == "nt" and self._thread is None:
            self._thread = threading.Thread(target=self._run, name="usage", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.lag.stop()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)

    def _measure(self) -> dict[str, float | None] | None:
        """The load of the processes together with the delay of the threads (None while the load has no rate yet)."""
        sampled = self.sample()
        return None if sampled is None else {**sampled, **self.lag.snapshot()}

    def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                self.usage = self._measure()
                failures = 0
            except Exception:
                self.usage = None
                failures += 1
                if failures == 1:
                    LOG.exception("Could not measure the CPU load")
            self._stop.wait(SAMPLE_SECONDS * min(failures + 1, 10))

    def sample(self) -> dict[str, float | None] | None:
        now, wall = time.monotonic(), time.time()
        spent: dict[tuple[int, float], float] = {}
        ffmpeg: set[tuple[int, float]] = set()
        for process in descendants(_processes(), os.getpid()):
            times = _times(process.pid)
            if times is None:
                continue
            identity = (process.pid, times[0])
            spent[identity] = times[1]
            if "ffmpeg" in process.name.casefold():
                ffmpeg.add(identity)
        previous, previous_wall, previous_at = self._previous, self._previous_wall, self._previous_at
        self._previous, self._previous_wall, self._previous_at = spent, wall, now
        if previous is None or now <= previous_at:
            return None
        total = ffmpeg_total = 0.0
        for identity, seconds in spent.items():
            if identity in previous:
                delta = seconds - previous[identity]
            elif identity[1] >= previous_wall - 1.0:
                delta = seconds  # started since the last sample: everything it spent was spent in the interval
            else:
                continue
            total += delta
            if identity in ffmpeg:
                ffmpeg_total += delta
        scale = 100.0 / ((now - previous_at) * self._cores)
        return {
            "cpu": min(100.0, max(0.0, total * scale)),
            "cpu_ffmpeg": min(100.0, max(0.0, ffmpeg_total * scale)),
            "memory": process_memory_bytes(),
        }
