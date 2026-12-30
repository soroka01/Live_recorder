"""The list of rooms: what a room is (`Room`), how a link or an ID becomes one (`parse_input`: no network, a Tango link that
names a streamer still has to be resolved by resolver.py), and `RoomStore`, which keeps the list in rooms.json."""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import ParseResult, unquote, urlparse

from .core.atomic import write_atomic
from .core.errors import message_of
from .core.logging_setup import LOG
from .core.paths import safe_name
from .i18n import mark, tr
from .sites import (
    SITE_BIGO,
    SITE_TANGO,
    SITES,
    TANGO_ID_PREVIEW,
    TANGO_NAME_LIMIT,
    TANGO_PREFIX,
    TANGO_TOPIC_MARK,
    TOPIC_TITLE_LIMIT,
    clean_display_name,
    clean_title_text,
    cut_utf16,
    link_for,
    looks_like_tango_id,
    site_info,
    tango_account_id,
)

ID_RE = re.compile(r"^[A-Za-z0-9_.-]{3,80}$")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_TANGO_HANDLE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TANGO_BARE_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*tango\.me(?:[/:?#]|$)", re.IGNORECASE)  # `tango.me/name` typed without https://
# The first part of a tango.me address that is a page of the site and never a streamer's name.
_TANGO_RESERVED_PATHS = frozenset({
    "stream", "streams", "live", "download", "downloads", "app", "apps", "about", "help", "support", "terms", "privacy", "policy",
    "legal", "safety", "faq", "contact", "careers", "press", "blog", "news", "explore", "discover", "search", "login", "signin",
    "signup", "register", "settings", "store", "shop", "gifts", "coins", "feed", "home", "tag", "tags", "hashtag", "hashtags",
    "api", "en", "ru", "m",
})
_TANGO_LINK_HELP = mark("Could not parse the Tango link: use a link like tango.me/stream/… or tango.me/name")  # (shown with tr())
_TANGO_PREFIXED_HELP = mark("Could not parse the Tango input: write the streamer's name after “tango:” (tango:name), or use a tango.me link")


def room_id_from(value: str) -> str:
    value = value.strip()
    if "://" in value:
        parsed = urlparse(value)
        if parsed.netloc.lower() not in {"bigo.tv", "www.bigo.tv"}:
            raise ValueError(tr("A bigo.tv link is needed"))
        value = parsed.path.strip("/").split("/")[-1]
    if not ID_RE.fullmatch(value):
        raise ValueError(tr("Invalid BIGO ID"))
    if not _ALNUM_RE.search(value):
        raise ValueError(tr("Invalid BIGO ID: it must contain at least one letter or digit"))
    return value  # a device name of Windows (`nul`) is fine: the room's folder name is made safe by `safe_name`


@dataclass(frozen=True)
class Candidate:
    """What a typed link or id means, found without any network. `kind` says what `value` is:
    "room" (Bigo: the room id); "account" (Tango: the account id); "stream" (Tango: the id of one broadcast);
    "handle" (Tango: a streamer's name on tango.me). A stream and a handle have to be resolved to an account."""

    site: str
    kind: str
    value: str
    text: str  # the input as it was typed (stripped), for messages

    @property
    def needs_network(self) -> bool:
        return self.kind in ("stream", "handle")

    @property
    def room_id(self) -> str | None:
        """The id of the room, or None while the streamer is not known (a stream or a handle)."""
        if self.kind == "room":
            return self.value
        return TANGO_PREFIX + self.value if self.kind == "account" else None


def _tango_url(text: str) -> ParseResult | None:
    """The parsed address when `text` is a link to tango.me (any subdomain, with or without https://), else None."""
    if "://" not in text and not _TANGO_BARE_HOST_RE.match(text):
        return None
    try:
        parsed = urlparse(text if "://" in text else "https://" + text)
        host = parsed.hostname or ""
    except ValueError:
        return None  # not a link at all: the Bigo parser gives its own message
    return parsed if host == "tango.me" or host.endswith(".tango.me") else None


def _tango_from_url(parsed: ParseResult, text: str) -> Candidate:
    segments = [unquote(part) for part in parsed.path.split("/") if part]
    if not segments:
        raise ValueError(tr(_TANGO_LINK_HELP))
    first = segments[0].lower()
    if first == "stream":
        if len(segments) == 2 and looks_like_tango_id(segments[1]):
            return Candidate(SITE_TANGO, "stream", segments[1], text)
        raise ValueError(tr(_TANGO_LINK_HELP))
    handle = segments[0][1:] if segments[0].startswith("@") else segments[0]
    if len(segments) == 1 and first not in _TANGO_RESERVED_PATHS and _TANGO_HANDLE_RE.fullmatch(handle):
        return Candidate(SITE_TANGO, "handle", handle, text)
    raise ValueError(tr(_TANGO_LINK_HELP))


def _tango_from_prefixed(rest: str, text: str) -> Candidate:
    """The part after `tango:`: a handle (with or without @), a tango-<22> id, or a tango.me link."""
    link = _tango_url(rest)
    if link is not None:
        return _tango_from_url(link, text)
    handle = rest[1:] if rest.startswith("@") else rest
    account = tango_account_id(handle)
    if account:
        return Candidate(SITE_TANGO, "account", account, text)
    if not _TANGO_HANDLE_RE.fullmatch(handle):
        raise ValueError(tr(_TANGO_PREFIXED_HELP))
    return Candidate(SITE_TANGO, "handle", handle, text)


def parse_input(text: str) -> Candidate:
    """Tell what a typed link or id is, with no network. Every address on tango.me / *.tango.me, `tango:…` and `tango-<22
    characters>` is Tango (a ValueError, worded for the user, when it cannot be understood); everything else goes to `room_id_from`."""
    text = text.strip()
    link = _tango_url(text)
    if link is not None:
        return _tango_from_url(link, text)
    if text[:6].lower() == "tango:":
        return _tango_from_prefixed(text[6:].strip(), text)
    account = tango_account_id(text)
    if account:
        return Candidate(SITE_TANGO, "account", account, text)
    return Candidate(SITE_BIGO, "room", room_id_from(text), text)


@dataclass(frozen=True)
class Room:
    room_id: str
    name: str
    enabled: bool = True  # monitoring switched on; `False` is kept in rooms.json across restarts
    favorite: bool = False  # marked with a star in the dashboard; written to rooms.json only when set
    site: str = ""  # "tango" for a Tango room; "" is Bigo (a `tango-<22>` id with no site is Tango); written to rooms.json only when set
    handle: str = ""  # a Tango streamer's name on tango.me, for the link; may change, never a key; written only when set

    def __post_init__(self) -> None:
        if self.site and self.site not in SITES:
            raise ValueError(tr("Unknown room site: “{site}”", site=self.site))
        if not self.site and tango_account_id(self.room_id):
            object.__setattr__(self, "site", SITE_TANGO)  # a Tango id says what it is: one form for equal rooms
        elif self.site == SITE_TANGO and not tango_account_id(self.room_id):
            raise ValueError(tr("Invalid Tango ID: {room_id}", room_id=self.room_id))

    @property
    def key(self) -> str:
        return self.room_id.lower()

    @property
    def site_name(self) -> str:
        """The site of the room: SITE_BIGO or SITE_TANGO."""
        return self.site or SITE_BIGO

    @property
    def site_label(self) -> str:
        return site_info(self.site_name).label

    @property
    def remote_id(self) -> str:
        """The id the site's own API knows: the account id for Tango, the room id for Bigo."""
        return self.room_id[len(TANGO_PREFIX) :] if self.site_name == SITE_TANGO else self.room_id

    @property
    def url(self) -> str:
        return link_for(self.room_id, self.handle, self.site_name)

    @property
    def display_id(self) -> str:
        """The id shown to the user: the room id for Bigo, `@handle` for Tango (the account id while the handle is unknown)."""
        if self.site_name != SITE_TANGO:
            return self.room_id
        return f"@{self.handle}" if self.handle else self.remote_id

    @property
    def folder_name(self) -> str:
        label = safe_name(self.name) if self.name.strip() else self.room_id
        return label if label.lower().endswith(self.room_id.lower()) else f"{label} {self.room_id}"

    @property
    def topic_title(self) -> str:
        """The title of the room's Telegram topic. Bigo: the folder name (`Имя ID`). Tango: `<ник> tango`, the streamer's name on
        tango.me, never the long account id of the folder; while the nick is not known, the room's name, and failing that the
        first characters of the account id. The nick is cleaned of what Telegram would refuse in a title (control and format
        characters, line breaks). At most `TOPIC_TITLE_LIMIT` UTF-16 units (the mark at the end is never cut)."""
        if self.site_name != SITE_TANGO:
            return self.folder_name
        label = clean_title_text(self.handle) or clean_display_name(self.name, TANGO_NAME_LIMIT) or self.remote_id[:TANGO_ID_PREVIEW]
        return f"{cut_utf16(label, TOPIC_TITLE_LIMIT - len(TANGO_TOPIC_MARK) - 1).rstrip()} {TANGO_TOPIC_MARK}"

    def to_dict(self) -> dict[str, str | bool]:
        data: dict[str, str | bool] = {"id": self.room_id, "name": self.name}
        if not self.enabled:
            data["enabled"] = False  # written only when off: the file stays as before for everyone else
        if self.favorite:
            data["favorite"] = True
        if self.site:
            data["site"] = self.site
        if self.handle:
            data["handle"] = self.handle
        return data


class RoomStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.rooms: list[Room] = []
        self.load()

    def load(self) -> None:
        with self.lock:
            if not self.path.exists():
                self.save()
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.rooms = [self._room_of(item) for item in raw]
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:  # AttributeError: an id that is not a string
                raise RuntimeError(tr("Could not read {path}: {error}", path=self.path, error=message_of(exc))) from exc

    @staticmethod
    def _room_of(item: dict) -> Room:
        room_id = room_id_from(item["id"])
        site, handle = item.get("site", ""), item.get("handle", "")
        if not isinstance(site, str) or not isinstance(handle, str):
            raise TypeError(tr("“site” and “handle” must be strings"))
        return Room(
            room_id,
            str(item.get("name", "")).strip(),
            item.get("enabled", True) is not False,  # only a literal false switches monitoring off
            item.get("favorite", False) is True,
            site.strip().lower(),
            handle.strip(),
        )

    def save(self) -> None:
        with self.lock:
            write_atomic(self.path, json.dumps([room.to_dict() for room in self.rooms], ensure_ascii=False, indent=2) + "\n", temp_suffix=".json.tmp")

    def snapshot(self) -> list[Room]:
        with self.lock:
            return list(self.rooms)

    def favorite_keys(self) -> frozenset[str]:
        """The keys of the rooms that carry a star right now (the current list, not a room object a thread took earlier)."""
        with self.lock:
            return frozenset(item.key for item in self.rooms if item.favorite)

    def add(self, room: Room) -> bool:
        with self.lock:
            if any(item.key == room.key for item in self.rooms):
                LOG.info("Add skipped, the room already exists: %s", room.folder_name)
                return False
            self._commit([*self.rooms, room])
            LOG.info("Room added: %s", room.folder_name)
            return True

    def set_enabled(self, room: Room, enabled: bool) -> Room | None:
        """Switch monitoring of one room on or off (saved at once); returns the updated room."""
        with self.lock:
            for index, item in enumerate(self.rooms):
                if item.key == room.key:
                    if item.enabled != enabled:
                        self._commit([*self.rooms[:index], replace(item, enabled=enabled), *self.rooms[index + 1 :]])
                        LOG.info("Monitoring of room %s: %s", item.folder_name, "on" if enabled else "off")
                    return self.rooms[index]
            return None

    def set_favorite(self, rooms: list[Room], favorite: bool) -> list[Room]:
        """Mark or unmark rooms (one write, saved at once); returns the rooms that changed."""
        wanted = {room.key for room in rooms}
        with self.lock:
            changed: list[Room] = []
            updated: list[Room] = []
            for item in self.rooms:
                if item.key in wanted and item.favorite != favorite:
                    item = replace(item, favorite=favorite)
                    changed.append(item)
                updated.append(item)
            if changed:
                self._commit(updated)
                LOG.info("Favorites: %s — %s", ", ".join(item.folder_name for item in changed), "marked" if favorite else "unmarked")
            return changed

    def set_handle(self, key: str, handle: str) -> bool:
        """Remember the name a Tango streamer has on tango.me now (saved at once); False when there is no such Tango room, the
        handle is empty or it is the same."""
        handle = handle.strip()
        with self.lock:
            for index, item in enumerate(self.rooms):
                if item.key == key:
                    if item.site_name != SITE_TANGO or not handle or item.handle == handle:
                        return False
                    self._commit([*self.rooms[:index], replace(item, handle=handle), *self.rooms[index + 1 :]])
                    LOG.info("Tango name changed: %s — @%s", item.folder_name, handle)
                    return True
            return False

    def remove(self, room: Room) -> bool:
        with self.lock:
            for index, item in enumerate(self.rooms):
                if item.key == room.key:
                    self._commit([*self.rooms[:index], *self.rooms[index + 1 :]])
                    LOG.info("Room removed from the list: %s", item.folder_name)
                    return True
            return False

    def _commit(self, rooms: list[Room]) -> None:
        """Save the new list, and only then make it the current one: a failed save leaves memory as it was."""
        previous, self.rooms = self.rooms, rooms
        try:
            self.save()
        except BaseException:
            self.rooms = previous
            raise


def import_existing_folders(store: RoomStore, output_root: Path) -> list[Room]:
    """Add rooms for folders named `Имя BIGO_ID` or `BIGO_ID` (or `Имя tango-<22 characters>`: a Tango room, its handle is
    filled in by the first check of the streamer); return the new ones."""
    added: list[Room] = []
    output_root.mkdir(parents=True, exist_ok=True)
    for folder in output_root.iterdir():
        if not folder.is_dir():
            continue
        name, _, candidate = folder.name.rpartition(" ")
        if not candidate:
            name, candidate = "", name
        try:
            account = tango_account_id(candidate)
            room = Room(TANGO_PREFIX + account if account else room_id_from(candidate), name.strip())
        except ValueError:
            continue
        if store.add(room):
            added.append(room)
    LOG.info("Folder import finished, added=%d", len(added))
    return added
