"""The uploader's queue of files that wait for a worker: first come first served, unless the files carry a rank."""
from __future__ import annotations

import asyncio
import heapq
import itertools
from collections.abc import Mapping


class RankedQueue(asyncio.Queue):
    """An asyncio queue that hands out the lowest rank first and, inside a rank, the one that was put first.

    `put_nowait(item, rank)`; without a rank every item has rank 0, so the queue is a plain FIFO. `reorder` gives the
    items that are still waiting new ranks (the ranking of the rooms changes while files wait). Everything runs on the
    loop that owns the queue; nothing here awaits.
    """

    def _init(self, maxsize: int) -> None:
        self._queue: list[tuple[int, int, str]] = []
        self._order = itertools.count()
        self._next_rank = 0

    def _put(self, item: str) -> None:
        heapq.heappush(self._queue, (self._next_rank, next(self._order), item))

    def _get(self) -> str:
        return heapq.heappop(self._queue)[2]

    def put_nowait(self, item: str, rank: int = 0) -> None:  # type: ignore[override]
        self._next_rank = rank  # one thread, and _put runs inside this call
        super().put_nowait(item)

    def reorder(self, ranks: Mapping[str, int]) -> None:
        """Re-rank the waiting items: an item without an entry goes behind the ranked ones. Items keep their order of
        arrival inside a rank, and the count of unfinished tasks is not touched."""
        behind = len(ranks)
        self._queue = [(ranks.get(item, behind), order, item) for _, order, item in self._queue]
        heapq.heapify(self._queue)
