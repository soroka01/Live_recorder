"""The sites the recorder knows (bigo.tv and tango.me): their names, how a room id tells its site, the link to a room's page and
the clean-up of a display name. Imports nothing of the package: rooms.py, the resolver and the probes all build on it."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote

SITE_BIGO = "bigo"
SITE_TANGO = "tango"
TANGO_PREFIX = "tango-"  # a Tango room's id is this prefix + the streamer's account id (22 characters of base64url)
TANGO_NAME_LIMIT = 30  # longest name of a Tango room: the name is in the path of every file three times (Windows: 260 characters)
TANGO_TOPIC_MARK = "tango"  # the last word of a Tango room's Telegram topic: «<ник> tango»
TOPIC_TITLE_LIMIT = 128  # the longest title of a forum topic in Telegram, counted in UTF-16 code units (a character outside the BMP is two)
TANGO_ID_PREVIEW = 8  # characters of the account id that stand in for a name in a topic title when nothing else is known
_TANGO_ACCOUNT_RE = re.compile(r"[A-Za-z0-9_-]{22}")
_VARIATION_SELECTORS = frozenset([*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)])  # category Mn, but they only make an emoji
_DROPPED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Me"})  # control, format (ZWJ, tags), unassigned, keycap enclosing mark


@dataclass(frozen=True)
class SiteInfo:
    name: str  # the key in rooms.json and in the code: SITE_BIGO or SITE_TANGO
    label: str  # how the site is called for the user
    referer: str  # the Referer of the requests for the site's pictures


SITES: dict[str, SiteInfo] = {
    SITE_BIGO: SiteInfo(SITE_BIGO, "Bigo", "https://www.bigo.tv/"),
    SITE_TANGO: SiteInfo(SITE_TANGO, "Tango", "https://www.tango.me/"),
}


def tango_account_id(text: str) -> str | None:
    """The account id in `tango-<22 characters>` (the prefix in any case), or None when `text` is not a Tango room id."""
    if text[: len(TANGO_PREFIX)].lower() != TANGO_PREFIX:
        return None
    account = text[len(TANGO_PREFIX) :]
    return account if _TANGO_ACCOUNT_RE.fullmatch(account) else None


def looks_like_tango_id(value: str) -> bool:
    """Whether `value` has the shape of an account id (22 characters of base64url); a stream id has the same shape."""
    return _TANGO_ACCOUNT_RE.fullmatch(value) is not None


def site_of_id(room_id: str) -> str:
    """The site a room id belongs to by its shape: Tango for `tango-<22 characters>`, else Bigo."""
    return SITE_TANGO if tango_account_id(room_id) else SITE_BIGO


def site_info(site: str) -> SiteInfo:
    return SITES.get(site) or SITES[SITE_BIGO]


def link_for(room_id: str, handle: str = "", site: str | None = None) -> str:
    """The page of a room: bigo.tv/<id>; tango.me/<handle>, or the front page of tango.me while the handle is not known.
    `site` is given by whoever stored it with the room; without it the site comes from the shape of the id."""
    if (site or site_of_id(room_id)) == SITE_TANGO:
        return f"https://www.tango.me/{quote(handle, safe='')}" if handle else "https://www.tango.me/"
    return f"https://www.bigo.tv/{room_id}"


def cut_utf16(text: str, limit: int) -> str:
    """The longest start of `text` that is at most `limit` UTF-16 code units long (how Telegram counts the length of a title),
    never cutting a character in two."""
    used = 0
    for index, char in enumerate(text):
        used += 2 if ord(char) > 0xFFFF else 1
        if used > limit:
            return text[:index]
    return text


def clean_title_text(text: str) -> str:
    """`text` fit for a Telegram title: control, format (zero-width, direction marks), surrogate, private-use and unassigned
    characters dropped, white space (a line break too) collapsed to single spaces, stripped. Nothing else is changed."""
    kept = [" " if char.isspace() else char for char in text if char.isspace() or unicodedata.category(char)[0] != "C"]
    return " ".join("".join(kept).split())


def clean_display_name(text: str, limit: int) -> str:
    """A streamer's name as a folder name: NFKC, without symbols (emoji, flags, currency, math signs), control and format
    characters (zero-width joiner, variation selectors, tags) and characters outside the basic plane; white space collapsed to
    single spaces; at most `limit` characters. May return an empty string: the caller chooses another name then."""
    kept: list[str] = []
    for char in unicodedata.normalize("NFKC", text):
        if char.isspace():
            kept.append(" ")
            continue
        if unicodedata.category(char) in _DROPPED_CATEGORIES or unicodedata.category(char)[0] == "S":
            continue
        if ord(char) > 0xFFFF or ord(char) in _VARIATION_SELECTORS:
            continue
        kept.append(char)
    return " ".join("".join(kept).split())[: max(limit, 0)].rstrip()
