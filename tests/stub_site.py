"""A stand-in for the Tango resolver of the front-end tests (web, bot, console): canned answers, no network. It records on which
thread each call ran, and `gate` holds the calls until a test sets it, so a test can tell that a front end did not wait for the
site on its own thread. Import it only after `harness.build_sandbox()` (it imports the package from the sandbox)."""
from __future__ import annotations

import threading

from live_recorder.resolver import ResolveError, ResolvedRoom, RoomResolver
from live_recorder.rooms import Candidate
from live_recorder.sites import SITE_TANGO

ACCOUNT = "DemoAccount01XXXXXXXXX"


def account(letter: str) -> str:
    return letter * 22


class StubSite:
    """A `SiteResolver` that knows the streamers given as `{handle (lower case): ResolvedRoom}`; any other handle is "not in Tango"."""

    def __init__(self, known: dict[str, ResolvedRoom] | None = None) -> None:
        self.known = {key.lower(): value for key, value in (known or {}).items()}
        self.gate: threading.Event | None = None
        self.calls: list[tuple[str, str]] = []
        self.threads: list[str] = []
        self.daemons: list[bool] = []
        self.released: list[str] = []  # the names of the threads that said they were done with their lookups

    def resolve(self, candidate: Candidate, deadline: float | None = None) -> ResolvedRoom:
        self.calls.append((candidate.kind, candidate.value))
        self.threads.append(threading.current_thread().name)
        self.daemons.append(threading.current_thread().daemon)
        if self.gate is not None:
            self.gate.wait(15)
        found = self.known.get(candidate.value.lower())
        if found is None:
            raise ResolveError(f"Такого имени в Tango нет: «{candidate.value}»")
        return found

    def release_thread(self) -> None:
        self.released.append(threading.current_thread().name)

    def resolver(self) -> RoomResolver:
        return RoomResolver({SITE_TANGO: self})


def streamer(letter: str, name: str, handle: str) -> ResolvedRoom:
    return ResolvedRoom("tango-" + account(letter), name, handle)
