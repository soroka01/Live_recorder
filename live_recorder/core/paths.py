"""Where everything lives: the folders and files of one installation of the recorder.

One `AppPaths` is made at start-up and handed to whoever needs a path; nothing else decides where a file goes. The
recordings folder is the only place that can be moved, with `"output_root"` in config.json (a relative path is taken from
the folder with main.py); the rest hangs off the folder that holds the `live_recorder` package.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # core imports nothing else of live_recorder at run time
    from ..rooms import Room

DEFAULT_OUTPUT_DIR = Path("recordings")  # the recordings folder when config.json does not name one: next to main.py
INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))})


def is_reserved_name(value: str) -> bool:
    """A name Windows keeps for a device (`nul`, `con`, `com1`…), with or without an extension."""
    return value.strip().split(".")[0].rstrip().lower() in RESERVED_NAMES


def safe_name(value: str) -> str:
    """`value` as a file or folder name on Windows."""
    value = INVALID_FILENAME_RE.sub("_", value).strip().rstrip(".")
    if is_reserved_name(value):
        value = f"_{value}"  # `nul` would be the null device, not a folder
    return value or "room"


@dataclass(frozen=True)
class AppPaths:
    root: Path  # the folder with main.py, rooms.json and config.json
    output_root: Path = DEFAULT_OUTPUT_DIR  # where the recordings go (a relative path is taken from `root`)

    def __post_init__(self) -> None:
        object.__setattr__(self, "output_root", self.root / self.output_root)  # an absolute path stays as it is

    @classmethod
    def at(cls, root: Path | None = None) -> AppPaths:
        """The paths of the installation in `root` (by default: the folder above the `live_recorder` package) without reading
        config.json: the recordings folder is the default one (`recordings` in `root`). For whoever needs only the files under `root` (the command
        line that stops a running recorder), which do not depend on where the recordings go."""
        return cls(root if root is not None else Path(__file__).resolve().parent.parent.parent)

    @classmethod
    def locate(cls, root: Path | None = None) -> AppPaths:
        """`at(root)` plus the recordings folder from config.json. ValueError when config.json names an unusable one."""
        root = cls.at(root).root
        return cls(root, _configured_output_root(root / "config.json") or DEFAULT_OUTPUT_DIR)

    # --- the recordings ---------------------------------------------------------------------------------------
    def room_dir(self, room: Room) -> Path:
        """The folder with the recordings of one room."""
        return self.output_root / safe_name(room.folder_name)

    # --- the files next to main.py ------------------------------------------------------------------------
    @property
    def rooms_file(self) -> Path:
        return self.root / "rooms.json"

    @property
    def settings_file(self) -> Path:
        return self.root / "config.json"

    # --- data/: what the program keeps between runs ------------------------------------------------------------
    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def journal_file(self) -> Path:
        return self.data_dir / "uploads.sqlite3"

    @property
    def activity_file(self) -> Path:
        return self.data_dir / "activity.json"  # when each room was last on air (the order of the rooms)

    @property
    def preview_dir(self) -> Path:
        return self.data_dir / "previews"  # clips and pictures cut from the streams, for the web dashboard

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def bot_state_file(self) -> Path:
        return self.data_dir / "bot.json"

    @property
    def pause_file(self) -> Path:
        return self.data_dir / "recording_pause.json"  # whether recording is paused by hand (it survives a restart)

    # --- data/: the files of the exit protocol (stop.bat and restart.bat talk to the program through them) --------
    @property
    def pid_file(self) -> Path:
        return self.data_dir / "live.pid"

    @property
    def request_file(self) -> Path:
        return self.data_dir / "control.request"

    @property
    def intent_file(self) -> Path:
        return self.data_dir / "exit.intent"

    @property
    def shutdown_status_file(self) -> Path:
        return self.data_dir / "shutdown.json"  # what the stopping program is doing now (stop.bat reads it)

    # --- logs/ ------------------------------------------------------------------------------------------------
    @property
    def log_dir(self) -> Path:
        return self.root / "logs"

    @property
    def log_file(self) -> Path:
        return self.log_dir / "live_recorder.log"

    @property
    def fault_log_file(self) -> Path:
        return self.log_dir / "faulthandler.log"


def _configured_output_root(settings_file: Path) -> Path | None:
    """`"output_root"` of config.json, or None when it is not there (or the file cannot be read: that is reported later,
    by the settings that parse the whole file). A value that is there but is not a path is an error, not a reason to put the
    recordings on another disk: ValueError with the text for the user."""
    try:
        document = json.loads(settings_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or "output_root" not in document:
        return None
    value = document["output_root"]
    if not isinstance(value, str) or not value.strip():
        from ..i18n import tr  # (here, not at the top: importing the paths pulls in nothing else of the program)

        raise ValueError(
            tr(
                'In {file} the "output_root" setting must be a non-empty string with the path to the recordings folder '
                "(now: {value}). Fix it or delete this line: the recordings will then go to the {folder} folder next to main.py.",
                file=settings_file.name, value=json.dumps(value, ensure_ascii=False)[:60], folder=DEFAULT_OUTPUT_DIR,
            )
        )
    return Path(value.strip())  # a relative one is joined to the root by AppPaths
