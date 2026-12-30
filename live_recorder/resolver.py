"""From what the user typed to a `Room`: `RoomResolver` parses the input (rooms.py:parse_input, no network), builds Bigo rooms and
Tango rooms with a known account at once, and asks the site's resolver (a `SiteResolver`, over the network) for the rest: a
Tango stream link or a profile name has to be turned into the streamer's account. Bigo never touches the network here.

Time: one add (a single input or a list) has ONE deadline of `ResolverTiming.deadline` seconds, shorter than the 60 s the web page
waits for an action. It is passed to the site resolver, which checks it before every call it makes; a Tango list is cut to
`tango_at_once` streamers per call (the rest is reported as `NOT_IN_TIME`). The deadline is on this object's clock, which
must be the clock of the site resolvers' HTTP client (the program passes `time.monotonic` to both)."""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Callable, Protocol

from .i18n import mark, tr
from .rooms import Candidate, Room, parse_input
from .sites import SITE_TANGO, TANGO_NAME_LIMIT

BIGO_NAME_LIMIT = 60  # the longest name a user can give a room (Bigo; the cap of a Tango room is sites.TANGO_NAME_LIMIT)
_TOKENS = re.compile(r"[\s,;]+")


class ResolveError(ValueError):
    """The input could not be turned into a room; the text is for the user (in the language of the request)."""


class ResolveTimeout(ResolveError):
    """The time of the add ran out before the input was resolved."""


NOT_IN_TIME = mark("timed out, try again")  # a template: shown with tr(NOT_IN_TIME)


@dataclass(frozen=True)
class ResolverTiming:
    tango_at_once: int = 10  # streamers resolved over the network in one call
    deadline: float = 40.0  # seconds for a whole add, whatever the number of inputs


@dataclass(frozen=True)
class ResolvedRoom:
    """What a site resolver found out about one streamer: enough to build the `Room`."""

    room_id: str  # "tango-" + the account id
    name: str  # for the folder: the cleaned display name, else the handle, else "tango" (at most TANGO_NAME_LIMIT characters)
    handle: str = ""  # the name on tango.me ("" if it could not be found out)
    site: str = SITE_TANGO

    def to_room(self, name: str = "") -> Room:
        """The room; a name the user typed wins over the found one (cut to the limit of the site)."""
        typed = _limited(name, _name_limit(self.site))
        return Room(self.room_id, typed or self.name, site=self.site, handle=self.handle)


class SiteResolver(Protocol):
    """Turns a candidate that needs the network into a room; raises `ResolveError` (`ResolveTimeout` when `deadline` has passed)."""

    def resolve(self, candidate: Candidate, deadline: float | None = None) -> ResolvedRoom: ...

    def release_thread(self) -> None:
        """The calling thread will not look anything up again: free what the resolver keeps for it (an HTTP session)."""


class DisabledSiteResolver:
    """The resolver of a site that is switched off in config.json: every input that has to be resolved answers with `text`."""

    def __init__(self, text: str) -> None:
        self.text = text

    def resolve(self, candidate: Candidate, deadline: float | None = None) -> ResolvedRoom:
        raise ResolveError(tr(self.text))

    def release_thread(self) -> None:
        pass


def _name_limit(site: str) -> int:
    return TANGO_NAME_LIMIT if site == SITE_TANGO else BIGO_NAME_LIMIT


def _limited(name: str, limit: int) -> str:
    """The name with its white space collapsed, cut to `limit` characters (a Bigo name exactly as the backend always cut it)."""
    cut = " ".join(name.split())[:limit]
    return cut.rstrip() if limit == TANGO_NAME_LIMIT else cut


def split_inputs(text: str) -> list[str]:
    """The inputs in a text a user typed: separated by white space, commas, semicolons or new lines."""
    return [token for token in _TOKENS.split(text.strip()) if token]


class RoomResolver:
    def __init__(
        self,
        resolvers: Mapping[str, SiteResolver] | None = None,
        timing: ResolverTiming | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.resolvers = dict(resolvers or {})
        self.timing = timing if timing is not None else ResolverTiming()
        self.clock = clock

    def release_thread(self) -> None:
        """Call at the end of a thread that was made for one add (`needs_network` was true): the sites free what they keep per thread."""
        for resolver in self.resolvers.values():
            resolver.release_thread()

    def needs_network(self, text: str) -> bool:
        """Whether adding `text` (one input or several) has to ask a site: then do it off the UI thread. A wrong input does not."""
        for token in split_inputs(text):
            try:
                if parse_input(token).needs_network:
                    return True
            except ValueError:
                continue  # the error is reported by the add itself
        return False

    def resolve_one(self, text: str, name: str = "") -> Room:
        """The room for one input and the name the user gave it. ValueError (a wrong input) or `ResolveError` (the site could not
        say), both in the language of the request."""
        candidate = parse_input(text)
        if candidate.kind == "room":
            return Room(candidate.value, _limited(name, BIGO_NAME_LIMIT))
        if not candidate.needs_network:
            return self._known_account(candidate, name)
        return self._resolve(candidate, self.clock() + self.timing.deadline).to_room(name)

    def resolve_many(self, tokens: list[str]) -> tuple[list[Room], list[str]]:
        """The rooms of several inputs (no duplicates by key, in the order typed) and the problems ("input: why") of the others."""
        deadline = self.clock() + self.timing.deadline
        rooms: dict[str, Room] = {}
        problems: list[str] = []
        asked: set[tuple[str, str, str]] = set()
        for token in (item.strip() for item in tokens):
            if not token:
                continue
            try:
                candidate = parse_input(token)
            except ValueError as exc:
                problems.append(f"{token}: {exc}")
                continue
            if candidate.kind == "room":
                room = Room(candidate.value, "")
            elif not candidate.needs_network:
                room = self._known_account(candidate, "")
            else:
                same = (candidate.site, candidate.kind, candidate.value.lower() if candidate.kind == "handle" else candidate.value)
                if same in asked:
                    continue
                asked.add(same)
                if len(asked) > self.timing.tango_at_once:
                    problems.append(tr("{token}: {reason} (at most {limit} Tango links at a time)", token=token, reason=tr(NOT_IN_TIME), limit=self.timing.tango_at_once))
                    continue
                if self.clock() >= deadline:
                    problems.append(f"{token}: {tr(NOT_IN_TIME)}")
                    continue
                try:
                    room = self._resolve(candidate, deadline).to_room()
                except ResolveTimeout:
                    problems.append(f"{token}: {tr(NOT_IN_TIME)}")
                    continue
                except ResolveError as exc:
                    problems.append(f"{token}: {exc}")
                    continue
            rooms.setdefault(room.key, room)
        return list(rooms.values()), problems

    @staticmethod
    def _known_account(candidate: Candidate, name: str) -> Room:
        """A Tango room whose account is in the input (`tango-<22>`): nothing to ask, the first check of the streamer fills the rest."""
        return Room(candidate.room_id or "", _limited(name, TANGO_NAME_LIMIT), site=SITE_TANGO)

    def _resolve(self, candidate: Candidate, deadline: float) -> ResolvedRoom:
        resolver = self.resolvers.get(candidate.site)
        if resolver is None:
            raise ResolveError(tr("{site} is not connected", site="Tango" if candidate.site == SITE_TANGO else candidate.site))
        return resolver.resolve(candidate, deadline)

