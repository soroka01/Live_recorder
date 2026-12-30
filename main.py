"""Live Recorder: start it with start.bat. Takes the single-instance lock, signs in to Telegram in the plain console, then
runs the dashboard (the services run beside it) and exits with the code that start.bat reads."""
from __future__ import annotations

import faulthandler
import sys

from live_recorder.app import Application
from live_recorder.control.channel import RESTART_EXIT_CODE
from live_recorder.control.instance import InstanceLock
from live_recorder.core.errors import message_of
from live_recorder.core.logging_setup import LOG, setup_logging
from live_recorder.core.paths import AppPaths
from live_recorder.core.settings import AppSettings, UploadSettings
from live_recorder.delivery.telegram_credentials import UserbotAccess, load_userbot_access
from live_recorder.delivery.telegram_login import sign_in_if_needed
from live_recorder.i18n import init_from_config_file, localize, tr
from live_recorder.rooms import RoomStore
from live_recorder.tui.app import LiveRecorderApp

_FAULT_LOG = None  # kept open for the whole process so faulthandler can write to it


def sign_in_to_telegram(settings: UploadSettings, paths: AppPaths) -> UserbotAccess:
    """Sign in to Telegram (QR) in the plain console, before the dashboard owns the terminal. Returns what the uploader
    signs in with (no user settings: no uploads) and the note that tells why."""
    access = UserbotAccess(None, settings.note)
    if settings.enabled:
        access = load_userbot_access(settings, paths)
        if access.user_settings is not None:
            print(tr("Checking the Telegram sign-in…"), flush=True)
            # Without a console nobody can scan a QR code: do not hold the recording back waiting for one.
            interactive = bool(sys.stdin and sys.stdin.isatty())
            signed_in, text = sign_in_if_needed(access.user_settings, attempts=10 if interactive else 0)
            if signed_in:
                print(tr("Telegram: signed in as {text}", text=text), flush=True)
            else:
                print(tr("Telegram: {text}. Recording works; uploading will start after you sign in.", text=text), flush=True)
        else:
            print(tr("Telegram: {text}. Uploading is off; recording works.", text=access.note), flush=True)
    return access


def _run(paths: AppPaths, instance: InstanceLock) -> int:
    global _FAULT_LOG
    paths.log_dir.mkdir(parents=True, exist_ok=True)
    # A native crash otherwise leaves no trace at all.
    _FAULT_LOG = open(paths.fault_log_file, "a", buffering=1, encoding="utf-8")
    faulthandler.enable(file=_FAULT_LOG, all_threads=True)
    try:
        store = RoomStore(paths.rooms_file)
    except RuntimeError as exc:
        LOG.error("%s", localize(message_of(exc), "en"))
        print(tr("Error: {error}", error=exc), file=sys.stderr)
        return 1
    LOG.info("Rooms loaded: %d", len(store.snapshot()))
    settings = AppSettings.load(paths.settings_file)
    access = sign_in_to_telegram(settings.uploads, paths)
    application = Application(paths, settings, store, access, instance=instance)
    app = LiveRecorderApp(application)
    try:
        app.run()
    except Exception:
        LOG.exception("The console ended with an error")
        raise
    finally:
        application.finish_in_console()
    LOG.info("The program ended normally")
    code = int(app.return_code or 0)
    if code == RESTART_EXIT_CODE:
        print(tr("Live Recorder is restarting…"), flush=True)
    else:
        print(tr("Live Recorder stopped. Recordings are saved in {folder}", folder=paths.output_root))
    return code


def main() -> int:
    # First of all: the language of config.json, so that even the first error (a broken config.json) is printed in it.
    init_from_config_file(AppPaths.at().settings_file)
    try:
        paths = AppPaths.locate()
    except ValueError as exc:  # config.json says something about the recordings folder that cannot be used
        print(tr("Error: {error}", error=exc), file=sys.stderr)
        return 1
    instance = InstanceLock(paths)
    if instance.register() is None:
        # Logging starts only for the instance that runs: a refused second one must not touch the live rotating log.
        other = instance.read()
        where = f" (PID {other.pid})" if other else ""
        print(tr("Live Recorder is already running{where}. Not starting a second instance.", where=where), flush=True)
        return 3
    setup_logging(paths)
    try:
        return _run(paths, instance)
    finally:
        instance.unregister()


if __name__ == "__main__":
    sys.exit(main())
