"""The REAL main.py and dashboard in a real console window (sandbox copy, no Telegram, no rooms), driven by stop.bat / restart.bat."""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness  # noqa: E402  (only its helpers: nothing is built on import)
from batrun import build_runtime_sandbox, kill_sandbox_processes, pid_info, run_bat, sandbox_path, site_env, start_window  # noqa: E402
from harness import wait_until  # noqa: E402

PROJECT = HERE.parent
SANDBOX = sandbox_path("live_real_sandbox")


def build() -> None:
    build_runtime_sandbox(SANDBOX)
    harness.write_sandbox_config(SANDBOX, SANDBOX / "recordings")  # the recordings stay inside, the real Chrome profile is not read
    shutil.copy2(PROJECT / "main.py", SANDBOX / "main.py")
    (SANDBOX / "rooms.json").write_text("[]", encoding="utf-8")
    (SANDBOX / "recordings").mkdir()


def log_text() -> str:
    try:
        return (SANDBOX / "logs" / "live_recorder.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


class RealMainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        build()

    def tearDown(self) -> None:
        kill_sandbox_processes(SANDBOX)

    def test_dashboard_stops_and_restarts_from_outside(self) -> None:
        window = start_window(SANDBOX, site_env())
        self.assertTrue(wait_until(lambda: pid_info(SANDBOX) is not None, 90), "main.py registered itself")
        first = pid_info(SANDBOX)["pid"]
        self.assertTrue(wait_until(lambda: "Monitoring is starting" in log_text(), 60), log_text()[-1500:])

        # restart: the add-room dialog is open (no rooms) - the request must still get through
        started = time.monotonic()
        result = run_bat(SANDBOX, "restart.bat", 120.0, site_env())
        text = result.text
        self.assertEqual(result.returncode, 0, text)
        self.assertLess(time.monotonic() - started, 60)
        second = pid_info(SANDBOX)
        self.assertIsNotNone(second, "the new instance is registered")
        self.assertNotEqual(second["pid"], first)
        self.assertIsNone(window.poll(), "same window, still alive")
        self.assertIn("в том же окне", text)
        self.assertIn("Command received from outside: restart", log_text())

        # stop: both windows close by themselves
        self.assertTrue(wait_until(lambda: log_text().count("Monitoring is starting") >= 2, 60))
        result = run_bat(SANDBOX, "stop.bat", 120.0, site_env())
        text = result.text
        self.assertEqual(result.returncode, 0, text)
        self.assertEqual(window.wait(60), 0, "the dashboard's window closed by itself")
        self.assertIsNone(pid_info(SANDBOX))
        self.assertIn("Command received from outside: stop", log_text())
        self.assertGreaterEqual(log_text().count("The program ended normally"), 2)
        self.assertFalse((SANDBOX / "data" / "control.request").exists())

    def test_a_second_main_py_is_refused(self) -> None:
        window = start_window(SANDBOX, site_env())
        self.assertTrue(wait_until(lambda: pid_info(SANDBOX) is not None, 90))
        result = subprocess.run(
            [str(SANDBOX / ".venv" / "Scripts" / "python.exe"), str(SANDBOX / "main.py")], cwd=SANDBOX, capture_output=True,
            timeout=60, env=site_env(), stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 3, result.stdout.decode("utf-8", "replace") + result.stderr.decode("utf-8", "replace"))
        self.assertIn("уже запущен", result.stdout.decode("utf-8", "replace"))
        result = run_bat(SANDBOX, "stop.bat", 120.0, site_env())
        self.assertEqual(result.returncode, 0, result.text)
        self.assertEqual(window.wait(60), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
