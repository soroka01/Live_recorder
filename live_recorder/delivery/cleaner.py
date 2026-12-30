"""Removing delivered files from the disk (when the user switched that on).

Everything that deletes a recording lives here, and it all ends in `delete_local`, which checks the journal first.
There are two ways in: `remove_local` (right after a delivery: the upload path and the reconciler come through it) and
`run` (the loop that clears what an earlier run could not).
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from stat import S_IWRITE

from ..core.logging_setup import LOG
from ..core.paths import AppPaths
from ..core.registry import RecordingRegistry
from ..core.settings import UploadSettings
from ..i18n import tr
from . import journal as states
from .journal import FileRecord, UploadJournal
from .notices import EVENT_NOT_DELETED, Notices
from .timing import UploadTiming

# What `delete_local` answers when it did not touch the file (besides the journal outcomes `states.LOCAL_*`).
OUTCOME_SKIP = "skip"  # the file is not to be deleted by this run (not delivered here, or the switch is off)
OUTCOME_RETRY = "retry"  # it could not be removed right now: try again later


def _norm(path: Path | str) -> str:
    """A path as the file system compares it (absolute, case and separators folded)."""
    return os.path.normcase(os.path.abspath(path))


class LocalFileCleaner:
    def __init__(
        self,
        paths: AppPaths,
        registry: RecordingRegistry,
        notices: Notices,
        get_settings: Callable[[], UploadSettings],
        get_timing: Callable[[], UploadTiming],
        active_files: Callable[[], set[str]],
    ) -> None:
        self.paths = paths
        self.registry = registry
        self.notices = notices
        self._get_settings = get_settings  # the service's current settings and timing, read whenever they are needed
        self._get_timing = get_timing
        self._active_files = active_files
        self._journal: UploadJournal | None = None
        self._deleting = 0
        self._deleting_lock = threading.Lock()

    @property
    def deleting(self) -> int:
        """Deletions in progress; the shutdown waits for them before it closes the journal."""
        return self._deleting

    def bind(self, journal: UploadJournal | None) -> None:
        self._journal = journal

    # --- removing delivered files from the disk ------------------------------------------------
    async def remove_local(self, path_text: str) -> bool:
        """Right after a confirmed delivery: delete the local file, if the user switched that on."""
        if not self._get_settings().delete_after_upload:
            return False
        try:
            return await asyncio.to_thread(self.delete_local, path_text) == states.LOCAL_DELETED
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("Could not delete the uploaded file %s", path_text)
            return False

    def delete_local(self, path_text: str, active: set[str] | None = None) -> str:
        """Permanently delete (os.remove: not to the Recycle Bin) a file whose delivery Telegram has confirmed.

        Returns the journal outcome (deleted / gone / kept), OUTCOME_SKIP, or OUTCOME_RETRY when the file could not be
        removed right now.
        Nothing is deleted unless the journal says `uploaded` with a message id and the file on disk is the very
        file that was registered (same size) and lies inside the recordings folder.
        """
        with self._deleting_lock:
            self._deleting += 1  # the shutdown waits for deletions in progress before it closes the journal
        try:
            return self._delete_local_now(path_text, active)
        finally:
            with self._deleting_lock:
                self._deleting -= 1

    def _delete_local_now(self, path_text: str, active: set[str] | None) -> str:
        journal = self._journal
        assert journal is not None
        record = journal.get(path_text)
        if not self._may_delete(record):
            return OUTCOME_SKIP
        assert record is not None
        path = record.path
        if self._outside_recordings(path):
            journal.mark_local(path_text, states.LOCAL_KEPT, tr("the file is outside the recordings folder: not deleting it"))
            return states.LOCAL_KEPT
        if os.path.normcase(str(path)) in (self._active_files() if active is None else active):
            return OUTCOME_RETRY  # still the open part of a running recording
        try:
            size = os.stat(path).st_size
        except FileNotFoundError:
            journal.mark_local(path_text, states.LOCAL_GONE)
            return states.LOCAL_GONE
        except OSError as exc:
            LOG.warning("Could not check the file before deleting it %s: %s", path, exc)
            return OUTCOME_RETRY
        if size != record.size:
            return self._keep_changed(record, path_text, size)
        return self._remove_file(record, path_text, size)

    def _may_delete(self, record: FileRecord | None) -> bool:
        """Is this record one whose local copy this program may delete: delivered here, with a message id, not dealt with yet."""
        if (
            record is None or record.state != states.UPLOADED or record.message_id is None
            or record.local is not None or not self._get_settings().delete_after_upload
        ):
            return False
        # Delivered to a group that is no longer the destination (the user moved the recordings elsewhere):
        # keep the local copy, it may still be wanted in the current group.
        return record.chat_id == self._get_settings().chat_id

    def _outside_recordings(self, path: Path) -> bool:
        root = _norm(self.paths.output_root) + os.sep
        return path.suffix.lower() != ".mp4" or not _norm(path).startswith(root)

    def _keep_changed(self, record: FileRecord, path_text: str, size: int) -> str:
        journal = self._journal
        assert journal is not None
        journal.mark_local(path_text, states.LOCAL_KEPT, tr("the file size changed after the upload: not deleting it"))
        LOG.warning("The file %s changed after the upload (%d -> %d bytes): left on disk", record.path, record.size, size)
        self.notices.emit(record.folder, tr("file {name} changed after the upload: left on disk", name=record.path.name))
        return states.LOCAL_KEPT

    def _remove_file(self, record: FileRecord, path_text: str, size: int) -> str:
        """The deletion itself (the file is the one that was delivered), and what is written down about it."""
        journal = self._journal
        assert journal is not None
        path = record.path
        try:
            try:
                os.remove(path)
            except PermissionError:
                os.chmod(path, S_IWRITE)  # a read-only attribute is the only fixable cause; a lock is not
                os.remove(path)
        except FileNotFoundError:
            journal.mark_local(path_text, states.LOCAL_GONE)
            return states.LOCAL_GONE
        except OSError as exc:
            LOG.warning("Could not delete %s: %s", path, exc)
            self.notices.throttled(
                f"delete:{record.room_key}", record.folder, tr(EVENT_NOT_DELETED, name=path.name, reason=str(exc)[:80])
            )
            return OUTCOME_RETRY
        journal.mark_local(path_text, states.LOCAL_DELETED)
        self.registry.part_retired(path)  # a running session still counts this part as recorded
        LOG.info("Deleted from disk after the upload: %s (%.0f MB)", path, size / 1e6)
        self._remove_empty_session_folder(path.parent)
        return states.LOCAL_DELETED

    def _remove_empty_session_folder(self, folder: Path) -> None:
        """<recordings>/<room>/<session> goes once its last part is gone; the room folder and running sessions stay."""
        if _norm(folder.parent.parent) != _norm(self.paths.output_root):
            return
        if _norm(folder) in {_norm(item) for item in self.registry.snapshot()}:
            return
        with contextlib.suppress(OSError):
            os.rmdir(folder)  # refuses unless the folder is empty

    async def run(self) -> None:
        """Deletes delivered files that are still on disk: left from before the switch was on, locked at the time."""
        journal = self._journal
        assert journal is not None
        cooldown: dict[str, float] = {}
        await asyncio.sleep(self._get_timing().clean_start_delay_seconds)
        while True:
            now = time.monotonic()
            for key in [key for key, until in cooldown.items() if until <= now]:
                del cooldown[key]
            batch = await asyncio.to_thread(
                journal.undeleted_uploaded, self._get_timing().clean_batch + len(cooldown), self._get_settings().chat_id
            )
            active = await asyncio.to_thread(self._active_files)
            handled = removed = 0
            for record in batch:
                key = str(record.path)
                if key in cooldown or handled >= self._get_timing().clean_batch:
                    continue
                handled += 1
                outcome = await asyncio.to_thread(self.delete_local, key, active)
                if outcome == OUTCOME_RETRY:
                    cooldown[key] = time.monotonic() + self._get_timing().clean_retry_seconds
                elif outcome == states.LOCAL_DELETED:
                    removed += 1
            if removed:
                LOG.info("Deleted from disk after the upload: %d file(s)", removed)
            await asyncio.sleep(
                self._get_timing().clean_next_batch_seconds if handled >= self._get_timing().clean_batch
                else self._get_timing().clean_interval_seconds
            )
