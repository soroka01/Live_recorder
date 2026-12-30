"""Parts that took much longer to record than their length: the scanner notes them here, the state reads the counts.

Memory only: the counts start from nothing when the program starts (the journal's schema does not change for this)."""
from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable


class SlowParts:
    """When each room last had a "slow" part, over a window (24 hours by default of the timing the scanner reads)."""

    def __init__(self, get_window: Callable[[], float], clock: Callable[[], float] = time.time) -> None:
        self._get_window = get_window  # read whenever it is needed, like the rest of the timing
        self._clock = clock
        self._lock = threading.Lock()
        self._noted: dict[str, deque[float]] = {}  # room key -> when its slow parts were closed, oldest first

    def note(self, room_key: str, closed_at: float) -> None:
        with self._lock:
            self._noted.setdefault(room_key, deque()).append(closed_at)
            self._trim(room_key)

    def counts(self) -> dict[str, int]:
        """Per room that had slow parts within the window: how many (rooms without any are absent)."""
        with self._lock:
            for room_key in list(self._noted):
                self._trim(room_key)
            return {room_key: len(stamps) for room_key, stamps in self._noted.items()}

    def _trim(self, room_key: str) -> None:
        """Under the lock: drop what is older than the window; a room with nothing left is dropped itself."""
        stamps = self._noted[room_key]
        horizon = self._clock() - self._get_window()
        while stamps and stamps[0] < horizon:
            stamps.popleft()
        if not stamps:
            del self._noted[room_key]
