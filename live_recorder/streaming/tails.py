"""The end of every stream that is being recorded, kept in memory for the previews.

The recorder passes the raw MPEG-TS of a room from the stream reader to ffmpeg. A copy of the last few megabytes of it
is kept here, so the dashboard can cut a short clip and still pictures from it without asking BIGO for anything and
without touching the recording: the MP4 files cannot be read while they are written (their index comes last).
"""
from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass

TAIL_BYTES = 4_000_000  # about half a minute of a 1 Mbit/s stream, minutes of a poorer one
PACKET = 188  # MPEG-TS packet size; every packet starts with SYNC
SYNC = b"\x47"


@dataclass(frozen=True)
class TailSnapshot:
    data: bytes  # starts at a packet boundary


class Tail:
    """The end of one session's stream. Only the thread that records the session writes to it."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._size = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk or not self._limit:  # a limit of 0: nothing uses the end of the stream, so none of it is kept
            return
        with self._lock:
            self._chunks.append(chunk)
            self._size += len(chunk)
            while self._size - len(self._chunks[0]) >= self._limit:  # the oldest chunk is not needed to hold the limit
                self._size -= len(self._chunks.popleft())

    @property
    def size(self) -> int:
        with self._lock:
            return self._size

    def snapshot(self) -> TailSnapshot | None:
        with self._lock:
            chunks = list(self._chunks)
        data = b"".join(chunks)  # outside the lock: the recorder never waits for a copy
        start = _first_packet(data)
        return TailSnapshot(data[start:]) if start is not None else None


def _first_packet(data: bytes) -> int | None:
    """Offset of the first packet of the data: the tail was cut at an arbitrary byte, a clean stream syncs within 188."""
    for offset in range(min(len(data), PACKET)):
        if all(data.startswith(SYNC, offset + step * PACKET) for step in range(3)):
            return offset
    return None


class StreamTails:
    """The ends of the streams that are being recorded, one per room."""

    def __init__(self, limit: int = TAIL_BYTES) -> None:
        self.limit = limit  # bytes kept per session; 0 switches the keeping off (the sessions that begin after that)
        self._lock = threading.Lock()
        self._tails: dict[str, Tail] = {}

    def begin(self, key: str) -> Tail:
        """A new session of the room. Whoever still writes to the previous one writes into a tail nobody reads."""
        tail = Tail(self.limit)
        with self._lock:
            self._tails[key] = tail
        return tail

    def end(self, key: str, tail: Tail) -> None:
        with self._lock:
            if self._tails.get(key) is tail:  # a newer session may have taken the place already
                del self._tails[key]

    def get(self, key: str) -> Tail | None:
        with self._lock:
            return self._tails.get(key)

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._tails)

