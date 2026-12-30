"""The command line side: python -m live_recorder.control stop | restart, which the stop.bat and restart.bat files call."""
from __future__ import annotations

import contextlib
import subprocess
import sys
import time
from collections.abc import Callable

from ..core.process import NO_WINDOW
from ..i18n import mark, tr
from .channel import ControlChannel
from .instance import Instance, InstanceLock, is_running
from .timing import ControlTiming

STARTING_REASON = mark("The program is still starting and records nothing")
TOO_SLOW_REASON = mark("It did not close within the time allowed")
NOT_RUNNING_EXIT_CODE = 10  # `restart` found nothing to restart (or nobody started the new instance): start it yourself


class ControlCommands:
    """stop and restart: ask the running recorder through the channel, wait for it to go, end it if it cannot be graceful."""

    def __init__(self, lock: InstanceLock, channel: ControlChannel, timing: ControlTiming = ControlTiming()) -> None:
        self.lock = lock
        self.channel = channel
        self.timing = timing

    def _gone_within(self, instance: Instance, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not is_running(instance):
                return True
            time.sleep(self.timing.poll_seconds)
        return not is_running(instance)

    def _await_exit(self, instance: Instance, timeout: float, say: Callable[[str], None], starting_grace: float) -> str:
        """Wait for the program to go, telling what it is doing. "gone", "timeout", or "starting" (it never got going)."""
        started = time.monotonic()
        last_text, last_report = "", started
        while time.monotonic() - started < timeout:
            if not is_running(instance):
                return "gone"
            now = time.monotonic()
            elapsed = now - started
            # A dashboard that is up takes the request within half a second; one that has not touched it by now never
            # got going. (The request file is checked too, so a lost phase write can never get a healthy program killed.)
            if elapsed >= starting_grace and self.lock.read_phase() == "starting" and self.channel.request_pending():
                return "starting"
            text = self.channel.describe_status(self.channel.read_status())
            if text and text != last_text and now - last_report >= self.timing.report_change_every:
                say(tr("{text} · {seconds} s", text=text, seconds=f"{elapsed:.0f}"))
                last_text, last_report = text, now
            elif now - last_report >= self.timing.report_every:  # nothing new to tell: a sign of life now and then
                if text:
                    say(tr("{text} · {seconds} s", text=text, seconds=f"{elapsed:.0f}"))
                else:
                    say(tr("Still closing… {seconds} s of {limit} s", seconds=f"{elapsed:.0f}", limit=f"{timeout:.0f}"))
                last_report = now
            time.sleep(self.timing.poll_seconds)
        return "timeout" if is_running(instance) else "gone"

    def _kill(self, instance: Instance, say: Callable[[str], None], reason: str) -> bool:
        """Last resort: end the process and its ffmpeg children."""
        say(tr("{reason}: terminating process {pid} by force.", reason=reason, pid=instance.pid))
        if is_running(instance):
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(instance.pid), "/T", "/F"], capture_output=True,
                    creationflags=NO_WINDOW, timeout=self.timing.taskkill_timeout,
                )
            except subprocess.TimeoutExpired:
                pass  # (run() has ended taskkill itself) whether the process is gone is judged below, as after any kill
        gone = self._gone_within(instance, self.timing.gone_after_kill)
        if gone:
            successor = self.lock.read()  # start.bat may have started a new program already: its files are not ours to remove
            if successor is None or successor.pid == instance.pid:
                with contextlib.suppress(OSError):
                    self.lock.paths.pid_file.unlink(missing_ok=True)
                    self.lock.paths.shutdown_status_file.unlink(missing_ok=True)
        return gone

    def _shut_down(self, instance: Instance, timeout: float, say: Callable[[str], None], starting_grace: float) -> bool:
        """Wait for a graceful exit; end the process only if it cannot be graceful. True once it is gone."""
        outcome = self._await_exit(instance, timeout, say, starting_grace)
        if outcome == "gone":
            return True
        if outcome == "starting":
            return self._kill(instance, say, tr(STARTING_REASON))
        return self._kill(instance, say, tr(TOO_SLOW_REASON))

    def stop(self, say: Callable[[str], None] = print) -> int:
        timeout = self.timing.graceful_timeout
        instance = self.lock.read()
        if instance is None:
            say(tr("Live Recorder is not running."))
            return 0
        self.channel.send_request("stop")
        say(tr("Stopping Live Recorder (PID {pid}): closing the recordings and waiting for the Telegram uploads to finish.", pid=instance.pid))
        say(tr("It usually takes a few seconds, at most {limit} s. The windows will close on their own.", limit=f"{timeout:.0f}"))
        started = time.monotonic()
        if self._shut_down(instance, timeout, say, self.timing.starting_grace):
            say(tr("Live Recorder stopped in {seconds} s.", seconds=f"{time.monotonic() - started:.0f}"))
            return 0
        say(tr("Could not stop the process. Close the Live Recorder window yourself."))
        return 1

    def restart(self, say: Callable[[str], None] = print) -> int:
        timeout = self.timing.graceful_timeout
        instance = self.lock.read()
        if instance is None:
            say(tr("Live Recorder is not running: starting it."))
            return NOT_RUNNING_EXIT_CODE
        self.channel.send_request("restart")
        say(tr("Restarting Live Recorder (PID {pid}): closing the recordings and waiting for the Telegram uploads to finish.", pid=instance.pid))
        if not self._shut_down(instance, timeout, say, self.timing.starting_grace):
            say(tr("Could not stop the process. Close the Live Recorder window yourself."))
            return 1
        # The window the recorder lives in starts it again by itself (start.bat loops on the restart request).
        deadline = time.monotonic() + self.timing.new_instance_wait
        while time.monotonic() < deadline:
            fresh = self.lock.read()
            if fresh is not None and fresh.pid != instance.pid:
                say(tr("Live Recorder started again (PID {pid}) in the same window.", pid=fresh.pid))
                return 0
            time.sleep(0.5)
        say(tr("The old window did not restart the program: starting it in a new window."))
        return NOT_RUNNING_EXIT_CODE


def main(commands: ControlCommands, argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(args) != 1 or args[0] not in ("stop", "restart"):
        print(tr("Usage: python -m live_recorder.control stop|restart"))
        return 2
    return commands.stop() if args[0] == "stop" else commands.restart()
