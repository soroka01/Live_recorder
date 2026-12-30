"""Modal screens of the dashboard: adding a room, confirmations, and the progress of the exit."""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from rich.markup import escape
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ProgressBar, Static

from ..control.channel import ControlChannel
from ..core.exit_protocol import SHUTDOWN_TIMEOUT, UPLOAD_SHUTDOWN_WAIT_SECONDS
from ..core.logging_setup import LOG
from ..i18n import mark, tr
from ..streaming.monitor import Monitor
from ..rooms import Room, parse_input
from ..sites import SITE_TANGO
from ..delivery.uploads import UploadService

SHUTDOWN_TICK_SECONDS = 0.25
SHUTDOWN_STATUS_SECONDS = 1.0  # stop.bat reads the progress file; about once a second is plenty
SHUTDOWN_ROOMS_SHOWN = 5


def translate_bindings(node: object) -> None:
    """The descriptions of a widget's keys in the language of the program. `BINDINGS` is built when the class is defined, that is
    when the module is imported, so the class holds English texts (`mark`) and every instance translates its own copy of the map
    (the lists inside are shared with the class: they are replaced, not changed)."""
    keys = node._bindings.key_to_bindings  # type: ignore[attr-defined]
    for key, bindings in keys.items():
        keys[key] = [replace(item, description=tr(item.description)) if item.description else item for item in bindings]


@dataclass(frozen=True)
class AddTango:
    """What the add dialog answers for a Tango link or name: the room is not known yet, the site has to be asked (up to ~40 s), so the
    dashboard does that on a worker thread (never on the loop). A Bigo input answers with a `Room`."""

    text: str
    name: str


class AddRoomScreen(ModalScreen[Room | AddTango | None]):
    """Dialog for adding a room without leaving the dashboard."""

    BINDINGS = [Binding("escape", "cancel", mark("Cancel"), show=False)]

    def __init__(self) -> None:
        super().__init__()
        translate_bindings(self)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog", id="add-dialog"):
            yield Label(tr("Add room"), classes="dialog-title")
            yield Label(tr("bigo.tv / tango.me link or ID"), classes="field-label")
            yield Input(placeholder=tr("https://www.bigo.tv/…  or  tango.me/name"), id="room-id")
            yield Label(tr("Folder name · optional"), classes="field-label")
            yield Input(placeholder=tr("For example, Bravo"), id="room-name")
            yield Label("", id="form-error")
            with Horizontal(classes="dialog-actions"):
                yield Button(tr("Cancel"), id="cancel")
                yield Button(tr("Add"), id="submit", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#room-id", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#submit")
    def submit(self) -> None:
        text = self.query_one("#room-id", Input).value.strip()
        name = self.query_one("#room-name", Input).value.strip()
        try:
            candidate = parse_input(text)
        except ValueError as exc:
            self.query_one("#form-error", Label).update(str(exc))
            self.query_one("#room-id", Input).focus()
            return
        if candidate.site == SITE_TANGO:
            self.dismiss(AddTango(text, name))  # the dashboard resolves it off the loop thread
            return
        self.dismiss(Room(candidate.value, name))

    @on(Input.Submitted)
    def input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "room-id":
            self.query_one("#room-name", Input).focus()
        else:
            self.submit()


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "cancel", mark("Cancel"), show=False)]

    def __init__(self, title: str, message: str, confirm_label: str | None = None, *, danger: bool = True) -> None:
        super().__init__()
        translate_bindings(self)
        self.title_text = title
        self.message = message
        self.confirm_label = confirm_label or tr("Confirm")
        self.danger = danger

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog", id="confirm-dialog"):
            yield Label(self.title_text, classes="dialog-title")
            yield Static(self.message, id="confirm-message")
            with Horizontal(classes="dialog-actions"):
                yield Button(tr("Cancel"), id="cancel")
                yield Button(self.confirm_label, id="confirm", variant="error" if self.danger else "primary")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        self.dismiss(True)


@dataclass(frozen=True)
class ShutdownStep:
    rooms_done: bool  # every recording is closed, or the time for closing them is over
    uploads_busy: bool  # running uploads are still being given time
    abandon_uploads: bool  # the time for uploads is over: stop waiting for them


def shutdown_step(
    active_rooms: int, transfers: int, elapsed: float, abandoned: bool,
    room_limit: float = SHUTDOWN_TIMEOUT, upload_limit: float = UPLOAD_SHUTDOWN_WAIT_SECONDS,
) -> ShutdownStep:
    """Both waits run at once from the moment the exit began, so it takes the longer of them, not the sum."""
    over = elapsed >= upload_limit
    return ShutdownStep(
        rooms_done=active_rooms == 0 or elapsed >= room_limit,
        uploads_busy=transfers > 0 and not abandoned and not over,
        abandon_uploads=transfers > 0 and over and not abandoned,
    )


class ShutdownScreen(ModalScreen[None]):
    """Live progress while recordings are being closed, so exit never looks frozen.

    `finish` runs on a worker thread once nothing is left to wait for; it stops the services and ends the app.
    """

    # A modal screen does not let the app's own keys through (only priority ones such as Ctrl+C), so Q is bound here.
    BINDINGS = [
        Binding("q", "hurry", show=False),
        Binding("й", "hurry", show=False),  # i18n: keep
        Binding("Q", "hurry", show=False),  # Caps Lock / Shift: a modal screen cuts the app's own key handling off
        Binding("Й", "hurry", show=False),  # i18n: keep
    ]

    def __init__(
        self, monitor: Monitor, uploads: UploadService, channel: ControlChannel, finish: Callable[[], None], restart: bool = False,
    ) -> None:
        super().__init__()
        self.monitor = monitor
        self.uploads = uploads
        self.channel = channel
        self.finish = finish
        self.restart = restart
        self.started = time.monotonic()
        self.closing = False
        self.total = 0
        self._room_timeout_logged = False
        self._status_written = 0.0

    def action_hurry(self) -> None:
        self.uploads.abandon()  # a second Q while exiting: do not wait for the uploads any more

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog", id="shutdown-dialog"):
            yield Label(tr("Restarting…") if self.restart else tr("Shutting down…"), classes="dialog-title")
            yield Static(
                tr(
                    "Waiting for ffmpeg to close the current MP4 files properly. This usually takes a few seconds.\n"
                    "Do not close the window. Pressing Q or Ctrl+C again stops waiting for the upload to Telegram."
                ),
                id="shutdown-hint",
            )
            yield ProgressBar(total=1, show_eta=False, show_percentage=False, id="shutdown-bar")
            yield Static("", id="shutdown-progress")
            yield Static("", id="shutdown-rooms")
            with Horizontal(classes="dialog-actions"):
                yield Button(tr("Stop waiting for uploads"), id="skip-uploads", variant="warning")

    def on_mount(self) -> None:
        self.monitor.request_stop()
        self.uploads.pause_intake()  # let the running transfers finish, but do not start new ones
        self.total = max(1, len(self.monitor.active()))
        self.query_one("#shutdown-bar", ProgressBar).update(total=self.total)
        self.query_one("#skip-uploads", Button).display = False
        self.set_interval(SHUTDOWN_TICK_SECONDS, self._tick)
        self._tick()

    @on(Button.Pressed, "#skip-uploads")
    def skip_uploads(self) -> None:
        self.uploads.abandon()
        self.query_one("#skip-uploads", Button).disabled = True

    def _write_status(self, active: list, transfers: tuple) -> None:
        """stop.bat reads this to tell what the exit is waiting for."""
        now = time.monotonic()
        if now - self._status_written < SHUTDOWN_STATUS_SECONDS:
            return
        self._status_written = now
        first = transfers[0] if transfers else None
        self.channel.write_status({
            "phase": "rooms" if active else "uploads", "rooms_left": len(active), "rooms_total": self.total,
            "transfers": len(transfers), "name": first.name if first else "", "fraction": first.fraction if first else 0.0,
        })

    def _tick(self) -> None:
        if self.closing:
            return
        active = self.monitor.active()
        transfers = self.uploads.view().transfers
        elapsed = time.monotonic() - self.started
        step = shutdown_step(len(active), len(transfers), elapsed, self.uploads.abandoned)
        if step.abandon_uploads:
            self.uploads.abandon()
        if step.rooms_done and active and not self._room_timeout_logged:
            self._room_timeout_logged = True
            LOG.warning("Exit timed out after %d s, not finished: %s", SHUTDOWN_TIMEOUT, active)
        if step.rooms_done and not step.uploads_busy:
            self.closing = True
            self.query_one("#shutdown-progress", Static).update(tr("Closing the Telegram connection…"))
            self.query_one("#shutdown-rooms", Static).update("")
            self.query_one("#skip-uploads", Button).display = False
            self.run_worker(self.finish, thread=True, name="finish-shutdown", exit_on_error=False)
            return
        self._write_status(active, transfers)
        done = self.total - len(active) if not step.rooms_done else self.total
        self.query_one("#shutdown-bar", ProgressBar).update(progress=max(0, done))
        head = (
            tr("Rooms closed: [b]{done}[/b] of {total}", done=max(0, self.total - len(active)), total=self.total)
            if active
            else tr("Recordings closed")
        )
        tail = tr(" · waiting for the upload: [b]{count}[/b] file(s)", count=len(transfers)) if step.uploads_busy else ""
        self.query_one("#shutdown-progress", Static).update(tr("{head}{tail}  ·  {elapsed:.0f} s elapsed", head=head, tail=tail, elapsed=elapsed))
        lines = [
            f"[dim]•[/dim] {escape(name)} — [#ffb454]{escape(status)}[/]" for name, status in active[:SHUTDOWN_ROOMS_SHOWN]
        ]
        if len(active) > SHUTDOWN_ROOMS_SHOWN:
            lines.append(tr("[dim]… and {more} more[/dim]", more=len(active) - SHUTDOWN_ROOMS_SHOWN))
        if transfers and step.uploads_busy:
            first = transfers[0]
            lines.append(
                tr(
                    "[dim]•[/dim] {name} — {percent:.0f}% ({sent:.0f} of {total:.0f} MB) · up to {left:.0f} s",
                    name=escape(first.name), percent=first.fraction * 100, sent=first.sent / 1e6, total=first.total / 1e6,
                    left=max(0.0, UPLOAD_SHUTDOWN_WAIT_SECONDS - elapsed),
                )
            )
        self.query_one("#shutdown-rooms", Static).update("\n".join(lines))
        self.query_one("#skip-uploads", Button).display = bool(transfers) and not self.uploads.abandoned
