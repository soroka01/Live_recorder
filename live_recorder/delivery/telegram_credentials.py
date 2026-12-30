"""Where the Telegram userbot's api_id / api_hash / session file come from."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.paths import AppPaths
from ..core.settings import UploadSettings
from ..i18n import tr
from ..i18n.reasons import reason_of

PLACEHOLDER_PREFIX = "PUT_"


@dataclass(frozen=True)
class TelegramUserSettings:
    api_id: int
    api_hash: str
    session_path: Path


@dataclass(frozen=True)
class UserbotAccess:
    """What the uploader signs in with (None: no uploads) and the note that tells why there is none; they travel together."""

    user_settings: TelegramUserSettings | None
    note: str = ""


def resolve_path(base: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def read_mapping(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(tr("The settings file must hold a JSON object: {path}", path=path))
    return value


def load_telegram_credentials(path: Path, visited: set[Path] | None = None) -> dict[str, Any]:
    resolved = path.resolve()
    seen = visited or set()
    if resolved in seen:
        raise ValueError(tr("credentials_config_path leads back to a file already read: {path}", path=resolved))
    seen.add(resolved)
    source = read_mapping(resolved)
    candidate = source.get("telegram", source)
    if not isinstance(candidate, dict):
        raise ValueError(tr("The Telegram settings must be a JSON object: {path}", path=resolved))
    nested_path = candidate.get("credentials_config_path")
    if not nested_path:
        return candidate
    nested = load_telegram_credentials(resolve_path(resolved.parent, str(nested_path)), seen)
    return {**nested, **{key: value for key, value in candidate.items() if value is not None}}


def _is_set(value: Any) -> bool:
    return bool(value) and not str(value).startswith(PLACEHOLDER_PREFIX)


def load_user_settings(telegram: dict[str, Any], base_dir: Path) -> TelegramUserSettings:
    """api_id/api_hash from the settings, TG_API_ID/TG_API_HASH, then `credentials_config_path`."""
    api_id = telegram.get("api_id") if _is_set(telegram.get("api_id")) else os.getenv("TG_API_ID")
    api_hash = telegram.get("api_hash") if _is_set(telegram.get("api_hash")) else os.getenv("TG_API_HASH")
    credentials_path = telegram.get("credentials_config_path")
    if (not api_id or not api_hash) and credentials_path:
        inherited = load_telegram_credentials(resolve_path(base_dir, str(credentials_path)))
        api_id = api_id or (inherited.get("api_id") if _is_set(inherited.get("api_id")) else None)
        api_hash = api_hash or (inherited.get("api_hash") if _is_set(inherited.get("api_hash")) else None)
    if not api_id or not api_hash:
        raise ValueError(
            tr("Telegram api_id/api_hash are not set: give them in config.json, TG_API_ID/TG_API_HASH or credentials_config_path")
        )
    try:
        parsed_id = int(api_id)
    except (TypeError, ValueError):
        raise ValueError(tr("telegram.api_id must be an integer")) from None
    session = resolve_path(base_dir, str(telegram.get("session_path") or "data/telegram"))
    return TelegramUserSettings(api_id=parsed_id, api_hash=str(api_hash), session_path=session)


def load_userbot_access(settings: UploadSettings, paths: AppPaths) -> UserbotAccess:
    """The user settings of the uploader, or the reason when they are missing."""
    try:
        return UserbotAccess(load_user_settings(settings.telegram, paths.root))
    except (ValueError, OSError) as exc:
        return UserbotAccess(None, reason_of(exc))
