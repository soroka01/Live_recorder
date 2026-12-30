"""Control of a running recorder from outside: stop.bat and restart.bat talk to it through small files in data/.

  live.pid          who is running: pid plus the process creation time, so a recycled pid is never mistaken for it
  control.request   "stop" or "restart": written by the command line, taken by the running dashboard
  exit.intent       what start.bat does once the process is gone: "stop" (close the window) or "restart" (run again)
  shutdown.json     what the stopping program is doing right now (closing rooms, waiting for uploads): stop.bat shows it

`python -m live_recorder.control stop|restart` is what the .bat files call. Every wait ends by itself, so no window ever
waits for a key press unless something really needs the user's attention.

The parts: `InstanceLock` (instance.py), `ControlChannel` (channel.py), `ControlCommands` (commands.py) and the waits and
limits `ControlTiming` (timing.py). The program itself (main.py, the dashboard) builds and passes its own objects.

This module is the process boundary: the plain functions below work on default objects made for the installation that
holds this package. The command line (`__main__.py`) and the stand-in programs of the tests (their own process, the way main.py
uses the objects) use them; the program itself builds and passes its own objects.
It imports nothing but parts of `core` and the standard library, so that anything can import it.
"""
from __future__ import annotations

from functools import lru_cache

from ..core.paths import AppPaths
from ..i18n import init_from_config_file
from .channel import RESTART_EXIT_CODE, ControlChannel
from .commands import NOT_RUNNING_EXIT_CODE, ControlCommands
from .commands import main as _run_command_line
from .instance import Instance, InstanceLock
from .timing import ControlTiming

__all__ = [
    "Instance", "InstanceLock", "ControlChannel", "ControlCommands", "ControlTiming",
    "RESTART_EXIT_CODE", "NOT_RUNNING_EXIT_CODE",
    "register_instance", "unregister_instance", "set_phase", "write_status", "take_request", "main",
]

@lru_cache(maxsize=1)
def _defaults() -> tuple[InstanceLock, ControlChannel, ControlCommands]:
    """The default objects, made on first use: importing this package does nothing (it must not read config.json, which
    may be wrong, or touch the disk). The control files do not depend on the recordings folder, so config.json is not read."""
    paths = AppPaths.at()
    lock, channel = InstanceLock(paths), ControlChannel(paths)
    return lock, channel, ControlCommands(lock, channel)


def register_instance() -> Instance | None:
    return _defaults()[0].register()


def unregister_instance() -> None:
    _defaults()[0].unregister()


def set_phase(phase: str) -> None:
    _defaults()[0].set_phase(phase)


def write_status(info: dict) -> None:
    _defaults()[1].write_status(info)


def take_request() -> str | None:
    return _defaults()[1].take_request()


def main(argv: list[str] | None = None) -> int:
    init_from_config_file(AppPaths.at().settings_file)  # only the `language` is read (nothing else of config.json, and a broken file is no trouble)
    return _run_command_line(_defaults()[2], argv)
