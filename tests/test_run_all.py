"""`run_all.py`, the runner of the suites: a filter that matches nothing, the check of ORDER against the test files, the time limit of
one suite. It runs tiny stand-in suites made in a temporary folder, never the real ones."""
from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_all

PASSING = "print('Ran 1 test in 0.001s'); print('OK')\n"
FAILING = "import sys; print('boom'); sys.exit(1)\n"
# A suite that starts a child program (as the real suites do: servers, ffmpeg) and then hangs. The child holds the suite's pipes.
HANGING = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "import pathlib; pathlib.Path(__file__).with_name('child.pid').write_text(str(child.pid))\n"
    "print('started', flush=True)\n"
    "time.sleep(120)\n"
)


def is_running(pid: int) -> bool:
    listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True).stdout  # in the console's code page
    return str(pid).encode() in listing.split()


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def suites(self, **scripts: str) -> None:
        """Test files in the stand-in folder (`name=source`, written as `name.py`), listed in ORDER in the given order."""
        for name, source in scripts.items():
            (self.folder / f"{name}.py").write_text(source, encoding="utf-8")

    def run_main(self, wanted: list[str], order: list[str] | None = None, timeout: float = 60) -> tuple[int, str]:
        order = [f"{path.name}" for path in sorted(self.folder.glob("test_*.py"))] if order is None else order
        out = io.StringIO()
        with mock.patch.object(run_all, "HERE", self.folder), mock.patch.object(run_all, "ORDER", order), contextlib.redirect_stdout(out):
            code = run_all.main(wanted, timeout)
        return code, out.getvalue()

    def test_the_real_order_agrees_with_the_test_files(self) -> None:
        files = sorted(path.name for path in run_all.HERE.glob("test_*.py"))
        self.assertEqual(run_all.order_problems(run_all.ORDER, files), [])
        self.assertIn("test_run_all.py", run_all.ORDER)

    def test_order_problems_name_the_file_and_the_kind_of_error(self) -> None:
        self.assertEqual(run_all.order_problems(["test_a.py", "test_b.py"], ["test_a.py", "test_b.py"]), [])
        problems = run_all.order_problems(["test_a.py", "test_ghost.py", "test_a.py"], ["test_a.py", "test_new.py"])
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(any("test_new.py" in line and "not in ORDER" in line for line in problems), problems)
        self.assertTrue(any("test_ghost.py" in line and "no such file" in line for line in problems), problems)
        self.assertTrue(any("test_a.py" in line and "more than once" in line for line in problems), problems)

    def test_select_keeps_the_order_and_all_without_words(self) -> None:
        order = ["test_uploads.py", "test_web.py", "test_i18n_web.py"]
        self.assertEqual(run_all.select(order, []), order)
        self.assertEqual(run_all.select(order, ["web"]), ["test_web.py", "test_i18n_web.py"])
        self.assertEqual(run_all.select(order, ["uploads", "i18n"]), ["test_uploads.py", "test_i18n_web.py"])
        self.assertEqual(run_all.select(order, ["nothing"]), [])

    def test_a_filter_that_matches_nothing_is_an_error_and_runs_nothing(self) -> None:
        self.suites(test_a=PASSING)
        code, output = self.run_main(["zzz"])
        self.assertNotEqual(code, 0)
        self.assertIn("no test file matches 'zzz'", output)
        self.assertNotIn("all green", output)

    def test_passing_suites_exit_zero_and_a_failing_one_does_not(self) -> None:
        self.suites(test_a=PASSING, test_b=PASSING)
        code, output = self.run_main([])
        self.assertEqual(code, 0, output)
        self.assertIn("all green", output)
        self.suites(test_c=FAILING)
        code, output = self.run_main(["_c"])
        self.assertEqual(code, 1, output)
        self.assertIn("failed: test_c.py", output)
        self.assertIn("boom", output)

    def test_a_test_file_missing_from_order_stops_the_run_before_any_suite(self) -> None:
        self.suites(test_a=PASSING, test_new="import pathlib; pathlib.Path(__file__).with_name('ran.txt').write_text('x')\n")
        code, output = self.run_main([], order=["test_a.py"])
        self.assertNotEqual(code, 0)
        self.assertIn("test_new.py", output)
        self.assertFalse((self.folder / "ran.txt").exists())

    def test_a_name_in_order_without_a_file_stops_the_run(self) -> None:
        self.suites(test_a=PASSING)
        code, output = self.run_main([], order=["test_a.py", "test_ghost.py"])
        self.assertNotEqual(code, 0)
        self.assertIn("test_ghost.py", output)
        self.assertNotIn("all green", output)

    def test_a_suite_over_the_limit_is_timed_out_and_its_child_program_is_ended(self) -> None:
        self.suites(test_hang=HANGING)
        started = time.monotonic()
        result = run_all.run_suite(self.folder / "test_hang.py", 5)
        self.assertLess(time.monotonic() - started, 40, "the pipes held by the child program must not keep the runner waiting")
        self.assertIsNone(result.returncode)
        pid_file = self.folder / "child.pid"
        self.assertTrue(pid_file.exists(), "the suite did not get to start its child program in time")
        child = int(pid_file.read_text())
        deadline = time.monotonic() + 10
        while is_running(child) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(is_running(child), "the child program of the suite is still running")

    def test_main_reports_a_timed_out_suite_and_goes_on(self) -> None:
        self.suites(test_a_hang="import time; time.sleep(120)\n", test_b=PASSING)
        code, output = self.run_main([], timeout=2)
        self.assertEqual(code, 1, output)
        self.assertRegex(output, r"(?m)^TIMED OUT +test_a_hang\.py")
        self.assertRegex(output, r"(?m)^ok +test_b\.py", "the next suite still runs")
        self.assertIn("failed: test_a_hang.py", output)


if __name__ == "__main__":
    unittest.main(verbosity=1)
