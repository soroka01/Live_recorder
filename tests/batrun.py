"""Helpers for the tests that run real processes and the .bat files (test_control, test_real_main, test_shutdown).

`harness` builds the in-process sandbox; this module builds a sandbox that can run start.bat / stop.bat / restart.bat: a copy of
the package and the .bat files, and a real virtual environment of its own (so that a process of the test is recognised by the
sandbox's folder name and can be ended). The project has no `.venv` of its own to borrow (a clean clone, CI): the environment is made
by the Python that runs the tests, and the packages that Python has are made visible to it by a .pth file. Nothing here imports
the program.
"""
from __future__ import annotations

import json
import shutil
import site
import subprocess
import sys
import sysconfig
from pathlib import Path

from harness import PROJECT, TEST_LANGUAGE, UTF8_ENV, WORK

HERE = Path(__file__).resolve().parent
PY = Path(sys.executable)  # for the small child processes of a test (`PY -c "..."`): the interpreter that runs the tests
MARKER = ".live-tui-v1"  # what start.bat looks for in the .venv: its dependencies are installed
_venv_template: Path | None = None  # (built once by a suite, copied into each sandbox)


def sandbox_path(name: str) -> Path:
    """The folder of a sandbox of this module's kind, under the root of the tests (LIVE_TEST_SANDBOX moves the root)."""
    return WORK / name


def kill_sandbox_processes(sandbox: Path) -> None:
    """Ends every process whose command line mentions the sandbox's folder (the .bat files, the windows, the recorder)."""
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HERE / "kill_sandbox.ps1"), "-Pattern", str(sandbox)],
        capture_output=True, timeout=60,
    )


def host_site_dirs() -> list[str]:
    """Where the Python that runs the tests keeps its packages (it is a venv of its own or the system's Python)."""
    found = [sysconfig.get_paths()["purelib"], sysconfig.get_paths()["platlib"], *site.getsitepackages()]
    if site.ENABLE_USER_SITE and site.getusersitepackages():
        found.append(site.getusersitepackages())
    return [name for index, name in enumerate(found) if name not in found[:index] and Path(name).is_dir()]


def runtime_venv() -> Path:
    """A virtual environment made by the interpreter that runs the tests, with its packages visible; one per suite run.

    `site.addsitedir` (not a bare path in the .pth file) so that a package installed with a .pth file of its own works too."""
    global _venv_template
    if _venv_template is not None and (_venv_template / "Scripts" / "python.exe").is_file():
        return _venv_template
    template = WORK / "batrun_venv"
    subprocess.run([sys.executable, "-m", "venv", "--clear", "--without-pip", str(template)], check=True, capture_output=True, timeout=300)
    pth = "\n".join(f"import site; site.addsitedir({name!r})" for name in host_site_dirs()) + "\n"
    (template / "Lib" / "site-packages" / "live_tests_host.pth").write_text(pth, encoding="utf-8")
    (template / MARKER).write_text("ready", encoding="utf-8")
    _venv_template = template
    return template


def build_runtime_sandbox(sandbox: Path) -> None:
    """A fresh folder with the package, the three .bat files and a venv that start.bat accepts; the caller adds main.py."""
    kill_sandbox_processes(sandbox)
    shutil.rmtree(sandbox, ignore_errors=True)
    sandbox.mkdir(parents=True)
    shutil.copytree(PROJECT / "live_recorder", sandbox / "live_recorder", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("start.bat", "stop.bat", "restart.bat"):
        shutil.copy2(PROJECT / name, sandbox / name)
    shutil.copytree(runtime_venv(), sandbox / ".venv")
    (sandbox / "requirements.txt").write_text("", encoding="utf-8")
    (sandbox / "config.json").write_text(json.dumps({"language": TEST_LANGUAGE}), encoding="utf-8")  # (the language of the processes the test starts)


def pid_info(sandbox: Path) -> dict | None:
    """The contents of the sandbox's data\\live.pid, or None while there is none."""
    try:
        return json.loads((sandbox / "data" / "live.pid").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Result:
    def __init__(self, returncode: int, output: bytes) -> None:
        self.returncode = returncode
        self.stdout = output

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", "replace")


def run_bat(sandbox: Path, name: str, timeout: float = 90.0, env: dict[str, str] | None = None) -> Result:
    """Output goes to a file, not a pipe: a window opened by the .bat must not keep a pipe open and hang the test."""
    log = sandbox.parent / f"{sandbox.name}_{name}.txt"
    with log.open("wb") as handle:
        completed = subprocess.run(
            ["cmd", "/c", str(sandbox / name)], cwd=sandbox, stdout=handle, stderr=subprocess.STDOUT, timeout=timeout,
            stdin=subprocess.DEVNULL, env=env,
        )
    return Result(completed.returncode, log.read_bytes())


def start_window(sandbox: Path, env: dict[str, str] | None = None) -> subprocess.Popen:
    """start.bat in its own console window, like a double click."""
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 7  # SW_SHOWMINNOACTIVE: a console of its own, but out of the user's way
    return subprocess.Popen(
        ["cmd", "/c", str(sandbox / "start.bat")], cwd=sandbox, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=info, env=env,
    )


def site_env() -> dict[str, str]:
    """The environment for the real main.py in a sandbox (the packages come from the .pth file of its .venv, not from here)."""
    return dict(UTF8_ENV)
