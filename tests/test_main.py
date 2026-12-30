import os, sys, tempfile, shutil, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h
SANDBOX = h.build_sandbox()
shutil.copy(h.PROJECT / "main.py", SANDBOX / "main.py")
import main as live_main
from live_recorder.core.paths import DEFAULT_OUTPUT_DIR, AppPaths, safe_name
from live_recorder.app import Application
from live_recorder.core.settings import AppSettings
from live_recorder.rooms import Room, RoomStore

base = Path(tempfile.mkdtemp())
store = RoomStore(base / "rooms.json")
cases = {}
# 1. no config.json -> uploads disabled, recording unaffected
def uploads_of(config: Path):
    """What main() does with a config file: sign in (console), then build the Application; the uploader is its part."""
    settings = AppSettings.load(config)
    access = live_main.sign_in_to_telegram(settings.uploads, h.paths())
    return Application(h.paths(), settings, store, access).uploads


service = uploads_of(base / "none.json")
cases["no config"] = (service.view().state, service.view().note)
# 2. enabled but no credentials -> not configured
(base / "c.json").write_text(json.dumps({"telegram": {"enabled": True, "chat_id": -1001, "api_id": None, "api_hash": ""}}), encoding="utf-8")
service = uploads_of(base / "c.json")
cases["no credentials"] = (service.view().state, service.view().note[:40])
# 3. explicitly disabled
(base / "d.json").write_text(json.dumps({"telegram": {"enabled": False}}), encoding="utf-8")
service = uploads_of(base / "d.json")
cases["disabled"] = (service.view().state, service.view().note)
for k, v in cases.items():
    print(k, "->", v)
assert cases["no config"][0] == "disabled" and cases["no credentials"][0] == "not_configured" and cases["disabled"][0] == "disabled"


# AppPaths: exactly the locations the program has always used
root = Path(tempfile.mkdtemp())
paths = AppPaths.locate(root)
expected = {
    "root": root, "rooms_file": root / "rooms.json", "settings_file": root / "config.json", "data_dir": root / "data",
    "journal_file": root / "data" / "uploads.sqlite3", "activity_file": root / "data" / "activity.json",
    "preview_dir": root / "data" / "previews", "tmp_dir": root / "data" / "tmp", "bot_state_file": root / "data" / "bot.json",
    "pid_file": root / "data" / "live.pid", "request_file": root / "data" / "control.request",
    "intent_file": root / "data" / "exit.intent", "shutdown_status_file": root / "data" / "shutdown.json",
    "log_dir": root / "logs", "log_file": root / "logs" / "live_recorder.log", "fault_log_file": root / "logs" / "faulthandler.log",
}
for name, path in expected.items():
    assert getattr(paths, name) == path, (name, getattr(paths, name), path)
assert DEFAULT_OUTPUT_DIR == Path("recordings")
assert paths.output_root == root / "recordings", paths.output_root  # no config.json: next to main.py, not at a personal place
# the default is taken from the folder that holds the package, never from the current directory
here = os.getcwd()
os.chdir(tempfile.gettempdir())
try:
    program_folder = Path(live_main.__file__).resolve().parent
    assert AppPaths.at().root == program_folder and AppPaths.at().output_root == program_folder / "recordings", AppPaths.at()
finally:
    os.chdir(here)
# an AppPaths made by hand: a relative recordings folder hangs off the root, an absolute one stays as it is
elsewhere = Path(tempfile.mkdtemp())
assert AppPaths(root).output_root == root / "recordings"
assert AppPaths(root, Path("rec")).output_root == root / "rec" and AppPaths(root, elsewhere).output_root == elsewhere
# the recordings folder: set in config.json, or the default when the value is missing, broken or not a string
for text, wanted in (
    (json.dumps({"output_root": str(root / "rec")}), root / "rec"),
    (json.dumps({"output_root": str(elsewhere)}), elsewhere),  # an absolute path may lead anywhere, even to another disk
    (json.dumps({"output_root": "rec2"}), root / "rec2"),  # a relative path is taken from the folder with main.py
    (json.dumps({"output_root": "sub/rec3"}), root / "sub" / "rec3"),
    (json.dumps({"output_root": " ./rec4 "}), root / "rec4"),
    (json.dumps({"auth": {}}), root / "recordings"),
    (json.dumps(["not", "an", "object"]), root / "recordings"),
    ("{nope", root / "recordings"),
):
    (root / "config.json").write_text(text, encoding="utf-8")
    assert AppPaths.locate(root).output_root == wanted, (text, AppPaths.locate(root).output_root)
# a value that is there but is no path is refused with a message, the recordings never silently go to the default disk
for value in (5, "  ", "", None, [], {}, True, ["D:/x"]):
    (root / "config.json").write_text(json.dumps({"output_root": value}), encoding="utf-8")
    try:
        AppPaths.locate(root)
    except ValueError as exc:
        assert "output_root" in str(exc) and "config.json" in str(exc), exc
    else:
        raise AssertionError(f"output_root={value!r} must be refused")
    # `at` does not read the file at all: the control files do not depend on where the recordings go
    assert AppPaths.at(root) == AppPaths(root) and AppPaths.at(root).pid_file == root / "data" / "live.pid"
# and main() ends with code 1 and says so, before anything is started
sandbox_config = SANDBOX / "config.json"
saved_config = sandbox_config.read_text(encoding="utf-8")
sandbox_config.write_text(json.dumps({"language": "ru", "output_root": 5}), encoding="utf-8")
import contextlib, io
err = io.StringIO()
import subprocess
try:
    with contextlib.redirect_stderr(err):
        code = live_main.main()
    # Whatever is wrong in config.json, a fresh interpreter can import the control package (nothing is read at import) ...
    # The child talks to us in UTF-8 whatever the console of the environment is (a plain Windows console is not UTF-8).
    run_in_sandbox = dict(cwd=SANDBOX, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=h.UTF8_ENV)
    imported = subprocess.run([sys.executable, "-c", "import live_recorder.control; print('imported')"], **run_in_sandbox)
    # ... stop.bat / restart.bat can still talk to a recorder (here: none runs) ...
    stopped = subprocess.run([sys.executable, "-m", "live_recorder.control", "stop"], **run_in_sandbox)
    # ... and python main.py gives the friendly message, not a traceback.
    started = subprocess.run([sys.executable, "main.py"], **run_in_sandbox)
finally:
    sandbox_config.write_text(saved_config, encoding="utf-8")
assert code == 1 and "output_root" in err.getvalue(), (code, err.getvalue())
assert not (SANDBOX / "data" / "live.pid").exists(), "nothing was registered or started"
assert imported.returncode == 0 and imported.stdout.strip() == "imported" and not imported.stderr, (imported.returncode, imported.stderr[-500:])
assert stopped.returncode == 0 and "не запущен" in stopped.stdout and not stopped.stderr, (stopped.returncode, stopped.stdout, stopped.stderr[-500:])
assert started.returncode == 1 and "Traceback" not in started.stderr, (started.returncode, started.stderr[-500:])
assert started.stderr.startswith("Ошибка:") and "output_root" in started.stderr, started.stderr[-500:]
print("BAD OUTPUT_ROOT OK")
# a device name of Windows is not a folder name
for reserved, wanted_name in (("nul", "_nul"), ("CON", "_CON"), ("com1", "_com1"), ("Lpt9", "_Lpt9"), ("aux.txt", "_aux.txt"), ("NUL.", "_NUL")):
    assert safe_name(reserved) == wanted_name, (reserved, safe_name(reserved))
assert safe_name("console") == "console" and safe_name("com10") == "com10" and safe_name("Bravo demo03") == "Bravo demo03"
# a room's folder: the name made safe for the file system
sandbox_paths = AppPaths(root, root / "rec")
assert sandbox_paths.room_dir(Room("demo03", "Ana:s/tasia?")) == root / "rec" / "Ana_s_tasia_ demo03"
assert sandbox_paths.room_dir(Room("demo03", "Bob.")) == root / "rec" / "Bob demo03"
assert sandbox_paths.room_dir(Room("demo03", "")) == root / "rec" / "demo03"
assert safe_name("...") == "room" and safe_name('a<b>c|d"e') == "a_b_c_d_e"
# the package of the paths needs nothing else of live_recorder, so that anything can import it
import subprocess
probe = subprocess.run(
    [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import live_recorder.core.paths; print(sorted(m for m in sys.modules if m.startswith('live_recorder')))", str(SANDBOX)],
    capture_output=True, text=True, check=True, env=h.UTF8_ENV,
)
assert probe.stdout.strip() == "['live_recorder', 'live_recorder.core', 'live_recorder.core.paths']", probe.stdout
print("PATHS OK")
# so does the whole of core: nothing in it reaches for the rest of the program (but the language: i18n imports nothing itself)
probe = subprocess.run(
    [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import live_recorder.core.paths, live_recorder.core.settings, live_recorder.core.logging_setup, live_recorder.core.exit_protocol, live_recorder.core.process, live_recorder.core.http; print(sorted(m for m in sys.modules if m.startswith('live_recorder') and not m.startswith('live_recorder.core')))", str(SANDBOX)],
    capture_output=True, text=True, check=True, env=h.UTF8_ENV,
)
assert probe.stdout.strip() == "['live_recorder', 'live_recorder.i18n']", probe.stdout
print("CORE IMPORT OK")
# the control package is imported by the command line and by stand-ins of main.py: only parts of core and the standard library
probe = subprocess.run(
    [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import live_recorder.control; print(sorted(m for m in sys.modules if m.startswith('live_recorder')))", str(SANDBOX)],
    capture_output=True, text=True, check=True, env=h.UTF8_ENV,
)
wanted = [
    "live_recorder", "live_recorder.control", "live_recorder.control.channel", "live_recorder.control.commands", "live_recorder.control.instance",
    "live_recorder.control.timing", "live_recorder.core", "live_recorder.core.atomic", "live_recorder.core.exit_protocol", "live_recorder.core.logging_setup", "live_recorder.core.paths", "live_recorder.core.process",
    "live_recorder.i18n",  # (the language of the command line: read from config.json by main())
]
assert probe.stdout.strip() == str(wanted), probe.stdout
print("CONTROL IMPORT OK")
print("MAIN OK")
