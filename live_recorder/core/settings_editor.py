"""Reads config.json for the settings window and writes the changes the window sends back.

Only the keys of the table in `settings_schema.py` are ever shown or changed; everything else in the file (the token, the hash,
the paths, the chat, unknown sections) is carried through untouched and never leaves this module. A change is applied to the file
as it is NOW (read again as raw JSON), the result is run through the real loader (`AppSettings.from_document`) before anything is
written, and the file is replaced atomically. The window says which state of the file it saw (`version`); a file that was changed
meanwhile (by hand, by the other copy of the window) is not overwritten. No backup is made: config.json holds the secrets, a copy
would only be one more place for them.

What the window sees is what the program would run with if it started now; whether a running program has taken it is another
matter (`restart_pending`: something was saved since the program started).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

from ..i18n import tr
from .atomic import FileBusyError, write_atomic
from .errors import message_of
from .logging_setup import LOG
from .settings import AppSettings
from .settings_schema import (
    FORBIDDEN_KEYS, NEEDS_BOT, NEEDS_UPLOADS, SETTING_FIELDS, SETTING_GROUPS, SettingError, SettingField, split_key,
)

BOM = b"\xef\xbb\xbf"
DEFAULT_NEWLINE = "\r\n"  # a new file is written the way the project's own files are
DEFAULT_INDENT = "  "
_INDENT = re.compile(r"^([ \t]+)\S", re.MULTILINE)


class SettingsRefused(Exception):
    """The save cannot be done. `status` is the HTTP status of the answer, `key` the setting it is about ("" when none). The
    text is for the user, in the language of the request."""

    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST, key: str = "") -> None:
        super().__init__(message)
        self.status = int(status)
        self.key = key


@dataclass(frozen=True)
class SettingsTiming:
    replace_attempts: int = 5  # config.json is open in an editor: Windows refuses to replace it until it is let go of
    replace_pause_seconds: float = 0.15


@dataclass(frozen=True)
class _FileState:
    version: str  # what the file looked like: a hash of its bytes ("missing": there is no file)
    raw: bytes | None  # None: there is no file
    document: dict[str, Any]
    problem: str  # why it cannot be used ("" when it can)


def _plain(value: Any) -> Any:
    """A number for the page: 20, not 20.0."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, str) or isinstance(right, str):
        return left == right
    return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-4)


def _shown(value: Any) -> str:
    return json.dumps(_plain(value), ensure_ascii=False)


class SettingsEditor:
    def __init__(
        self, path: Path, fields: tuple[SettingField, ...] = SETTING_FIELDS, groups: tuple[tuple[str, str], ...] = SETTING_GROUPS,
        timing: SettingsTiming = SettingsTiming(), sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.path = path
        self.fields = {field.key: field for field in fields}
        self.groups = groups
        self.timing = timing
        self._sleep = sleep
        self._lock = threading.Lock()  # one save at a time
        self._restart_pending = False

    @property
    def restart_pending(self) -> bool:
        """Something was saved since the program started, so the running program is not the one the file describes."""
        return self._restart_pending

    # --- reading ---------------------------------------------------------------------------------------------
    def _state(self) -> _FileState:
        name = self.path.name
        try:
            with self.path.open("rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return _FileState("missing", None, {}, "")
        except OSError:
            return _FileState("unreadable", None, {}, tr("{name}: the file cannot be read", name=name))
        version = hashlib.sha256(raw).hexdigest()  # (not the time: two edits can fall into one tick of the clock)
        try:
            document = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(document, dict):
                raise ValueError(tr("the file must contain an object"))
        except ValueError as exc:  # (a JSON error names the place, never the text)
            return _FileState(version, raw, {}, tr("{head}: {tail}", head=name, tail=message_of(exc)))
        return _FileState(version, raw, document, "")

    def _settings(self, state: _FileState) -> AppSettings:
        return AppSettings.from_document(state.document, self.path.name, state.problem, missing=state.raw is None and not state.problem)

    def _blocked(self, field: SettingField, settings: AppSettings, state: _FileState) -> str:
        """Why the setting cannot be changed now ("" when it can): its value is not in the parsed settings then, so the page
        could neither show the true one nor check that a new one was taken."""
        if state.problem:
            return tr("config.json cannot be read (fix the file manually)")
        if field.needs == NEEDS_UPLOADS and settings.uploads.note:
            if state.raw is None:
                return tr("config.json is missing, so uploading to Telegram is not set up")
            return tr("uploading to Telegram is not working because of config.json (the reason is in the log at start)")
        if field.needs == NEEDS_BOT and not settings.bot.enabled:
            return tr("the bot is off or not set up in config.json")
        return ""

    def describe(self) -> dict[str, Any]:
        """The window's content: the groups with their fields, the effective values and the defaults. Built from the table and the
        parsed settings only, so nothing else of the file can get into it."""
        state = self._state()
        settings = self._settings(state)
        defaults = AppSettings()
        groups = []
        for group_id, title in self.groups:
            rows = []
            for field in (item for item in self.fields.values() if item.group == group_id):
                blocked = self._blocked(field, settings, state)
                rows.append({
                    "key": field.key, "label": tr(field.label), "hint": tr(field.hint), "type": field.kind, "unit": tr(field.unit),
                    "min": field.minimum, "max": field.maximum, "min_exclusive": field.min_exclusive, "step": field.step,
                    "risky": field.risky, "restart": field.restart, "value": _plain(field.read(settings)),
                    "default": _plain(field.read(defaults)), "editable": not blocked, "blocked": blocked,
                    **({"options": [{"value": value, "label": name} for value, name in field.options]} if field.options else {}),
                })
            groups.append({"id": group_id, "title": tr(title), "fields": rows})
        return {
            "version": state.version, "exists": state.raw is not None, "problem": state.problem,
            "restart_pending": self._restart_pending, "groups": groups,
        }

    # --- writing ---------------------------------------------------------------------------------------------
    def save(self, version: str, changes: object) -> dict[str, Any]:
        """Apply `changes` ({key: new value}) to config.json, if the file is still the one the window saw (`version`). Raises
        SettingsRefused and writes nothing when anything is wrong."""
        with self._lock:
            return self._save(version, changes)

    def _save(self, version: str, changes: object) -> dict[str, Any]:
        wanted = self._checked(changes)
        state = self._state()
        if version != state.version:
            raise SettingsRefused(tr("config.json was changed outside the program: refresh the window"), HTTPStatus.CONFLICT)
        if state.problem:
            raise SettingsRefused(tr("{problem}. Fix the file manually: it cannot be edited on the dashboard", problem=state.problem), HTTPStatus.CONFLICT)
        settings = self._settings(state)
        for key in wanted:
            blocked = self._blocked(self.fields[key], settings, state)
            if blocked:
                raise SettingsRefused(tr("“{label}” cannot be changed now: {reason}", label=tr(self.fields[key].label), reason=blocked), key=key)
        wanted = {key: value for key, value in wanted.items() if not self._already_there(state.document, key, value)}
        if not wanted:
            raise SettingsRefused(tr("Nothing to save: the values have not changed"))
        self._cross_checked(wanted, settings)
        document = self._applied(state.document, wanted)
        candidate = AppSettings.from_document(document, self.path.name)
        self._loader_agrees(wanted, settings, candidate)
        self._write(self._serialized(document, state.raw), state.version)
        new_state = self._state()
        self._restart_pending = True
        LOG.info("Settings saved: %s", ", ".join(f"{key} {_shown(self.fields[key].read(settings))} → {_shown(value)}" for key, value in wanted.items()))
        return {
            "message": tr("Settings saved. They take effect after the program restarts."),
            "values": {key: _plain(self.fields[key].read(candidate)) for key in wanted},
            "version": new_state.version, "restart_needed": any(self.fields[key].restart for key in wanted),
            "restart_pending": True,
        }

    def _checked(self, changes: object) -> dict[str, Any]:
        """The changes as {key: value} with every key in the table and every value of its type and in its bounds."""
        if not isinstance(changes, dict) or not changes:
            raise SettingsRefused(tr("No changes to save"))
        for key in changes:
            if key not in self.fields:
                if key in FORBIDDEN_KEYS:
                    raise SettingsRefused(tr("The setting {key} cannot be changed on the dashboard: edit config.json manually", key=key), key=key)
                raise SettingsRefused(tr("Unknown setting: {key}", key=key[:60]), key=key[:60])
        try:
            return {key: self.fields[key].check(value) for key, value in changes.items()}
        except SettingError as exc:
            raise SettingsRefused(str(exc), key=exc.key) from None

    @staticmethod
    def _already_there(document: dict[str, Any], key: str, value: Any) -> bool:
        section, name = split_key(key)
        raw = document.get(section) if section else document
        return isinstance(raw, dict) and name in raw and type(raw[name]) is type(value) and raw[name] == value

    def _cross_checked(self, wanted: dict[str, Any], settings: AppSettings) -> None:
        """The rules between settings, with the new values and the old ones that stay: the early stage of the disk guard is off (0)
        or above the reserve, and the reserve itself is on."""
        if "disk.min_free_gb" not in wanted and "disk.favorites_only_free_gb" not in wanted:
            return
        reserve = wanted.get("disk.min_free_gb", settings.disk.min_free_gb)
        early = wanted.get("disk.favorites_only_free_gb", settings.disk.favorites_only_free_gb)
        if early and reserve <= 0:
            raise SettingsRefused(
                tr("“Threshold for favorites only” works only while the disk guard is on: set a reserve above 0 or set the threshold to 0"),
                key="disk.favorites_only_free_gb",
            )
        if early and early <= reserve:
            raise SettingsRefused(
                tr(
                    "“Threshold for favorites only” ({early} GB) must be above the reserve ({reserve} GB) or equal to 0: change both values at once",
                    early=_shown(early), reserve=_shown(reserve),
                ),
                key="disk.favorites_only_free_gb",
            )

    @staticmethod
    def _applied(document: dict[str, Any], wanted: dict[str, Any]) -> dict[str, Any]:
        """A copy of the document with the new values in their sections (a section that is not there is added at the end, a key
        that is not there is added at the end of its section, nothing else moves)."""
        result = {key: dict(value) if isinstance(value, dict) else value for key, value in document.items()}
        for key, value in wanted.items():
            section, name = split_key(key)
            if not section:  # a key of the top level of the file
                result[name] = value
                continue
            target = result.get(section)
            if target is None:
                target = result[section] = {}
            elif not isinstance(target, dict):
                raise SettingsRefused(tr("The {section} section in config.json must be an object: fix the file manually", section=section), key=key)
            target[name] = value
        return result

    def _loader_agrees(self, wanted: dict[str, Any], before: AppSettings, after: AppSettings) -> None:
        """The loader is the judge of the file that would be written: it must take every new value as it is (not clamp it, not
        replace it by a default) and must not have a new complaint about the sections that were touched."""
        for key, value in wanted.items():
            field = self.fields[key]
            note = field.note(after)
            if (note and note != field.note(before)) or not _same(field.read(after), value):
                raise SettingsRefused(tr("The settings loader did not accept “{label}” ({value}): nothing was written", label=tr(field.label), value=_shown(value)), key=key)

    @staticmethod
    def _serialized(document: dict[str, Any], previous: bytes | None) -> bytes:
        """The file as the old one was written: its BOM, its line ends (CRLF or LF), its indent and the line end at the end
        (a new file: CRLF, two spaces, the line end)."""
        if previous is None:
            bom, newline, indent, final = False, DEFAULT_NEWLINE, DEFAULT_INDENT, True
        else:
            bom = previous.startswith(BOM)
            text = previous.decode("utf-8-sig", errors="replace")
            crlf = text.count("\r\n")
            newline = "\r\n" if crlf >= text.count("\n") - crlf else "\n"
            found = _INDENT.search(text)
            indent = found.group(1) if found else DEFAULT_INDENT
            final = text.endswith("\n")
        body = json.dumps(document, indent=indent, ensure_ascii=False).replace("\n", newline)
        try:
            return (BOM if bom else b"") + (body + (newline if final else "")).encode("utf-8")
        except UnicodeEncodeError:
            raise SettingsRefused(tr("config.json has characters that cannot be written: fix the file manually")) from None

    def _write(self, data: bytes, expected_version: str) -> None:
        """A temporary file in the same folder, then one replace: the file is the old one or the new one, never half of one. The
        temporary file does not stay when anything fails."""

        def unchanged() -> None:
            if self._state().version != expected_version:  # (once more, as late as possible: a hand edit during the check above)
                raise SettingsRefused(tr("config.json was changed outside the program: refresh the window"), HTTPStatus.CONFLICT)

        try:
            write_atomic(
                self.path, data, unique=True, fsync=True, before_replace=unchanged,
                attempts=self.timing.replace_attempts, pause=self.timing.replace_pause_seconds, sleep=self._sleep,
            )
        except FileBusyError:
            raise SettingsRefused(
                tr("{name} is in use by another program (it may be open in an editor): close it and try again", name=self.path.name),
                HTTPStatus.LOCKED,
            ) from None
        except OSError as exc:
            raise SettingsRefused(
                tr("Could not write {name}: {reason}", name=self.path.name, reason=exc.strerror or tr("disk error")), HTTPStatus.INTERNAL_SERVER_ERROR
            ) from None
