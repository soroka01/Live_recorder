"""The dashboard's "send the backlog" dialog: read the backlog, ask, then queue it for upload."""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.logging_setup import LOG
from ..delivery.uploads import UploadService
from ..delivery.views import BacklogSummary
from ..i18n import tr
from ..sizes import size_text
from .screens import ConfirmScreen

if TYPE_CHECKING:
    from .app import LiveRecorderApp


class BacklogDialog:
    """The flow behind the "Backlog" button. Its screens and notices belong to the app that hosts it."""

    def __init__(self, app: LiveRecorderApp, uploads: UploadService) -> None:
        self.app = app
        self.uploads = uploads
        self.busy = False  # the "send the backlog" question is on its way or on screen

    def start(self) -> None:
        if not self.uploads.active:
            self.app.notify(tr("Telegram upload is off or not configured"), severity="warning", markup=False)
            return
        if self.busy:
            return
        self.busy = True
        self.app.run_worker(self._load, thread=True, name="backlog", exit_on_error=False)

    def _load(self) -> None:
        try:
            summary = self.uploads.backlog_summary()
        except Exception:
            LOG.exception("Could not read the backlog")
            self.busy = False  # nothing is on screen and nothing will reset it: the button must work again
            self.app.call_from_thread(
                self.app.notify, tr("Could not read the backlog (details are in the log)"), severity="error", markup=False
            )
            return
        handed_over = False
        try:
            self.app.call_from_thread(self._show, summary)
            handed_over = True
        finally:
            if not handed_over:  # the loop never got it (it is closing, or `_show` failed): nothing will reset the flag
                self.busy = False

    def _show(self, summary: BacklogSummary) -> None:
        asking = False
        try:
            asking = self._ask(summary)
        finally:
            if not asking:  # the question is on screen only when `_ask` pushed it: its answer resets the flag
                self.busy = False

    def _ask(self, summary: BacklogSummary) -> bool:
        """Put the question on the screen; False when there is nothing to ask (or the exit has begun)."""
        if self.app.shutting_down or (not summary.backlog_paths and not summary.failed_paths):
            if not self.app.shutting_down:
                self.app.notify(tr("No backlogged or failed recordings"), title=tr("Nothing to upload"), markup=False)
            return False
        lines = []
        if summary.backlog_paths:
            lines.append(
                tr(
                    "Recordings closed more than an hour before the first upload started: [b]{count}[/b], {size}.",
                    count=len(summary.backlog_paths), size=size_text(summary.backlog_bytes),
                )
            )
        if summary.failed_paths:
            lines.append(
                tr(
                    "Upload failed after all attempts: [b]{count}[/b], {size}.",
                    count=len(summary.failed_paths), size=size_text(summary.failed_bytes),
                )
            )
        lines.append("")
        erase = self.uploads.settings.delete_after_upload
        lines.append(
            tr("They will be uploaded to Telegram after the fresh recordings.")
            + " "
            + (
                tr("[b]Each file will be permanently deleted from disk once its upload is confirmed[/b] (not to the recycle bin).")
                if erase
                else tr("The files stay on disk.")
            )
        )
        self.app.push_screen(
            ConfirmScreen(tr("Upload the backlog?"), "\n".join(lines), tr("Upload"), danger=erase),
            lambda confirmed: self._confirmed(summary, confirmed),
        )
        return True

    def _confirmed(self, summary: BacklogSummary, confirmed: bool | None) -> None:
        self.busy = False
        if confirmed:
            self.app.run_worker(lambda: self._requeue(summary), thread=True, name="requeue", exit_on_error=False)

    def _requeue(self, summary: BacklogSummary) -> None:
        try:
            count = self.uploads.requeue(summary)  # SQLite writes: off the dashboard's loop
        except Exception:
            LOG.exception("Could not add the backlog to the upload queue")
            self.app.call_from_thread(
                self.app.notify,
                tr("Could not add the recordings to the upload queue (details are in the log)"), severity="error", markup=False,
            )
            return
        self.app.call_from_thread(
            self.app.notify, tr("Added to the upload queue: {count}", count=count), title=tr("Backlog"), markup=False
        )
