"""stop.bat / restart.bat / start.bat loop and live_recorder.control, against a sandbox copy and a stand-in recorder."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from batrun import MARKER, PY, build_runtime_sandbox, host_site_dirs, kill_sandbox_processes, pid_info, run_bat, sandbox_path, start_window  # noqa: E402
from harness import wait_until  # noqa: E402

SANDBOX = sandbox_path("live_control_sandbox")

STUB_MAIN = '''
import sys, time
from live_recorder import control

if control.register_instance() is None:
    print("already running", flush=True)
    sys.exit(3)
control.set_phase("running")
mode = open("mode.txt").read().strip() if __import__("os").path.exists("mode.txt") else "obey"
print("stub started", flush=True)
try:
    while True:
        request = control.take_request()
        if request and mode == "obey":
            time.sleep(1.0)
            sys.exit(0 if request == "stop" else control.RESTART_EXIT_CODE)
        time.sleep(0.2)
finally:
    control.unregister_instance()
'''


def build_sandbox() -> None:
    build_runtime_sandbox(SANDBOX)
    (SANDBOX / "main.py").write_text(STUB_MAIN, encoding="utf-8")


build_sandbox()
sys.path.insert(0, str(SANDBOX))
from harness import pin_language  # noqa: E402

pin_language()  # Russian: the texts these tests look for
from live_recorder.control import ControlChannel, ControlCommands, InstanceLock  # noqa: E402  (the sandbox copy)
from live_recorder.control.commands import NOT_RUNNING_EXIT_CODE  # noqa: E402
from live_recorder.control.instance import creation_time  # noqa: E402
from live_recorder.core.paths import AppPaths  # noqa: E402

PATHS = AppPaths.locate(SANDBOX)
assert PATHS.data_dir.parent == SANDBOX, PATHS.data_dir


class ControlUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(PATHS.data_dir, ignore_errors=True)
        self.children: list[subprocess.Popen] = []
        self.instance = InstanceLock(PATHS)
        self.channel = ControlChannel(PATHS)
        self.commands = ControlCommands(self.instance, self.channel)

    def timed(self, **changes) -> ControlCommands:
        self.commands.timing = dataclasses.replace(self.commands.timing, **changes)
        return self.commands

    def tearDown(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
        shutil.rmtree(PATHS.data_dir, ignore_errors=True)

    def child(self, code: str = "import time; time.sleep(60)") -> subprocess.Popen:
        process = subprocess.Popen([str(PY), "-c", code], creationflags=subprocess.CREATE_NO_WINDOW)
        self.children.append(process)
        return process

    def test_register_read_unregister(self) -> None:
        self.assertIsNone(self.instance.read())
        mine = self.instance.register()
        self.assertEqual(mine.pid, os.getpid())
        self.assertEqual(self.instance.read(), mine)
        self.instance.unregister()
        self.assertIsNone(self.instance.read())
        self.assertFalse(PATHS.pid_file.exists())

    def test_a_second_recorder_is_refused_and_a_dead_one_is_not_a_blocker(self) -> None:
        other = self.child()
        created = creation_time(other.pid)
        self.assertIsNotNone(created)
        PATHS.pid_file.parent.mkdir(parents=True, exist_ok=True)
        PATHS.pid_file.write_text(json.dumps({"pid": other.pid, "created": created}), encoding="utf-8")
        self.assertIsNone(self.instance.register(), "another live recorder owns the slot")
        other.kill()
        other.wait()
        self.assertIsNone(self.instance.read())
        self.assertIsNotNone(self.instance.register(), "its pid file is stale now")
        self.instance.unregister()

    def test_a_recycled_pid_is_not_mistaken_for_the_recorder(self) -> None:
        other = self.child()
        PATHS.pid_file.parent.mkdir(parents=True, exist_ok=True)
        PATHS.pid_file.write_text(json.dumps({"pid": other.pid, "created": 12345}), encoding="utf-8")
        self.assertIsNone(self.instance.read())
        for bad in ("", "{", '{"pid": "x"}', "[]"):
            PATHS.pid_file.write_text(bad, encoding="utf-8")
            self.assertIsNone(self.instance.read())

    def test_requests(self) -> None:
        self.assertIsNone(self.channel.take_request())
        self.channel.send_request("restart")
        self.assertEqual(PATHS.intent_file.read_text(encoding="utf-8"), "restart")
        self.assertEqual(self.channel.take_request(), "restart")
        self.assertIsNone(self.channel.take_request(), "consumed once")
        PATHS.request_file.write_text("rm -rf", encoding="utf-8")
        self.assertIsNone(self.channel.take_request(), "anything but stop/restart is ignored")
        self.assertFalse(PATHS.request_file.exists())
        with self.assertRaises(ValueError):
            self.channel.send_request("format")

    def test_registering_clears_stale_requests(self) -> None:
        self.channel.send_request("stop")
        self.instance.register()
        self.assertFalse(PATHS.request_file.exists() or PATHS.intent_file.exists())
        self.instance.unregister()

    def test_a_phase_that_cannot_be_written_is_reported_in_the_log(self) -> None:
        from unittest import mock

        self.instance.timing = dataclasses.replace(self.instance.timing, replace_attempts=2, replace_pause=0.01)
        self.instance.register()
        try:
            with mock.patch.object(self.instance, "_write_pid_file", side_effect=OSError("busy")), self.assertLogs("live_recorder", "WARNING") as logged:
                self.instance.set_phase("running")
            self.assertTrue(any("running" in line and "live.pid" in line for line in logged.output), logged.output)
            self.assertEqual(self.instance.read_phase(), "starting", "the old phase is still there")
        finally:
            self.instance.unregister()

    def recorder_code(self, mode: str) -> str:
        return (
            f"import sys, time\nsys.path.insert(0, r'{SANDBOX}')\nfrom live_recorder import control\n"
            "assert control.register_instance()\n"
            "control.set_phase('running')\n"
            "print('up', flush=True)\n"
            "while True:\n"
            f"    r = control.take_request()\n"
            f"    if r and {mode!r} == 'obey':\n"
            "        time.sleep(1); control.unregister_instance(); sys.exit(0)\n"
            "    time.sleep(0.2)\n"
        )

    def test_stop_waits_for_a_graceful_exit(self) -> None:
        recorder = self.child(self.recorder_code("obey"))
        self.assertTrue(wait_until(lambda: self.instance.read() is not None, 20))
        lines: list[str] = []
        started = time.monotonic()
        self.assertEqual(self.timed(graceful_timeout=30).stop(lines.append), 0)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(recorder.wait(10), 0, "it exited by itself, was not killed")
        self.assertTrue(any("остановлен" in line for line in lines), lines)
        self.assertEqual(PATHS.intent_file.read_text(encoding="utf-8"), "stop")

    def test_stop_kills_a_recorder_that_ignores_it_after_the_time_limit(self) -> None:
        recorder = self.child(self.recorder_code("deaf"))
        self.assertTrue(wait_until(lambda: self.instance.read() is not None, 20))
        lines: list[str] = []
        self.assertEqual(self.timed(graceful_timeout=3).stop(lines.append), 0)
        self.assertIsNotNone(recorder.poll() if wait_until(lambda: recorder.poll() is not None, 10) else None)
        self.assertTrue(any("принудительно" in line for line in lines), lines)
        self.assertIsNone(self.instance.read())

    def test_stop_and_restart_when_nothing_runs(self) -> None:
        lines: list[str] = []
        self.assertEqual(self.commands.stop(lines.append), 0)
        self.assertIn("не запущен", lines[-1])
        self.assertEqual(self.timed(new_instance_wait=1).restart(lines.append), NOT_RUNNING_EXIT_CODE)

    def test_restart_without_anybody_to_start_it_again_asks_for_a_new_window(self) -> None:
        self.child(self.recorder_code("obey"))
        self.assertTrue(wait_until(lambda: self.instance.read() is not None, 20))
        lines: list[str] = []
        code = self.timed(graceful_timeout=30, new_instance_wait=2).restart(lines.append)
        self.assertEqual(code, NOT_RUNNING_EXIT_CODE, lines)


class BatchEndToEndTests(unittest.TestCase):
    """The real .bat files: a recorder window started by start.bat, then stop.bat / restart.bat from another window."""

    def setUp(self) -> None:
        shutil.rmtree(SANDBOX / "data", ignore_errors=True)
        (SANDBOX / "mode.txt").write_text("obey", encoding="utf-8")
        self.windows: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        info = pid_info(SANDBOX)
        if info:
            subprocess.run(["taskkill", "/PID", str(info["pid"]), "/T", "/F"], capture_output=True)
        for window in self.windows:
            if window.poll() is None:
                window.kill()
        kill_sandbox_processes(SANDBOX)
        shutil.rmtree(SANDBOX / "data", ignore_errors=True)

    def open_recorder(self) -> tuple[subprocess.Popen, int]:
        window = start_window(SANDBOX)
        self.windows.append(window)
        self.assertTrue(wait_until(lambda: pid_info(SANDBOX) is not None, 60), "the recorder registered itself")
        return window, pid_info(SANDBOX)["pid"]

    def test_stop_bat_closes_both_windows_without_a_key(self) -> None:
        window, pid = self.open_recorder()
        started = time.monotonic()
        result = run_bat(SANDBOX, "stop.bat")
        self.assertEqual(result.returncode, 0, result.text)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(window.wait(30), 0, "the recorder's window closed by itself")
        self.assertIsNone(pid_info(SANDBOX))
        self.assertIn("остановлен", result.text)

    def test_restart_bat_restarts_in_the_same_window(self) -> None:
        window, old_pid = self.open_recorder()
        result = run_bat(SANDBOX, "restart.bat")
        text = result.text
        self.assertEqual(result.returncode, 0, text)
        info = pid_info(SANDBOX)
        self.assertIsNotNone(info)
        self.assertNotEqual(info["pid"], old_pid, "a new process")
        self.assertIsNone(window.poll(), "the very same window is still there, running the new instance")
        self.assertIn("в том же окне", text)
        # and it still obeys
        stopped = run_bat(SANDBOX, "stop.bat")
        self.assertEqual(stopped.returncode, 0)
        self.assertEqual(window.wait(30), 0)

    def test_restart_bat_when_nothing_runs_opens_the_recorder(self) -> None:
        result = run_bat(SANDBOX, "restart.bat")
        self.assertEqual(result.returncode, 0, result.text)
        self.assertTrue(wait_until(lambda: pid_info(SANDBOX) is not None, 60), "a new window started the recorder")
        stopped = run_bat(SANDBOX, "stop.bat")
        self.assertEqual(stopped.returncode, 0)
        self.assertTrue(wait_until(lambda: pid_info(SANDBOX) is None, 20))

    def test_a_second_start_does_not_run_a_second_recorder(self) -> None:
        window, pid = self.open_recorder()
        extra = run_bat(SANDBOX, "start.bat", 40)
        self.assertEqual(pid_info(SANDBOX)["pid"], pid)
        self.assertEqual(extra.returncode, 3, extra.text)
        run_bat(SANDBOX, "stop.bat")
        window.wait(30)

    def test_a_recorder_that_ignores_the_request_is_killed_and_the_window_still_closes(self) -> None:
        (SANDBOX / "mode.txt").write_text("deaf", encoding="utf-8")
        window, pid = self.open_recorder()
        # shorten the graceful limit for the test through the default of ControlTiming in the sandbox copy
        control_path = SANDBOX / "live_recorder" / "control" / "timing.py"
        original = control_path.read_text(encoding="utf-8")
        control_path.write_text(re.sub(r"(?m)^    graceful_timeout: float = .*$", "    graceful_timeout: float = 4.0", original), encoding="utf-8")
        try:
            result = run_bat(SANDBOX, "stop.bat")
        finally:
            control_path.write_text(original, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.text)
        self.assertIn("принудительно", result.text)
        self.assertEqual(window.wait(30), 0, "the window closes by itself even after a forced stop (no pause)")


PROBE_MAIN = '''
import importlib.util, json, sys
print("PROBE " + json.dumps({
    "executable": sys.executable, "prefix": sys.prefix, "base_prefix": sys.base_prefix, "version": list(sys.version_info[:2]),
    "textual": importlib.util.find_spec("textual").origin, "ffmpeg": importlib.util.find_spec("imageio_ffmpeg").origin,
}))
'''


class SandboxInterpreterTests(unittest.TestCase):
    """The sandbox has no project .venv to borrow (a clean clone): start.bat must run the program with the environment that the
    sandbox made for itself, which is the interpreter that runs these tests plus its packages."""

    def test_start_bat_runs_the_program_with_the_interpreter_of_the_tests(self) -> None:
        probe = sandbox_path("live_control_probe")
        build_runtime_sandbox(probe)
        try:
            (probe / "main.py").write_text(PROBE_MAIN, encoding="utf-8")
            result = run_bat(probe, "start.bat", 60.0)
            self.assertEqual(result.returncode, 0, result.text)
            self.assertNotIn("[SETUP]", result.text, "start.bat took the environment as installed: no pip, no new venv")
            line = next(line for line in result.text.splitlines() if line.startswith("PROBE "))
            seen = json.loads(line[len("PROBE "):])
            self.assertEqual(Path(seen["executable"]).resolve(), (probe / ".venv" / "Scripts" / "python.exe").resolve())
            self.assertEqual(Path(seen["prefix"]).resolve(), (probe / ".venv").resolve())
            self.assertEqual(Path(seen["base_prefix"]).resolve(), Path(sys.base_prefix).resolve())
            self.assertEqual(seen["version"], list(sys.version_info[:2]))
            hosts = [Path(name).resolve() for name in host_site_dirs()]
            for module in ("textual", "ffmpeg"):
                self.assertTrue(any(host in Path(seen[module]).resolve().parents for host in hosts), seen[module])
            self.assertTrue((probe / ".venv" / MARKER).is_file())
        finally:
            kill_sandbox_processes(probe)


class ControlKillTests(unittest.TestCase):
    """The last resort of `stop`: `taskkill` is given a time, and what is left of it is judged by looking at the process."""

    setUp, tearDown, timed, child = ControlUnitTests.setUp, ControlUnitTests.tearDown, ControlUnitTests.timed, ControlUnitTests.child

    def test_a_taskkill_that_does_not_return_is_given_up_on_and_the_outcome_is_judged_by_the_process(self) -> None:
        from unittest import mock

        child = self.child()
        from live_recorder.control.instance import Instance

        target = Instance(child.pid, creation_time(child.pid))
        said: list[str] = []
        calls: list[dict] = []

        def hung(command, **kwargs):
            calls.append(kwargs)
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout", 0))

        commands = self.timed(taskkill_timeout=0.7, gone_after_kill=0.4)
        with mock.patch("live_recorder.control.commands.subprocess.run", hung):
            gone = commands._kill(target, said.append, "reason")
        self.assertEqual([call.get("timeout") for call in calls], [0.7], "taskkill is never waited for without a limit")
        self.assertFalse(gone, "the process is still there: the caller reports that it could not be stopped")
        self.assertTrue(said and "reason" in said[0])

    def test_the_default_limits_of_the_kill(self) -> None:
        from live_recorder.control.timing import ControlTiming

        timing = ControlTiming()
        self.assertEqual((timing.taskkill_timeout, timing.gone_after_kill, timing.poll_seconds), (15.0, 10.0, 0.25))

    def test_the_package_offers_what_the_stand_in_programs_call_and_nothing_else(self) -> None:
        from live_recorder import control

        self.assertEqual(
            sorted(name for name in control.__all__ if name[0].islower()),
            ["main", "register_instance", "set_phase", "take_request", "unregister_instance", "write_status"],
        )
        for name in control.__all__:
            self.assertTrue(hasattr(control, name), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
