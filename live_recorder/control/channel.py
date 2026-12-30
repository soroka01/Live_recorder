"""What the running program and the command line say to each other: requests (stop / restart) and the shutdown status."""
from __future__ import annotations

import contextlib
import json
import time

from ..core.atomic import write_atomic
from ..core.paths import AppPaths
from ..i18n import tr
from .timing import ControlTiming

RESTART_EXIT_CODE = 75  # the dashboard exits with it for a restart; start.bat then runs it again in the same window


class ControlChannel:
    """control.request and exit.intent (the command line writes them, the dashboard takes the request) and shutdown.json."""

    def __init__(self, paths: AppPaths, timing: ControlTiming = ControlTiming()) -> None:
        self.paths = paths
        self.timing = timing

    def send_request(self, kind: str) -> None:
        if kind not in ("stop", "restart"):
            raise ValueError(kind)
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        self.paths.intent_file.write_text(kind, encoding="utf-8")  # first: the process may be gone before it reads the request
        write_atomic(  # the dashboard may have the file open at this very moment: the replace is tried again
            self.paths.request_file, kind, attempts=self.timing.replace_attempts, pause=self.timing.replace_pause, sleep=time.sleep
        )

    def request_pending(self) -> bool:
        return self.paths.request_file.exists()

    def take_request(self) -> str | None:
        """Called by the running dashboard: "stop", "restart" or None. A request is consumed once."""
        try:
            text = self.paths.request_file.read_text(encoding="utf-8").strip().lower()
        except OSError:
            return None
        with contextlib.suppress(OSError):
            self.paths.request_file.unlink(missing_ok=True)
        return text if text in ("stop", "restart") else None

    def write_status(self, info: dict) -> None:
        """What the stopping program is doing now (stop.bat shows it). Best effort: never raises."""
        with contextlib.suppress(OSError):
            write_atomic(self.paths.shutdown_status_file, json.dumps(info, ensure_ascii=False))

    def read_status(self) -> dict:
        try:
            data = json.loads(self.paths.shutdown_status_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def describe_status(status: dict) -> str:
        """One line for the stop.bat window: what is being waited for."""
        parts = []
        if status.get("rooms_left"):
            parts.append(tr("closing recordings: {left} of {total} left", left=status["rooms_left"], total=status.get("rooms_total", "?")))
        if status.get("transfers"):
            percent = round(float(status.get("fraction", 0.0)) * 100)
            parts.append(tr("waiting for uploads: {count} file(s), {name} {percent}%", count=status["transfers"], name=status.get("name", ""), percent=percent))
        if status.get("phase") == "closing":
            parts.append(tr("closing the connection to Telegram"))
        text = " · ".join(parts)
        return text[:1].upper() + text[1:]
