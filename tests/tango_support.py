"""Helpers of the tests of the Tango client (test_tango_api.py, test_tango_resolve.py): a fake Tango server that starts at once (no
ffmpeg: its video is a stub, these tests never read a segment), the clocks, and HTTP sessions that record what they send or that
move the clock with every request. Import it only after `harness.build_sandbox()` (it imports the package lazily, from the sandbox)."""
from __future__ import annotations

import threading

import requests
from tango_fake import ManualClock, TangoFake, TsPayload

NULL_PACKET = bytes([0x47, 0x1F, 0xFF, 0x10]) + bytes(184)  # a stuffing packet (PID 0x1FFF): a valid, empty MPEG-TS segment


def fast_fake(clock=None, **kwargs) -> TangoFake:
    """A started fake server whose video is a stub: it comes up in milliseconds and needs no ffmpeg."""
    return TangoFake(clock, payload=TsPayload([NULL_PACKET, NULL_PACKET], [1.0, 1.0]), **kwargs).start()


def plain_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # no proxy of the environment between the test and 127.0.0.1
    return session


class Factory:
    """A session factory (`TangoApi(session_factory=Factory(...))`). Its sessions remember the `timeout` of every request in `log`
    (method, url, timeout) and, when `clock` is given, move that clock by `step` seconds with every request: the time it takes.
    `step` can be changed at any time."""

    def __init__(self, clock=None, step: float = 0.0) -> None:
        self.clock, self.step = clock, step
        self.log: list = []
        self.sessions: list[requests.Session] = []
        self.threads: list[int] = []
        self._lock = threading.Lock()

    def __call__(self) -> requests.Session:
        factory = self

        class RecordingSession(requests.Session):
            def request(self, method, url, **kwargs):  # noqa: ANN001
                factory.log.append((method, url, kwargs.get("timeout")))
                try:
                    return super().request(method, url, **kwargs)
                finally:
                    if factory.clock is not None and factory.step:
                        factory.clock.advance(factory.step)

        session = RecordingSession()
        session.trust_env = False
        with self._lock:
            self.sessions.append(session)
            self.threads.append(threading.get_ident())
        return session


class SleepClock:
    """A clock that `sleep` moves (so that a wait takes no real time) and that records every wait."""

    def __init__(self, start: float = 1000.0) -> None:
        self.clock = ManualClock(start)
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def __call__(self) -> float:
        return self.clock()

    def advance(self, seconds: float) -> float:
        return self.clock.advance(seconds)

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
        self.clock.advance(seconds)


def make_api(fake: TangoFake, *, factory=None, clock=None, timing=None):
    """A TangoApi against `fake`; its clock is a SleepClock unless given, and its sleep moves that clock."""
    from live_recorder.streaming.tango.api import TangoApi

    clock = clock if clock is not None else SleepClock()
    return TangoApi(fake.gateway_url, fake.web_url, factory or plain_session, timing, clock, getattr(clock, "sleep", lambda seconds: None))
