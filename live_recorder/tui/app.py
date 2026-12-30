from __future__ import annotations

import asyncio
import contextlib
import threading
import webbrowser
from collections.abc import Callable
from datetime import datetime
from typing import Any

from rich.markup import escape
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Static

from ..app import Application
from ..backend import ActionError
from ..control.channel import RESTART_EXIT_CODE
from ..core.exit_protocol import SHUTDOWN_TIMEOUT
from ..core.logging_setup import LOG
from ..core.vocabulary import KIND_RECORDING, KINDS_ONLINE, KINDS_RECORDED
from ..i18n import mark, process_text, tr
from ..rooms import Room
from ..state import classify
from .backlog import BacklogDialog
from .formats import RUSSIAN_KEYS, telegram_bar
from .room_table import RoomTable
from .screens import AddRoomScreen, AddTango, ConfirmScreen, ShutdownScreen, translate_bindings


class LiveRecorderApp(App[None]):
    """Full-screen terminal dashboard for Live Recorder."""

    CSS_PATH = "live_recorder.tcss"
    TITLE = "Live Recorder"
    SUB_TITLE = mark("automatic broadcast recording")
    # Mouse text selection is not needed, and Ctrl+C with a selection runs Textual's copy action (it crashed the
    # dashboard on a click in the title) instead of the graceful quit.
    ALLOW_SELECT = False
    # The descriptions are English here: the class is built when the module is imported, before the language of the program
    # is known to be set; every instance translates its own copy of them (`translate_bindings`).
    BINDINGS = [
        Binding("ctrl+c", "request_quit", show=False, priority=True),
        Binding("a", "add_room", mark("Add")),
        Binding("s", "start_room", mark("Start")),
        Binding("x", "stop_room", mark("Stop")),
        Binding("b", "open_stream", mark("Browser")),
        Binding("w", "open_site", mark("Dashboard")),
        Binding("r", "check_selected", mark("Check")),
        Binding("delete", "remove_room", mark("Remove")),
        Binding("i", "import_rooms", mark("Import")),
        Binding("o", "open_recordings", mark("Recordings")),
        Binding("u", "send_backlog", mark("Backlog")),
        Binding("p", "toggle_pause", mark("Pause rec.")),
        Binding("q", "request_quit", mark("Quit")),
    ]

    def __init__(self, application: Application) -> None:
        super().__init__()
        translate_bindings(self)
        self.sub_title = tr(self.SUB_TITLE)
        self.application = application
        self.last_event: datetime | None = None
        self.shutting_down = False
        self.exit_code_requested = 0  # RESTART_EXIT_CODE when restart.bat asked: start.bat then runs the program again
        self._quit_dialog_open = False
        self.backlog = BacklogDialog(self, self.application.uploads)

    def compose(self) -> ComposeResult:
        with Vertical(id="page"):
            with Horizontal(id="topbar"):
                with Vertical(id="brand"):
                    yield Static("LIVE [b]RECORDER[/b]", id="title")
                    yield Static(tr("Broadcasts are found and recorded automatically"), id="subtitle")
                yield Static("", id="summary")
            yield Static(self.application.cookies.status(), id="cookie-status")
            yield Static("", id="telegram-status")
            yield RoomTable(self.application.store, self.application.monitor, self.application.backend, id="rooms")
            with Horizontal(id="toolbar"):
                yield Button(tr("Add"), id="add", variant="primary")
                yield Button(tr("Start"), id="start")
                yield Button(tr("Stop"), id="stop")
                yield Button(tr("Browser"), id="stream")
                yield Button(tr("Check"), id="check")
                yield Button(tr("Recordings"), id="open")
                yield Button(tr("Import"), id="import")
                yield Button(tr("Backlog"), id="backlog")
                yield Button(tr("Remove"), id="remove", variant="error")
            yield Static(tr("Monitoring is starting…"), id="activity")
        yield Footer()

    @property
    def table(self) -> RoomTable:
        return self.query_one("#rooms", RoomTable)

    def on_mount(self) -> None:
        self._rebuild_table()
        self._seed_activity()
        self.run_worker(self.application.cookies.get, thread=True, name="chrome-cookies")
        # Before anything records: "starting" must mean "holds no recordings" (stop.bat ends such a program quickly).
        # The dashboard's first tick, half a second away, reads requests from stop.bat and restart.bat.
        self.application.instance.set_phase("running")
        self.application.start_services(self._report_bot)
        self._show_services()
        self.set_interval(0.5, self._refresh_dashboard)
        if not self.application.store.snapshot():
            self.call_after_refresh(self.action_add_room)

    # --- what the started services show on the screen --------------------
    def _show_services(self) -> None:
        """The site's address in the subtitle and the notes about the settings. (The log has all of them, see Application; the
        note about the uploads is in the Telegram bar and the note of a bot that is off is told here.)"""
        web = self.application.web
        if web is not None:
            self.query_one("#subtitle", Static).update(
                tr("Broadcasts are found and recorded automatically · dashboard {url}  (W to open)", url=web.url)
            )
        elif self.application.settings.web.enabled:
            self.notify(tr("The dashboard is not running: the ports are in use (details are in the log)"), severity="warning", markup=False)
        bot_settings = self.application.settings.bot
        if not bot_settings.enabled and bot_settings.note:
            self.notify(tr("Telegram bot is off: {note}", note=bot_settings.note), severity="warning", markup=False)
        settings = self.application.settings
        for note in (settings.auth.note, settings.web.note, bot_settings.warning, settings.disk.note):
            if note:
                self.notify(note, severity="warning", markup=False)

    def _report_bot(self, text: str, level: str) -> None:
        """The bot's own thread tells the screen about its state."""
        with contextlib.suppress(Exception):
            self.call_from_thread(
                self.notify, tr("Telegram bot: {text}", text=text), severity=level if level != "info" else "information", markup=False
            )

    def action_open_site(self) -> None:
        if self._ui_blocked():
            return
        web = self.application.web
        if web is None:
            self.notify(tr("The dashboard is off or not running"), severity="warning", markup=False)
        elif not web.open_in_browser():
            self.notify(tr("Could not open the browser. Dashboard address: {url}", url=web.url), severity="error", markup=False)

    # --- rendering -------------------------------------------------------
    def _cursor_key(self) -> str | None:
        return self.table.cursor_key()

    def _rebuild_table(self) -> None:
        self.table.rebuild()
        self._update_summary()

    def _refresh_dashboard(self) -> None:
        if not self.is_running:
            # Textual clears `is_running` first thing in its teardown, then removes the widgets and only afterwards stops the
            # timers: a tick in that gap finds no widgets left (NoMatches), and an exception in a timer makes the app end
            # with return code 1. `exit()` already makes Textual skip the ticks, but a teardown without it (a crash, the test
            # pilot) does not.
            return
        self._poll_control()
        self.query_one("#cookie-status", Static).update(self.application.cookies.status())
        self._update_telegram_bar()
        if self.table.refresh_cells():  # a room came, went or changed its place: the rows were rebuilt
            self._update_summary()
            return
        events = self.application.monitor.events_since(self.last_event)
        if events:
            changed_at, room_name, status = events[-1]
            self.last_event = changed_at
            self.query_one("#activity", Static).update(
                f"[dim]{changed_at:%H:%M:%S}[/dim]  [b]{escape(room_name)}[/b]  ·  {escape(process_text(status))}"
            )
        self._update_summary()

    def _update_telegram_bar(self) -> None:
        panel = self.query_one("#telegram-status", Static)
        level, text = telegram_bar(self.application.uploads.view())
        for name in ("ok", "warn", "bad"):
            panel.set_class(name == level, name)
        panel.update(text)

    def _update_summary(self) -> None:
        rooms = self.application.store.snapshot()
        kinds = [classify(room, self.application.monitor.status_for(room)) for room in rooms]
        recording = sum(kind in KINDS_RECORDED for kind in kinds)
        online = sum(kind in KINDS_ONLINE for kind in kinds)
        off = sum(not room.enabled for room in rooms)
        parked = tr("   Off [b #6f7f91]{off}[/]", off=off) if off else ""
        holds = ""
        if self.application.pause.paused:
            holds += tr("   [b #ffb454]recording paused[/]")
        if self.application.disk_guard.low:
            holds += tr("   [b #ff6b6b]low disk space: recording suspended[/]")
        elif self.application.disk_guard.favorites_only:
            holds += tr("   [b #ffb454]low disk space: recording favorites only[/]")
        self.query_one("#summary", Static).update(
            tr(
                "Recording [b #ff4f87]{recording}[/]   Online [b #ffb454]{online}[/]   Rooms [b #d7e1ea]{rooms}[/]{parked}{holds}",
                recording=recording, online=online, rooms=len(rooms), parked=parked, holds=holds,
            )
        )

    def _cursor_room(self) -> Room | None:
        """The room under the cursor, found by the row's key (the table may lag the list by a refresh); says nothing."""
        key = self._cursor_key()
        return None if key is None else next((item for item in self.application.store.snapshot() if item.key == key), None)

    def _selected_room(self) -> Room | None:
        """The room under the cursor; tells the user why there is none."""
        if self._cursor_key() is None:
            self.notify(tr("The room list is empty"), severity="warning")
            return None
        room = self._cursor_room()
        if room is None:
            self.notify(tr("This room has already been removed from the list"), severity="warning")
        return room

    def _refused(self, exc: ActionError, title: str = "", severity: str = "warning") -> None:
        """The backend said no (a room removed meanwhile, the exit has begun, ...): its words go to the user."""
        self.notify(str(exc), title=title, severity=severity, markup=False)  # type: ignore[arg-type]

    def _seed_activity(self) -> None:
        """The history of new rooms is looked up on disk by a worker thread: the order of the rows needs it, the screen must not wait."""
        self.run_worker(self.application.backend.seed_activity, thread=True, name="activity-seed", exit_on_error=False)

    # --- actions ---------------------------------------------------------
    # The room list is changed only through the backend: the one lock for every change, the state cache, the pictures.
    def action_add_room(self) -> None:
        self.push_screen(AddRoomScreen(), self._room_added)

    def _room_added(self, room: Room | AddTango | None) -> None:
        if room is None:
            return
        if isinstance(room, AddTango):
            self._add_tango(room)
            return
        # (the add makes the room's folder and writes rooms.json: disk work, so not on the loop)
        self.run_worker(lambda: self._add_work(room), thread=True, name="room-add", exit_on_error=False)

    def _add_work(self, room: Room) -> None:
        """On a worker thread: add a Bigo room, then tell the loop the result (a refusal of the backend or a failure)."""
        try:
            message = self.application.backend.add_room(room.room_id, room.name)
        except ActionError as exc:
            self._to_loop(self._refused, exc)
            return
        except Exception as exc:  # the worker must always answer: a silent failure would leave the user waiting
            LOG.exception("Could not add the room")
            self._to_loop(self.notify, tr("Could not add: {error}", error=type(exc).__name__), severity="warning", markup=False)
            return
        self._to_loop(self._room_ready, message)

    def _to_loop(self, callback: Callable[..., object], *args: Any, **kwargs: Any) -> None:
        """From a thread that is not the loop's: run `callback` on the loop. Nothing when the exit has begun, and a loop that has
        stopped or a call that is cancelled is not an error of this thread."""
        if self.shutting_down:
            return
        try:
            self.call_from_thread(lambda: callback(*args, **kwargs))
        except (Exception, asyncio.CancelledError) as exc:
            LOG.debug("A result was not shown (%s): %s", getattr(callback, "__name__", "callback"), type(exc).__name__)

    def _room_ready(self, message: str) -> None:
        self._seed_activity()
        self._rebuild_table()
        self.notify(message, title=tr("Room ready"), markup=False)

    def _add_tango(self, request: AddTango) -> None:
        """A Tango link or name is looked up on the site (seconds, up to ~40): a thread does it, the loop stays free. The thread is a
        daemon (as the bot's `bot-add`): a Textual worker thread is waited for at exit, so quitting during a lookup would hang."""
        self.notify(tr("Looking up the streamer on Tango…"), title=tr("Adding"), markup=False)
        threading.Thread(target=self._add_tango_work, args=(request,), name="tango-add", daemon=True).start()

    def _add_tango_work(self, request: AddTango) -> None:
        """On the lookup thread: the add (the backend resolves before it takes its lock), then the result goes to the loop."""
        try:
            outcome: tuple[str, str] = (self.application.backend.add_room(request.text, request.name), "")
        except ActionError as exc:
            outcome = ("", str(exc))
        except Exception as exc:  # the worker must always answer: a silent failure would leave the user waiting
            LOG.exception("Could not add the Tango room")
            outcome = ("", tr("Could not add: {error}", error=type(exc).__name__))
        finally:
            self.application.backend.release_lookup_thread()
        self._to_loop(self._tango_added, *outcome)  # (nothing when the exit has begun while the site was being asked)

    def _tango_added(self, message: str, error: str) -> None:
        if error:
            self.notify(error, title=tr("Adding"), severity="warning", markup=False)
            return
        self._room_ready(message)

    def action_remove_room(self) -> None:
        room = self._selected_room()
        if room is None:
            return
        self.push_screen(
            ConfirmScreen(
                tr("Remove room?"),
                tr("{name}\n\nRecorded videos stay on disk.", name=escape(room.folder_name)),
                tr("Remove"),
            ),
            lambda confirmed: self._remove_confirmed(room, confirmed),
        )

    def _remove_confirmed(self, room: Room, confirmed: bool | None) -> None:
        if not confirmed:
            return
        try:
            self.application.backend.remove_room(room.key)
        except ActionError as exc:
            self._refused(exc)
            return
        self._rebuild_table()
        self.notify(tr("{name} removed from the list", name=room.folder_name), markup=False)

    def action_check_selected(self) -> None:
        room = self._selected_room()
        if room is None:
            return
        if not room.enabled:
            self.notify(tr("Monitoring is off: press “Start” ({name})", name=room.folder_name), severity="warning", markup=False)
            return
        try:
            message = self.application.backend.check_room(room.key)
        except ActionError as exc:
            self._refused(exc)
            return
        self.notify(message, title=tr("Status update"), markup=False)

    def _ui_blocked(self) -> bool:
        return self.shutting_down or isinstance(self.screen, ModalScreen)

    def action_open_stream(self) -> None:
        """Open the selected room's page (bigo.tv or tango.me) in the default browser."""
        if self._ui_blocked():
            return
        room = self._selected_room()
        if room is None:
            return
        try:
            opened = webbrowser.open(room.url)
        except Exception:
            LOG.exception("Could not open the browser for %s", room.url)
            opened = False
        if opened:
            self.notify(tr("{name} opened in the browser", name=room.folder_name), title=tr("Broadcast"), markup=False)
        else:
            self.notify(tr("Could not open the browser. Link: {url}", url=room.url), severity="error", markup=False)

    def action_start_room(self) -> None:
        """Switch monitoring of the selected room on (it is remembered across restarts)."""
        if self._ui_blocked():
            return
        room = self._selected_room()
        if room is None:
            return
        was_enabled = room.enabled
        try:
            _message, result = self.application.backend.start_room_with_result(room.key)
        except ActionError as exc:
            self._refused(exc, tr("Start"))
            return
        self._refresh_dashboard()
        if was_enabled and result == "running":
            text = tr("Monitoring is already on: {name}", name=room.folder_name)
        elif result == "closing":
            text = tr("Monitoring on: {name} (starts once the previous recording is closed)", name=room.folder_name)
        else:
            text = tr("Monitoring on: {name}", name=room.folder_name)
        self.notify(text, title=tr("Start"), markup=False)

    def action_stop_room(self) -> None:
        """Switch monitoring of the selected room off; a running recording is closed properly first."""
        if self._ui_blocked():
            return
        room = self._selected_room()
        if room is None:
            return
        if not room.enabled:
            self.notify(tr("Monitoring is already off: {name}", name=room.folder_name), title=tr("Stop"), markup=False)
            return
        if classify(room, self.application.monitor.status_for(room)) == KIND_RECORDING:
            self.push_screen(
                ConfirmScreen(
                    tr("Stop recording?"),
                    tr(
                        "{name}\n\nRecording is in progress. The current part will be closed properly and uploaded to Telegram as usual. "
                        "Until you press “Start”, this room will not be recorded.",
                        name=escape(room.folder_name),
                    ),
                    tr("Stop recording"),
                ),
                lambda confirmed: self._stop_confirmed(room, confirmed),
            )
            return
        self._stop_room(room)

    def _stop_confirmed(self, room: Room, confirmed: bool | None) -> None:
        if confirmed:
            self._stop_room(room)

    def _stop_room(self, room: Room) -> None:
        try:
            message = self.application.backend.stop_room(room.key)
        except ActionError as exc:
            self._refused(exc, tr("Stop"))
            return
        self._refresh_dashboard()
        self.notify(message, title=tr("Stop"), markup=False)

    def action_toggle_pause(self) -> None:
        """Pause recording (running recordings are closed, new ones do not start) or bring it back. Pausing asks first when
        something is being recorded; resuming does not."""
        if self._ui_blocked():
            return
        if self.application.pause.paused:
            self._set_pause(False)
            return
        recording = sum(
            classify(room, self.application.monitor.status_for(room)) == KIND_RECORDING for room in self.application.store.snapshot()
        )
        if not recording:
            self._set_pause(True)
            return
        self.push_screen(
            ConfirmScreen(
                tr("Pause recording?"),
                tr(
                    "Recording now: {recording}.\nThe parts will be closed properly and uploaded to Telegram. New recordings will not "
                    "start until you press “Pause” again; uploading to Telegram continues.",
                    recording=recording,
                ),
                tr("Pause recording"),
                danger=False,
            ),
            lambda confirmed: self._set_pause(True) if confirmed else None,
        )

    def _set_pause(self, paused: bool) -> None:
        try:
            message = self.application.backend.set_recording_paused(paused)
        except ActionError as exc:
            self._refused(exc, tr("Recording pause"))
            return
        self._refresh_dashboard()
        self.notify(message, title=tr("Recording pause"), markup=False)

    def action_import_rooms(self) -> None:
        # (the import lists the recordings folder and writes rooms.json: disk work, so not on the loop)
        self.run_worker(self._import_work, thread=True, name="import-rooms", exit_on_error=False)

    def _import_work(self) -> None:
        """On a worker thread: import the folders, then tell the loop the result."""
        try:
            message = self.application.backend.import_folders()
        except ActionError as exc:
            self._to_loop(self._refused, exc, tr("Import finished"))
            return
        except Exception as exc:
            LOG.exception("Could not import the folders")
            self._to_loop(self.notify, tr("Could not import the folders: {error}", error=type(exc).__name__), title=tr("Import finished"),
                          severity="error", markup=False)
            return
        self._to_loop(self._imported, message)

    def _imported(self, message: str) -> None:
        self._seed_activity()
        self._rebuild_table()
        self.notify(message, title=tr("Import finished"), markup=False)

    def action_open_recordings(self) -> None:
        """The folder of the room under the cursor, or the folder of all the recordings when there is none."""
        room = self._cursor_room()
        try:
            if room is None:
                self.application.backend.open_root_folder()
            else:
                self.application.backend.open_folder(room.key)
        except ActionError as exc:
            self._refused(exc, tr("Could not open the folder"), "error")

    def action_send_backlog(self) -> None:
        if self.shutting_down or isinstance(self.screen, ModalScreen):
            return
        self.backlog.start()

    def action_request_quit(self) -> None:
        if self.shutting_down:
            self.application.uploads.abandon()  # a second Q / Ctrl+C while exiting means: do not wait for uploads any more
            return
        if self._quit_dialog_open:
            return
        recording = [
            room.folder_name
            for room in self.application.store.snapshot()
            if classify(room, self.application.monitor.status_for(room)) == KIND_RECORDING
        ]
        if recording:
            message = tr(
                "Recording now: {recording}.\n"
                "The files will be closed properly — usually within a few seconds, at most {timeout} s. "
                "The progress is shown on the screen.",
                recording=len(recording), timeout=SHUTDOWN_TIMEOUT,
            )
        else:
            message = tr("No active recordings, quitting will take a couple of seconds.")
        self._quit_dialog_open = True
        self.push_screen(ConfirmScreen(tr("Quit Live Recorder?"), message, tr("Shut down")), self._quit_confirmed)

    async def action_quit(self) -> None:
        # Ctrl+Q must go through the same graceful path as `Q`.
        self.action_request_quit()

    async def on_key(self, event: events.Key) -> None:
        """Shortcuts that the bindings alone miss: the Russian layout, and capital letters (Caps Lock, Shift)."""
        character = event.character or ""
        if isinstance(self.screen, ModalScreen):
            return
        action = RUSSIAN_KEYS.get(character.lower())
        if action is None and character.isascii() and character.isupper():
            action = next((binding.action for binding in self.BINDINGS if binding.key == character.lower()), None)
        if action is None:
            return
        event.stop()
        await self.run_action(f"app.{action}")

    def _quit_confirmed(self, confirmed: bool | None) -> None:
        self._quit_dialog_open = False
        if confirmed:
            self._begin_shutdown()

    def _begin_shutdown(self, restart: bool = False) -> None:
        if self.shutting_down:
            return
        self.shutting_down = True
        self.exit_code_requested = RESTART_EXIT_CODE if restart else 0
        self.application.begin_shutdown(restart)
        self.push_screen(ShutdownScreen(self.application.monitor, self.application.uploads, self.application.channel, self._finish_shutdown, restart))

    def _finish_shutdown(self) -> None:
        """Runs on a worker thread when nothing is left to wait for. Whatever happens, the app ends."""
        try:
            self.application.stop_services()
        except Exception:
            LOG.exception("Could not stop the services at exit")
        finally:
            self.call_from_thread(self.exit, None, self.exit_code_requested)

    def _poll_control(self) -> None:
        """stop.bat / restart.bat leave a request file: shut down exactly as after Q, without asking."""
        if self.shutting_down or not self.application.channel.request_pending():
            return
        request = self.application.channel.take_request()
        if request is not None:
            LOG.info("Command received from outside: %s", request)
            self._begin_shutdown(restart=request == "restart")

    # --- buttons ---------------------------------------------------------
    @on(Button.Pressed, "#add")
    def add_pressed(self) -> None:
        self.action_add_room()

    @on(Button.Pressed, "#start")
    def start_pressed(self) -> None:
        self.action_start_room()

    @on(Button.Pressed, "#stop")
    def stop_pressed(self) -> None:
        self.action_stop_room()

    @on(Button.Pressed, "#stream")
    def stream_pressed(self) -> None:
        self.action_open_stream()

    @on(Button.Pressed, "#check")
    def check_pressed(self) -> None:
        self.action_check_selected()

    @on(Button.Pressed, "#remove")
    def remove_pressed(self) -> None:
        self.action_remove_room()

    @on(Button.Pressed, "#import")
    def import_pressed(self) -> None:
        self.action_import_rooms()

    @on(Button.Pressed, "#backlog")
    def backlog_pressed(self) -> None:
        self.action_send_backlog()

    @on(Button.Pressed, "#open")
    def open_pressed(self) -> None:
        self.action_open_recordings()
