"""What several parts need to know about processes: child processes get no console window of their own, where the
bundled ffmpeg is, and the times of a Windows process (the pid file's creation time, the CPU meter)."""
from __future__ import annotations

import ctypes
import subprocess
from ctypes import wintypes

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # child processes (ffmpeg, taskkill) get no console window
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000  # enough to read the times of a process, also one of another user


def ffmpeg_exe() -> str:
    """The ffmpeg that comes with imageio-ffmpeg (looked for on first use, not when this module is imported)."""
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def process_times(kernel32: ctypes.WinDLL, handle: int) -> tuple[int, int, int] | None:
    """(created, kernel, user) of the process behind an open handle, in FILETIME ticks (100 ns); None when Windows refuses.

    `kernel32` is the DLL with `GetProcessTimes.argtypes` set, as `control.instance` and `usage` prepare it."""
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not kernel32.GetProcessTimes(handle, *(ctypes.byref(item) for item in (created, exited, kernel, user))):
        return None
    return tuple((item.dwHighDateTime << 32) | item.dwLowDateTime for item in (created, kernel, user))  # type: ignore[return-value]
