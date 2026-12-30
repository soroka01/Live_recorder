"""Putting a file in place whole: written to a temporary file beside it, then ONE replace, so the file is the old one or the new
one, never half of one. Every small state file of the program (the room list, the pause switch, the activity record, the pid
file, the control requests, config.json) goes through `write_atomic`.

Windows refuses to replace a file that somebody has open for a moment (an editor, a script polling it): `attempts` tries the
replace again after `pause` seconds, and only a refusal that lasts raises `FileBusyError`. The temporary file does not stay
when anything fails. `fsync` is opt-in: it costs a disk flush, which only a file that must survive a power cut is worth
(config.json), not the ones written every few seconds or on the interface thread.
"""
from __future__ import annotations

import contextlib
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path


class FileBusyError(PermissionError):
    """The replace was refused (`PermissionError`) on every try: another program holds the file open."""


def write_atomic(
    path: Path,
    data: str | bytes,
    *,
    temp_suffix: str = ".tmp",
    unique: bool = False,
    fsync: bool = False,
    attempts: int = 1,
    pause: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Write `data` (a text is written as UTF-8 the way `Path.write_text` does, bytes as they are) to `path` atomically; the folder
    is made when it is not there. The temporary file is `path.with_suffix(temp_suffix)`, or with `unique` a file of its own beside
    `path` (`<name>.<random>.tmp`: two writers never share it). `before_replace` runs after the data is written and before the
    replace; whatever it raises, nothing is replaced. Raises OSError (`FileBusyError` when the replace stayed refused)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    binary = isinstance(data, bytes)
    if unique:
        descriptor, name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
        temp = Path(name)
        handle = os.fdopen(descriptor, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8"}))
    else:
        temp = path.with_suffix(temp_suffix)
        handle = open(temp, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8"}))
    try:
        with handle:
            handle.write(data)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        if before_replace is not None:
            before_replace()
        _replace(temp, path, attempts, pause, sleep)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def _replace(temp: Path, path: Path, attempts: int, pause: float, sleep: Callable[[float], None]) -> None:
    attempts = max(1, attempts)
    for attempt in range(attempts):
        try:
            temp.replace(path)
            return
        except PermissionError as exc:
            if attempt + 1 == attempts:
                raise FileBusyError(*exc.args) from exc
            sleep(pause)
