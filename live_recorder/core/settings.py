"""What config.json says, as typed settings: one file read, one object per part of the program.

Each part falls back on its own: a broken `bot` section switches the bot off and says why, it never touches the site or
the uploads, and nothing in the file can stop the recording itself. A true/false setting must be a real `true` or `false`:
anything else ("false" in quotes, 0, null) switches that feature OFF and says which key it was, never on. (A slip in
`bot.notify` switches only the notifications off, the bot itself stays.) What was said is in `AppSettings.notes()`.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..i18n import DEFAULT_LANGUAGE, joined, mark, normalize_language, tr
from .errors import message_of

DEFAULT_PORT = 8765
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")  # the server is IPv4: "::1" could never be bound
BOT_API_BASE = "https://api.telegram.org"
BOT_TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")
MAX_UPLOAD_LIMIT_BYTES = 4_194_304_000
GB = 10**9

# The limits of the numbers the loader judges. The settings window (settings_schema.py) takes them from here: the page never
# accepts what the loader would change on its own. A range is (lowest, highest), both allowed.
PORT_RANGE = (1024, 65535)
PORT_TRIES_RANGE = (1, 50)
WORKERS_RANGE = (1, 4)
PARALLEL_PARTS_RANGE = (1, 32)
MAX_PREVIEWS_RANGE = (1, 10)  # clamped
PREVIEW_CLIP_SECONDS_RANGE = (0, 30)  # clamped
PREVIEW_REFRESH_MINUTES_RANGE = (1.0, 30.0)  # clamped


@dataclass(frozen=True)
class AuthSettings:
    chrome_cookies: bool = False  # off unless asked for: sign in to BIGO with the cookies of the local Chrome profile
    note: str = ""


@dataclass(frozen=True)
class UploadSettings:
    enabled: bool = False
    chat_id: int = 0  # the forum supergroup that receives the recordings; required in config.json
    telegram: dict[str, Any] = field(default_factory=dict, repr=False)  # the raw section (api_hash!): read separately, never printed
    upload_limit_bytes: int = 2_000_000_000
    min_file_bytes: int = 2 * 1024 * 1024
    min_duration_seconds: float = 60.0
    workers: int = 1
    parallel_parts: int = 8
    auto_create_topics: bool = True
    max_attempts: int = 5
    reconcile_max_checks: int = 3
    reconcile_window_hours: float = 24.0
    # Permanently delete a recording from the disk (not to the Recycle Bin) once Telegram has confirmed it.
    delete_after_upload: bool = False
    note: str = ""


@dataclass(frozen=True)
class WebSettings:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    port_tries: int = 10  # if the port is taken, the next ones are tried
    open_browser: bool = False
    max_previews: int = 8  # live views at once: the "all streams" wall shows this many
    preview_clip_seconds: int = 8  # length of the looping clip in a room's tile; 0: pictures only
    preview_refresh_minutes: float = 3.0  # how often the clip and the pictures of a room on air are renewed
    note: str = ""


@dataclass(frozen=True)
class BotSettings:
    enabled: bool = False
    token: str = field(default="", repr=False)  # a secret: never shown in repr, logs or messages
    owner_id: int = 0
    notify: bool = True
    note: str = ""  # why the bot is off
    api_base: str = BOT_API_BASE
    warning: str = ""  # something wrong in a setting while the bot itself works (bot.notify): the key and what happened


@dataclass(frozen=True)
class DiskSettings:
    """The disk guard: recordings are closed and held when the free space on the recordings' drive falls below
    `min_free_gb`, and resume when it is back above `min_free_gb + resume_margin_gb`. An earlier, milder stage can be added:
    below `favorites_only_free_gb` only the favorite rooms are recorded (the others wait), and everybody resumes when the
    space is back above `favorites_only_free_gb + resume_margin_gb`. Decimal gigabytes (10**9), like every size the program shows."""

    min_free_gb: float = 20.0  # 0 switches the guard off
    resume_margin_gb: float = 10.0
    favorites_only_free_gb: float = 0.0  # 0 switches the "favorites only" stage off; otherwise it must be above min_free_gb
    note: str = ""  # what was wrong in the section (the defaults were taken for it)

    @property
    def enabled(self) -> bool:
        return self.min_free_gb > 0

    @property
    def reserve_bytes(self) -> int:
        return int(self.min_free_gb * GB)

    @property
    def resume_bytes(self) -> int:
        return int((self.min_free_gb + self.resume_margin_gb) * GB)

    @property
    def favorites_only_enabled(self) -> bool:
        """The early stage works only on top of the guard and only with a level above the reserve (a level at or below it would
        never be reached before the reserve stops everything)."""
        return self.enabled and self.favorites_only_free_gb > self.min_free_gb

    @property
    def favorites_only_bytes(self) -> int:
        return int(self.favorites_only_free_gb * GB)

    @property
    def favorites_only_resume_bytes(self) -> int:
        return int((self.favorites_only_free_gb + self.resume_margin_gb) * GB)


@dataclass(frozen=True)
class TangoSettings:
    """The kill switch of the second site: with `enabled` false the Tango rooms stay in the list and are not looked at."""

    enabled: bool = True
    note: str = ""


@dataclass(frozen=True)
class AppSettings:
    auth: AuthSettings = field(default_factory=AuthSettings)
    uploads: UploadSettings = field(default_factory=UploadSettings)
    web: WebSettings = field(default_factory=WebSettings)
    bot: BotSettings = field(default_factory=BotSettings)
    disk: DiskSettings = field(default_factory=DiskSettings)
    tango: TangoSettings = field(default_factory=TangoSettings)
    language: str = DEFAULT_LANGUAGE  # the language of the console, the site and the bot: "en" or "ru" (config.json `language`)
    language_note: str = ""  # what was wrong with it (English was taken)

    @classmethod
    def load(cls, path: Path) -> AppSettings:
        """config.json -> settings. A missing or broken file switches uploads and the bot off; the site stays on."""
        document, problem = _read_document(path)
        return cls.from_document(document, path.name, problem, missing=not path.exists())

    @classmethod
    def from_document(cls, document: dict[str, Any], name: str = "config.json", problem: str = "", *, missing: bool = False) -> AppSettings:
        """The settings that a file with this content gives (what `load` does after reading). `problem` is why the file could not
        be used (then `document` is empty), `missing` that there is no file: both switch the uploads and the bot off."""
        language, language_note = _language(document, name, problem)
        return cls(
            auth=_auth(document, name),
            uploads=_uploads(document, name, problem, missing=missing),
            web=_web(document, name, problem),
            bot=_bot(document, name, problem),
            disk=_disk(document, name, problem),
            tango=_tango(document, name, problem),
            language=language,
            language_note=language_note,
        )

    def notes(self) -> list[str]:
        """Everything the settings complain about, for the log and the screen: the key names and what became of the feature,
        never a value of a secret. Empty when config.json is in order. Each note is a `Msg` (the log shows it in English)."""
        notes = (self.auth.note, self.uploads.note, self.web.note, self.bot.note, self.bot.warning, self.disk.note, self.tango.note, self.language_note)
        return [text for text in notes if text]


def _labelled(head: object, tail: object) -> str:
    """"head: tail", kept as a text that can be shown again in another language (the pieces may be `Msg` themselves)."""
    return tr("{head}: {tail}", head=head, tail=tail)


def _read_document(path: Path) -> tuple[dict[str, Any], str]:
    """(the file as a dict, why it cannot be used). A file that is not there is not a problem: it is just empty."""
    if not path.exists():
        return {}, ""
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(document, dict):
            raise ValueError(tr("the file must contain an object"))
        return document, ""
    except (OSError, ValueError) as exc:
        return {}, _labelled(path.name, message_of(exc))


def _switch(section: dict[str, Any], key: str, default: bool, label: str) -> tuple[bool, str]:
    """(a true/false setting, the complaint). Anything but a real boolean is OFF, and the complaint names the key."""
    value = section.get(key, default)
    if isinstance(value, bool):
        return value, ""
    return False, tr("{label} must be true or false (without quotes): this feature is off", label=label)


def _auth(document: dict[str, Any], name: str) -> AuthSettings:
    section = document.get("auth")
    if not isinstance(section, dict):
        return AuthSettings()
    chrome_cookies, complaint = _switch(section, "chrome_cookies", AuthSettings.chrome_cookies, "auth.chrome_cookies")
    return AuthSettings(chrome_cookies=chrome_cookies, note=_labelled(name, complaint) if complaint else "")


# --- uploads ---------------------------------------------------------------------------------------------------


def _flag(value: object, label: str = "delete_after_upload") -> bool:
    """A switch must be a real boolean ("false" or "no" in quotes must not count as on): a section with another value is refused."""
    if isinstance(value, bool):
        return value
    raise ValueError(tr("{label} must be true or false (without quotes)", label=label))


def _at_least(value: float, minimum: float, label: str, *, strict: bool = False) -> float:
    if not math.isfinite(value) or (value <= minimum if strict else value < minimum):
        if strict:
            raise ValueError(tr("{label} must be greater than {minimum}", label=label, minimum=f"{minimum:g}"))
        raise ValueError(tr("{label} must be at least {minimum}", label=label, minimum=f"{minimum:g}"))
    return value


def _converted(convert: Callable[[Any], Any], value: Any, label: str) -> Any:
    """`convert(value)`; a number too large to convert (`1e999`, `Infinity`, a 400-digit integer) is a complaint that names the key, not a crash."""
    try:
        return convert(value)
    except OverflowError:
        raise ValueError(tr("{label} must be a finite number", label=label)) from None


def _uploads(document: dict[str, Any], name: str, problem: str, *, missing: bool) -> UploadSettings:
    if missing:
        return UploadSettings(enabled=False, note=tr("{name} not found", name=name))
    if problem:
        return UploadSettings(enabled=False, note=problem)
    try:
        telegram = document.get("telegram")
        if telegram is None:
            return UploadSettings(enabled=False, note=tr("no telegram section in {name}", name=name))
        if not isinstance(telegram, dict):
            raise ValueError(tr("the telegram section must be an object"))
        defaults = UploadSettings()
        enabled = _flag(telegram.get("enabled", True), "telegram.enabled")  # a section that is there means on
        chat_id = _converted(int, telegram.get("chat_id") or 0, "telegram.chat_id")
        if enabled and chat_id == 0:  # missing, empty or 0
            raise ValueError(tr("chat_id of the Telegram group is not set (a number like -100…)"))
        limit = _converted(int, telegram.get("upload_limit_bytes", defaults.upload_limit_bytes), "upload_limit_bytes")
        workers = _converted(int, telegram.get("workers", defaults.workers), "workers")
        parts = _converted(int, telegram.get("parallel_parts", defaults.parallel_parts), "parallel_parts")
        if not 0 < limit <= MAX_UPLOAD_LIMIT_BYTES:
            raise ValueError(tr("upload_limit_bytes must be from 1 to {limit}", limit=MAX_UPLOAD_LIMIT_BYTES))
        if not WORKERS_RANGE[0] <= workers <= WORKERS_RANGE[1] or not PARALLEL_PARTS_RANGE[0] <= parts <= PARALLEL_PARTS_RANGE[1]:
            raise ValueError(
                tr(
                    "workers: {workers_low}–{workers_high}, parallel_parts: {parts_low}–{parts_high}",
                    workers_low=WORKERS_RANGE[0], workers_high=WORKERS_RANGE[1], parts_low=PARALLEL_PARTS_RANGE[0], parts_high=PARALLEL_PARTS_RANGE[1],
                )
            )
        min_file_mb = _at_least(
            _converted(float, telegram.get("min_file_mb", defaults.min_file_bytes / (1024 * 1024)), "min_file_mb"), 0, "min_file_mb"
        )
        min_duration = _at_least(
            _converted(float, telegram.get("min_duration_seconds", defaults.min_duration_seconds), "min_duration_seconds"), 0, "min_duration_seconds"
        )
        max_attempts = _converted(int, telegram.get("max_attempts", defaults.max_attempts), "max_attempts")
        reconcile_checks = _converted(int, telegram.get("reconcile_max_checks", defaults.reconcile_max_checks), "reconcile_max_checks")
        reconcile_hours = _converted(float, telegram.get("reconcile_window_hours", defaults.reconcile_window_hours), "reconcile_window_hours")
        _at_least(max_attempts, 1, "max_attempts")
        _at_least(reconcile_checks, 1, "reconcile_max_checks")
        _at_least(reconcile_hours, 0, "reconcile_window_hours", strict=True)
        return UploadSettings(
            enabled=enabled,
            chat_id=chat_id,
            telegram=telegram,
            upload_limit_bytes=limit,
            min_file_bytes=_converted(int, min_file_mb * 1024 * 1024, "min_file_mb"),
            min_duration_seconds=min_duration,
            workers=workers,
            parallel_parts=parts,
            auto_create_topics=_flag(telegram.get("auto_create_topics", defaults.auto_create_topics), "telegram.auto_create_topics"),
            max_attempts=max_attempts,
            reconcile_max_checks=reconcile_checks,
            reconcile_window_hours=reconcile_hours,
            delete_after_upload=_flag(telegram.get("delete_after_upload", defaults.delete_after_upload)),
        )
    except (ValueError, TypeError, OverflowError) as exc:
        return UploadSettings(enabled=False, note=_labelled(name, message_of(exc)))


# --- web -------------------------------------------------------------------------------------------------------


def _web_number(raw: dict[str, Any], key: str, default: Any, convert: Callable[[Any], Any], name: str, notes: list[str]) -> Any:
    """One number of the web section. Each key falls back on its own: a value that cannot be a number (text, `1e999`, a 400-digit
    integer) is replaced by the default of THAT key, and the note names it; the rest of the section (`enabled` above all) is kept."""
    try:
        return convert(raw.get(key, default))
    except (ValueError, TypeError, OverflowError):
        notes.append(_labelled(name, tr("web.{key} must be a number: {default} is used", key=key, default=default)))
        return default


def _web_port(raw: dict[str, Any], defaults: WebSettings, name: str, notes: list[str]) -> int:
    port = _web_number(raw, "port", defaults.port, int, name, notes)
    if PORT_RANGE[0] <= port <= PORT_RANGE[1]:
        return port
    notes.append(
        _labelled(name, tr("web.port must be from {low} to {high}: {default} is used", low=PORT_RANGE[0], high=PORT_RANGE[1], default=defaults.port))
    )
    return defaults.port


def _clamped(value: Any, bounds: tuple[Any, Any]) -> Any:
    return max(bounds[0], min(bounds[1], value))


def _web(document: dict[str, Any], name: str, problem: str) -> WebSettings:
    if problem:
        return WebSettings(note=problem)
    try:
        raw = document.get("web", {})
        if not isinstance(raw, dict):
            raise ValueError(tr("the web section must be an object"))
        defaults = WebSettings()
        enabled, enabled_complaint = _switch(raw, "enabled", defaults.enabled, "web.enabled")
        open_browser, browser_complaint = _switch(raw, "open_browser", defaults.open_browser, "web.open_browser")
        notes = [_labelled(name, text) for text in (enabled_complaint, browser_complaint) if text]
        port = _web_port(raw, defaults, name, notes)
        host = str(raw.get("host", defaults.host)).strip().lower()
        if host not in LOOPBACK_HOSTS:
            notes.append(tr("address {host} is not supported: the dashboard is available on this PC only ({default})", host=host, default=defaults.host))
            host = defaults.host
        return WebSettings(
            enabled=enabled,
            host=host,
            port=port,
            port_tries=_clamped(_web_number(raw, "port_tries", defaults.port_tries, int, name, notes), PORT_TRIES_RANGE),
            open_browser=open_browser,
            max_previews=_clamped(_web_number(raw, "max_previews", defaults.max_previews, int, name, notes), MAX_PREVIEWS_RANGE),
            preview_clip_seconds=_clamped(
                _web_number(raw, "preview_clip_seconds", defaults.preview_clip_seconds, int, name, notes), PREVIEW_CLIP_SECONDS_RANGE
            ),
            preview_refresh_minutes=_clamped(
                _web_number(raw, "preview_refresh_minutes", defaults.preview_refresh_minutes, float, name, notes), PREVIEW_REFRESH_MINUTES_RANGE
            ),
            note=joined(*notes, sep="; ") if notes else "",
        )
    except (ValueError, TypeError, OverflowError) as exc:
        return WebSettings(note=_labelled(name, message_of(exc)))


# --- bot -------------------------------------------------------------------------------------------------------


def _bot(document: dict[str, Any], name: str, problem: str) -> BotSettings:
    if problem:
        return BotSettings(note=problem)
    try:
        raw = document.get("bot")
        if raw is None:
            return BotSettings()
        if not isinstance(raw, dict):
            raise ValueError(tr("the bot section must be an object"))
        if not _flag(raw.get("enabled", True), "bot.enabled"):  # a section that is there means on
            return BotSettings()
        token = str(raw.get("token", "")).strip()
        if not token or token.startswith("PUT_"):
            return BotSettings(note=tr("the bot token is not set"))
        if not BOT_TOKEN_RE.match(token):
            raise ValueError(tr("the bot token looks wrong (expected something like 123456789:AA…)"))
        owner = raw.get("owner_id")
        if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
            raise ValueError(tr("owner_id must be a number: the Telegram ID of the owner"))
        notify, complaint = _switch(raw, "notify", BotSettings.notify, "bot.notify")  # a slip here only silences the notifications
        return BotSettings(enabled=True, token=token, owner_id=owner, notify=notify, warning=_labelled(name, complaint) if complaint else "")
    except (ValueError, TypeError, OverflowError) as exc:
        return BotSettings(note=_labelled(name, message_of(exc)))

# --- disk ------------------------------------------------------------------------------------------------------


def _disk_number(raw: dict[str, Any], key: str, default: float, minimum: float, *, strict: bool, taken: str = "") -> tuple[float, str]:
    """(a number of gigabytes, the complaint). Unlike a switch, a slip here must not remove the protection: anything that is not
    a finite number in range (a string, true, null, NaN, a negative) is complaint-worthy and the DEFAULT is taken
    (`taken` says what became of it when "taken <default>" is not the whole story)."""
    value = raw.get(key, default)
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(tr("disk.{key} must be a number (gigabytes, without quotes)", key=key))
        try:
            number = float(value)
        except OverflowError:  # an integer of hundreds of digits: no float holds it, and it is no ordinary amount of gigabytes
            number = math.inf
        return float(_at_least(number, minimum, f"disk.{key}", strict=strict)), ""
    except ValueError as exc:
        return default, _labelled(message_of(exc), taken or tr("using {default}", default=f"{default:g}"))


FAVORITES_STAGE_OFF = mark("the “favorites only” stage is off")  # a template: shown with tr(FAVORITES_STAGE_OFF)


def _favorites_only_level(raw: dict[str, Any], minimum: float, defaults: DiskSettings) -> tuple[float, str]:
    """(the level of the "favorites only" stage, the complaint). A bad value switches only this stage off, never the guard:
    it must be 0 or a number strictly above the reserve (`minimum`), and the reserve itself must be on."""
    level, complaint = _disk_number(raw, "favorites_only_free_gb", defaults.favorites_only_free_gb, 0, strict=False, taken=tr(FAVORITES_STAGE_OFF))
    if complaint or level == 0:
        return 0.0, complaint
    if minimum <= 0:
        return 0.0, tr(
            "disk.favorites_only_free_gb works only while the guard is on (disk.min_free_gb above 0): {off}", off=tr(FAVORITES_STAGE_OFF)
        )
    if level <= minimum:
        return 0.0, tr(
            "disk.favorites_only_free_gb ({level}) must be above disk.min_free_gb ({minimum}): {off}",
            level=f"{level:g}", minimum=f"{minimum:g}", off=tr(FAVORITES_STAGE_OFF),
        )
    return level, ""


def _disk(document: dict[str, Any], name: str, problem: str) -> DiskSettings:
    if problem:
        return DiskSettings()  # (the unreadable file is already told by the other sections)
    raw = document.get("disk")
    if raw is None:
        return DiskSettings()
    if not isinstance(raw, dict):
        return DiskSettings(note=_labelled(name, tr("the disk section must be an object: the defaults are used (the disk guard is on)")))
    defaults = DiskSettings()
    minimum, minimum_complaint = _disk_number(raw, "min_free_gb", defaults.min_free_gb, 0, strict=False)
    margin, margin_complaint = _disk_number(raw, "resume_margin_gb", defaults.resume_margin_gb, 0, strict=True)
    favorites_only, favorites_complaint = _favorites_only_level(raw, minimum, defaults)
    notes = [text for text in (minimum_complaint, margin_complaint, favorites_complaint) if text]
    return DiskSettings(minimum, margin, favorites_only, note=_labelled(name, joined(*notes, sep="; ")) if notes else "")


# --- language --------------------------------------------------------------------------------------------------


def _language(document: dict[str, Any], name: str, problem: str) -> tuple[str, str]:
    """(the language, the complaint). Only "en" and "ru" (any case, "ru-RU" too: the same reading as the first lines the program
    prints, `i18n.language_from_config_file`); anything else is English, and the complaint says so."""
    if problem or "language" not in document:
        return DEFAULT_LANGUAGE, ""  # (an unreadable file is already told by the other sections)
    code = normalize_language(document["language"])
    if code is not None:
        return code, ""
    return DEFAULT_LANGUAGE, tr('{name}: language must be "en" or "ru": English is used', name=name)


# --- tango -----------------------------------------------------------------------------------------------------


def _tango(document: dict[str, Any], name: str, problem: str) -> TangoSettings:
    if problem:
        return TangoSettings()  # (the unreadable file is already told by the other sections)
    raw = document.get("tango")
    if raw is None:
        return TangoSettings()
    if not isinstance(raw, dict):
        return TangoSettings(note=_labelled(name, tr("the tango section must be an object: the defaults are used (Tango is on)")))
    enabled, complaint = _switch(raw, "enabled", TangoSettings.enabled, "tango.enabled")
    return TangoSettings(enabled=enabled, note=_labelled(name, complaint) if complaint else "")
