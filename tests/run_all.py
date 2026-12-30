"""Runs every test of the project, one file at a time, and prints a summary: `python tests\\run_all.py [part of a name]`.

The suites build a sandbox copy of the package under the temp folder (their recordings folder is inside it), so
nothing here touches your recordings, rooms.json, config.json or the running program. It takes about ten minutes.

The exit code is 0 only when every selected suite passed. It is not 0 when a suite failed or ran longer than SUITE_TIMEOUT_SECONDS
(that suite is reported as TIMED OUT and its whole process tree is ended), when the words given match no test file, and when
ORDER does not agree with the `test_*.py` files of this folder (a new suite must be added to ORDER by hand).

All the sandboxes live in one folder, `%TEMP%\\live_tests`, and every suite wipes its own sandbox when it starts: two runs
at the same time would trample each other. To run two at once, give each its own folder in the environment variable
LIVE_TEST_SANDBOX (for example `set LIVE_TEST_SANDBOX=%TEMP%\\live_tests_2`); the default is unchanged.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
SUITE_TIMEOUT_SECONDS = 20 * 60  # the slowest suite takes about three minutes: a suite beyond this is stuck, not slow
UTF8_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}  # the suites print Russian text, read as UTF-8 below
ORDER = [
    "test_uploads.py", "test_userbot.py", "test_main.py", "test_app.py", "test_shutdown.py", "test_control.py", "test_real_main.py",
    "test_web.py", "test_settings_window.py", "test_previews.py", "test_streaming.py", "test_disk_guard.py", "test_bot.py", "test_ui_features.py", "test_tui.py", "test_dashboard_keys.py",
    "test_tui_backend.py", "test_units.py", "test_sites_rooms.py",
    "test_i18n.py", "test_i18n_bot.py", "test_i18n_core.py", "test_i18n_stream.py", "test_i18n_tui.py", "test_i18n_web.py",
    "test_tango_fake.py", "test_tango_api.py", "test_tango_resolve.py", "test_tango_probe.py", "test_tango_stream.py", "test_backend_sites.py", "test_tango_app.py",
    "test_run_all.py",
]


class SuiteResult(NamedTuple):
    returncode: int | None  # None: the suite did not finish in time and was ended
    output: str


def order_problems(order: list[str], files: list[str]) -> list[str]:
    """What is wrong with the hand-written list of suites compared with the files in the folder (nothing: an empty list)."""
    problems = [f"{name} is a test file but is not in ORDER: it would never run" for name in sorted(set(files) - set(order))]
    problems += [f"{name} is in ORDER but there is no such file" for name in order if name not in files]
    problems += [f"{name} is in ORDER more than once" for name in sorted({name for name in order if order.count(name) > 1})]
    return problems


def select(order: list[str], wanted: list[str]) -> list[str]:
    """The suites whose name contains one of the given words (all of them when no word is given), in the order of `order`."""
    return [name for name in order if not wanted or any(part in name for part in wanted)]


def end_process_tree(process: subprocess.Popen) -> None:
    """The tests start servers and child programs: ending only the suite's own process would leave them holding its pipes."""
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass
    process.kill()


def run_suite(script: Path, timeout: float) -> SuiteResult:
    with subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                          errors="replace", env=UTF8_ENV) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            end_process_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=30)
            except subprocess.TimeoutExpired:  # a stray process of the suite still holds the pipes: what it printed is lost
                stdout, stderr = "", ""
            return SuiteResult(None, (stderr or "") + (stdout or ""))
    return SuiteResult(process.returncode, (stderr or "") + (stdout or ""))


def main(argv: list[str] | None = None, timeout: float = SUITE_TIMEOUT_SECONDS) -> int:
    wanted = sys.argv[1:] if argv is None else argv
    problems = order_problems(ORDER, sorted(path.name for path in HERE.glob("test_*.py")))
    if problems:
        print(chr(10).join(problems), flush=True)
        return 2
    names = select(ORDER, wanted)
    if not names:
        print(f"no test file matches {' '.join(wanted)!r}; the suites are: {', '.join(ORDER)}", flush=True)
        return 2
    failures = []
    for name in names:
        started = time.monotonic()
        result = run_suite(HERE / name, timeout)
        tail = next((line for line in reversed(result.output.splitlines()) if line.startswith(("OK", "FAILED", "Ran ")) or line.endswith(" OK")), "")
        status = "TIMED OUT" if result.returncode is None else "ok" if result.returncode == 0 else "FAILED"
        print(f"{status:9s} {name:24s} {time.monotonic() - started:6.0f} s  {tail}", flush=True)
        if result.returncode != 0:
            failures.append(name)
            print(result.output[-3000:], flush=True)
    print("all green" if not failures else f"failed: {', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # the output of a failed suite has Russian text in it
    sys.exit(main())
