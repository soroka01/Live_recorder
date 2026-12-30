"""Reading the end of the program's log file for the dashboard."""
from __future__ import annotations

import re
from pathlib import Path

LOG_TAIL_BYTES = 400_000
MAX_LOG_LINES = 1000
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LOG_RECORD = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ \| (\w+)")


class LogReader:
    def __init__(self, path: Path) -> None:
        self.path = path

    def tail(self, lines: int, level: str = "", query: str = "") -> list[str]:
        """The last records of the log (a record is a line with its continuation, such as a traceback), from `level` up
        and containing `query` (any case)."""
        lines = max(1, min(MAX_LOG_LINES, lines))
        try:
            with self.path.open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - LOG_TAIL_BYTES))
                data = handle.read()
        except OSError:
            return []
        records: list[list[str]] = []  # [level, text]; what comes before the first record is the end of one we cannot see
        for line in data.decode("utf-8", errors="replace").splitlines():
            match = _LOG_RECORD.match(line)
            if match:
                records.append([match.group(1).upper(), line])
            elif records:
                records[-1][1] += "\n" + line
        wanted = LOG_LEVELS[LOG_LEVELS.index(level.upper()):] if level.upper() in LOG_LEVELS else LOG_LEVELS
        needle = query.strip().casefold()
        found = [text for kind, text in records if (kind in wanted or kind not in LOG_LEVELS) and (not needle or needle in text.casefold())]
        return found[-lines:]
