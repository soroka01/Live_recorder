"""The settings that the web page may change: ONE table, and nothing else is ever read from or written to config.json by the page.

A key is `section.name` as in config.json (`disk.min_free_gb`). A key that is not in `SETTING_FIELDS` is refused, however it is
asked for: the secrets (`bot.token`, `telegram.api_hash`…), the places of files (`output_root`, the session and the credentials),
the address the site listens on, the switches that would cut the page's own ground away (`web.enabled`, `bot.enabled`,
`telegram.enabled`) and the chat the recordings go to are not here on purpose (`FORBIDDEN_KEYS` only gives them a clearer refusal).

The bounds of the numbers the loader judges are THE loader's constants (`WORKERS_RANGE`... in `settings.py`): the page never accepts
what the loader would change on its own (it clamps `web.max_previews` to 1–10, it takes the default for a disk value out of range,
it refuses a Telegram section with `workers` above 4). Where the table is stricter than the loader (`MAX_GB`, the Telegram
durations and sizes), the extra bound is written here.
A true/false value must be a real boolean and a number must not be one (`True` is not 1).

The labels, hints, units and group titles of the table are templates (`mark`): the editor shows them with `tr()` when it answers,
in the language of the request.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..i18n import mark, tr
from .settings import (
    MAX_PREVIEWS_RANGE, PARALLEL_PARTS_RANGE, PREVIEW_CLIP_SECONDS_RANGE, PREVIEW_REFRESH_MINUTES_RANGE, WORKERS_RANGE, AppSettings,
)

BYTES_PER_MB = 1024 * 1024

# Kept out of the table for a reason (see the module text); asked for, they get a refusal that says so.
FORBIDDEN_KEYS = frozenset({
    "output_root", "telegram.enabled", "telegram.chat_id", "telegram.api_id", "telegram.api_hash", "telegram.session_path",
    "telegram.credentials_config_path", "telegram.upload_limit_bytes", "bot.token", "bot.owner_id", "bot.enabled",
    "web.enabled", "web.host", "web.port", "web.port_tries",
})

KIND_INT, KIND_FLOAT, KIND_BOOL, KIND_CHOICE = "int", "float", "bool", "choice"
NEEDS_UPLOADS, NEEDS_BOT = "uploads", "bot"  # the part that must be working for the setting to mean anything


class SettingError(ValueError):
    """A value the page sent is not acceptable. `key` is the setting it is about; the text is for the user (in the language of the request)."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


def _read(section: str, attr: str) -> Callable[[AppSettings], Any]:
    return lambda settings: getattr(getattr(settings, section), attr)


def split_key(key: str) -> tuple[str, str]:
    """("disk", "min_free_gb") for `disk.min_free_gb`; ("", "language") for a key of the top level of the file."""
    section, _dot, name = key.rpartition(".")
    return (section, name)


def _note_of(settings: AppSettings, section: str) -> str:
    """What the loader complained about in the part of the file that `section` is (the key names and what became of the feature)."""
    if section == "":
        return settings.language_note
    if section == "bot":
        return " ".join(text for text in (settings.bot.note, settings.bot.warning) if text)
    return getattr(settings, {"telegram": "uploads"}.get(section, section)).note


@dataclass(frozen=True)
class SettingField:
    key: str
    group: str
    label: str  # a template (mark): shown with tr(label)
    hint: str  # the same
    kind: str  # KIND_INT | KIND_FLOAT | KIND_BOOL | KIND_CHOICE
    read: Callable[[AppSettings], Any]  # the value in parsed settings (what the program would run with)
    minimum: float | None = None
    maximum: float | None = None
    min_exclusive: bool = False  # the value must be ABOVE `minimum`, not just at it
    step: float | None = None
    unit: str = ""  # the same
    risky: bool = False  # the page asks before it is switched the dangerous way
    restart: bool = True  # takes effect at the next start (every setting does, for now)
    needs: str = ""  # NEEDS_*: the setting is read-only while that part is not working (its value is not in the settings then)
    options: tuple[tuple[str, str], ...] = ()  # KIND_CHOICE: (the value as written to the file, its name on the page); the names are never translated

    @property
    def section(self) -> str:
        return split_key(self.key)[0]

    @property
    def name(self) -> str:
        return split_key(self.key)[1]

    def note(self, settings: AppSettings) -> str:
        return _note_of(settings, self.section)

    def range_text(self) -> str:
        if self.minimum is not None and self.maximum is not None and not self.min_exclusive:
            return tr("from {low} to {high}", low=f"{self.minimum:g}", high=f"{self.maximum:g}")
        low = ""
        if self.minimum is not None:
            value = f"{self.minimum:g}"
            low = tr("greater than {value}", value=value) if self.min_exclusive else tr("at least {value}", value=value)
        high = "" if self.maximum is None else tr("at most {value}", value=f"{self.maximum:g}")
        return tr("{low} and {high}", low=low, high=high) if low and high else low or high

    def check(self, value: object) -> Any:
        """The value as it is written to the file, or SettingError: the type first (no bool for a number, no number for a
        bool, no text), then finite, then the bounds."""
        if self.kind == KIND_BOOL:
            if not isinstance(value, bool):
                raise SettingError(self.key, tr("“{label}”: must be true or false", label=tr(self.label)))
            return value
        if self.kind == KIND_CHOICE:
            if not isinstance(value, str) or value not in (option for option, _name in self.options):
                raise SettingError(self.key, tr("“{label}”: must be one of the values in the list", label=tr(self.label)))
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingError(self.key, tr("“{label}”: must be a number", label=tr(self.label)))
        if self.kind == KIND_INT and not isinstance(value, int):
            raise SettingError(self.key, tr("“{label}”: must be a whole number", label=tr(self.label)))
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite:
            raise SettingError(self.key, tr("“{label}”: must be an ordinary finite number", label=tr(self.label)))
        below = self.minimum is not None and (value <= self.minimum if self.min_exclusive else value < self.minimum)
        if below or (self.maximum is not None and value > self.maximum):
            raise SettingError(self.key, tr("“{label}”: the value must be {range}", label=tr(self.label), range=self.range_text()))
        return value


GROUP_DISK, GROUP_TELEGRAM, GROUP_WEB, GROUP_OTHER = "disk", "telegram", "web", "other"
SETTING_GROUPS: tuple[tuple[str, str], ...] = (
    (GROUP_DISK, mark("Disk")),
    (GROUP_TELEGRAM, mark("Uploading to Telegram")),
    (GROUP_WEB, mark("Dashboard and previews")),
    (GROUP_OTHER, mark("Other")),
)

MAX_GB = 100_000  # (far above any disk: a typo like 2000000 is refused instead of switching the recording off for good)

SETTING_FIELDS: tuple[SettingField, ...] = (
    # --- disk ---
    SettingField(
        "disk.min_free_gb", GROUP_DISK, mark("Free space reserve"),
        mark("When free space drops below this, recordings in progress are closed and new ones are not started. 0: the guard is off."),
        KIND_FLOAT, _read("disk", "min_free_gb"), minimum=0, maximum=MAX_GB, step=1, unit=mark("GB"),
    ),
    SettingField(
        "disk.resume_margin_gb", GROUP_DISK, mark("Margin to resume"),
        mark("Recording resumes once free space reaches “reserve + margin”. Must be above 0."),
        KIND_FLOAT, _read("disk", "resume_margin_gb"), minimum=0, maximum=MAX_GB, min_exclusive=True, step=1, unit=mark("GB"),
    ),
    SettingField(
        "disk.favorites_only_free_gb", GROUP_DISK, mark("Threshold for favorites only"),
        mark("Early stage: while free space is below this, only favorite rooms are recorded. 0: the stage is off; otherwise it must be above the reserve."),
        KIND_FLOAT, _read("disk", "favorites_only_free_gb"), minimum=0, maximum=MAX_GB, step=1, unit=mark("GB"),
    ),
    # --- Telegram ---
    SettingField(
        "telegram.workers", GROUP_TELEGRAM, mark("Files at once"), mark("How many files are uploaded at the same time (1–4)."),
        KIND_INT, lambda s: s.uploads.workers, minimum=WORKERS_RANGE[0], maximum=WORKERS_RANGE[1], step=1, needs=NEEDS_UPLOADS,
    ),
    SettingField(
        "telegram.parallel_parts", GROUP_TELEGRAM, mark("Parallel chunks per file"), mark("How many chunks of one file are uploaded in parallel (1–32)."),
        KIND_INT, lambda s: s.uploads.parallel_parts, minimum=PARALLEL_PARTS_RANGE[0], maximum=PARALLEL_PARTS_RANGE[1], step=1, needs=NEEDS_UPLOADS,
    ),
    SettingField(
        "telegram.min_duration_seconds", GROUP_TELEGRAM, mark("Minimum duration"), mark("Shorter recordings are not uploaded."),
        KIND_FLOAT, lambda s: s.uploads.min_duration_seconds, minimum=0, maximum=86_400, step=1, unit=mark("s"), needs=NEEDS_UPLOADS,
    ),
    SettingField(
        "telegram.min_file_mb", GROUP_TELEGRAM, mark("Minimum file size"), mark("Files smaller than this are not uploaded."),
        KIND_FLOAT, lambda s: round(s.uploads.min_file_bytes / BYTES_PER_MB, 4), minimum=0, maximum=4_000, step=1, unit=mark("MB"), needs=NEEDS_UPLOADS,
    ),
    SettingField(
        "telegram.max_attempts", GROUP_TELEGRAM, mark("Upload attempts"), mark("How many times to try uploading a file before the upload is considered failed."),
        KIND_INT, lambda s: s.uploads.max_attempts, minimum=1, maximum=100, step=1, needs=NEEDS_UPLOADS,
    ),
    SettingField(
        "telegram.auto_create_topics", GROUP_TELEGRAM, mark("Create topics automatically"), mark("Each room gets its own topic in the group if it has none yet."),
        KIND_BOOL, lambda s: s.uploads.auto_create_topics, needs=NEEDS_UPLOADS,
    ),
    SettingField(
        "telegram.delete_after_upload", GROUP_TELEGRAM, mark("Delete the file after uploading"), mark("The file is deleted from disk right after the delivery is confirmed."),
        KIND_BOOL, lambda s: s.uploads.delete_after_upload, risky=True, needs=NEEDS_UPLOADS,
    ),
    # --- the site and the previews ---
    SettingField(
        "web.max_previews", GROUP_WEB, mark("Live views at once"), mark("How many broadcasts the “All broadcasts” wall shows (1–10)."),
        KIND_INT, _read("web", "max_previews"), minimum=MAX_PREVIEWS_RANGE[0], maximum=MAX_PREVIEWS_RANGE[1], step=1,
    ),
    SettingField(
        "web.preview_clip_seconds", GROUP_WEB, mark("Clip length in a tile"), mark("The looping clip in a room's tile. 0: pictures only (0–30)."),
        KIND_INT, _read("web", "preview_clip_seconds"), minimum=PREVIEW_CLIP_SECONDS_RANGE[0], maximum=PREVIEW_CLIP_SECONDS_RANGE[1], step=1, unit=mark("s"),
    ),
    SettingField(
        "web.preview_refresh_minutes", GROUP_WEB, mark("Preview refresh"), mark("How often the clip and the pictures of a room on air are refreshed (1–30)."),
        KIND_FLOAT, _read("web", "preview_refresh_minutes"), minimum=PREVIEW_REFRESH_MINUTES_RANGE[0], maximum=PREVIEW_REFRESH_MINUTES_RANGE[1], step=1, unit=mark("min"),
    ),
    SettingField(
        "web.open_browser", GROUP_WEB, mark("Open the dashboard at start"), mark("The page opens in the browser automatically when the program starts."),
        KIND_BOOL, _read("web", "open_browser"),
    ),
    # --- the rest ---
    SettingField(
        "language", GROUP_OTHER, "Language / Язык", "Interface language of the console, the site and the bot / Язык интерфейса консоли, сайта и бота.",  # i18n: keep
        KIND_CHOICE, lambda s: s.language, options=(("en", "English"), ("ru", "Русский")),  # i18n: keep
    ),
    SettingField(
        "auth.chrome_cookies", GROUP_OTHER, mark("Bigo sign-in from Chrome"),
        mark(
            "Reads Chrome cookies for the Bigo domains only (bigo.tv, bigolive.tv, bigo.sg) and only into memory, to see the rooms "
            "that Bigo shows only to signed-in users (needLogin). Ordinary public broadcasts do not need it. Chrome must be closed "
            "while the cookies are read."
        ),
        KIND_BOOL, _read("auth", "chrome_cookies"),
    ),
    SettingField(
        "bot.notify", GROUP_OTHER, mark("Bot notifications"),
        mark("The initial value. If notifications were toggled in the bot itself, the choice made there applies."),
        KIND_BOOL, _read("bot", "notify"), needs=NEEDS_BOT,
    ),
    SettingField(
        "tango.enabled", GROUP_OTHER, mark("Tango site"), mark("Turns the checking and recording of Tango rooms off entirely; the rooms stay in the list."),
        KIND_BOOL, _read("tango", "enabled"), risky=True,
    ),
)
