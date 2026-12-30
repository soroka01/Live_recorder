"""The sessions that ffmpeg is writing into right now: the recorder, the uploader and the backend share one registry."""
from __future__ import annotations

import os
import threading
from pathlib import Path


class RecordingRegistry:
    """Session folders that ffmpeg is writing into right now; the uploader never touches their newest part."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dirs: set[Path] = set()
        self._retired: dict[Path, int] = {}

    def add(self, session_dir: Path) -> None:
        with self._lock:
            self._dirs.add(session_dir)
            self._retired[session_dir] = 0

    def remove(self, session_dir: Path) -> int:
        """Forget a finished session; returns how many of its parts the uploader delivered and deleted meanwhile."""
        with self._lock:
            self._dirs.discard(session_dir)
            return self._retired.pop(session_dir, 0)

    def part_retired(self, part: Path) -> None:
        """The uploader deleted a delivered part: a running session must still count it as recorded."""
        folder = os.path.normcase(os.path.abspath(part.parent))
        with self._lock:
            for session_dir in self._dirs:
                if os.path.normcase(os.path.abspath(session_dir)) == folder:
                    self._retired[session_dir] = self._retired.get(session_dir, 0) + 1

    def snapshot(self) -> set[Path]:
        with self._lock:
            return set(self._dirs)
