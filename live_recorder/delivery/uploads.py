"""Delivery of finished recordings to Telegram.

Everything Telegram-related runs on this module's own thread with its own asyncio event loop, so it can neither be
disturbed by the dashboard's event loop nor freeze the dashboard. The dashboard reads cheap snapshots (`view()`).

The service owns the thread, the loop, the journal and the userbot, and the pipeline of one file (check, prepare, send).
The parts that stand on their own are in their modules: `scanner` (finds the files), `cleaner` (removes delivered files
from the disk), `topics` (the room's forum topic), `reconciler` (unconfirmed deliveries), `panel` (what the dashboard
sees), `notices` (what the owner is told), `media` (ffmpeg), `userbot` (Telethon).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from telethon import errors as tg_errors

from ..core.logging_setup import LOG
from ..core.paths import AppPaths
from ..core.registry import RecordingRegistry
from ..core.settings import UploadSettings
from ..core.vocabulary import STATE_DISABLED, STATE_ERROR, STATE_NOT_CONFIGURED, STATE_STARTING, STATE_STOPPED
from ..i18n import tr
from ..i18n.reasons import reason_of
from ..rooms import RoomStore
from . import journal as states
from .cleaner import LocalFileCleaner
from .journal import FileRecord, UploadJournal, retry_write
from .media import MediaBusy, MediaError, MediaInfo, MediaInspector
from .notices import EVENT_TASK_CRASHED, EVENT_TOPIC_GONE, EVENT_TOPIC_UNAVAILABLE, EVENT_UNCONFIRMED, EVENT_UPLOAD_ERROR, Notices
from .panel import UploadPanel
from .ranked_queue import RankedQueue
from .reconciler import Reconciler
from .scanner import FileScanner
from .telegram_credentials import TelegramUserSettings, UserbotAccess
from .timing import UploadTiming
from .topics import TopicResolver, TopicUnavailable
from .telegram_types import DeliveryUncertain, RetryLater, UploadHandle, UserbotUnavailable, cryptg_available, is_transient
from .userbot import Userbot
from .views import BacklogSummary, UploadView

QUEUE_SIZE = 50


@dataclass(frozen=True)
class _Checked:
    """A file that may go out: its size and what ffmpeg says about it."""

    size: int
    info: MediaInfo


@dataclass(frozen=True)
class _Prepared:
    """Where the file goes and what goes with it."""

    chat_id: int
    thread_id: int
    thumbnail: Path | None
    thumbnail_path: Path  # removed once the send is over, whatever its outcome
    caption: str


# RPC errors meaning "the topic we remembered is gone or closed": forget it, find or create it again later.
_TOPIC_GONE_MESSAGES = ("TOPIC_DELETED", "TOPIC_CLOSED", "TOPIC_ID_INVALID", "MSG_ID_INVALID", "REPLY_TO_INVALID")


def _topic_gone(exc: BaseException) -> bool:
    if isinstance(exc, (tg_errors.TopicDeletedError, tg_errors.MsgIdInvalidError)):
        return True
    return isinstance(exc, tg_errors.RPCError) and any(
        name in str(getattr(exc, "message", "") or exc).upper() for name in _TOPIC_GONE_MESSAGES
    )


class UploadService:
    def __init__(
        self,
        settings: UploadSettings,
        store: RoomStore,
        paths: AppPaths,
        registry: RecordingRegistry,
        emit: Callable[[str, str], None] | None = None,
        userbot_access: UserbotAccess = UserbotAccess(None),
        timing: UploadTiming = UploadTiming(),
        media: MediaInspector | None = None,
        userbot_factory: Callable[[TelegramUserSettings, int, int], Userbot] = Userbot,
        room_tiers: Callable[[], Sequence[Collection[str]]] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.paths = paths
        self.timing = timing  # read whenever a pause or a limit is needed, so a test can replace it
        self.media = media or MediaInspector()
        self._userbot_factory = userbot_factory  # called inside the uploader's loop, with (user settings, chat id, parallel parts)
        # Called whenever the pump looks for files to send, on the uploader's side: the groups of room keys whose files
        # go first, the best group first (the favorites, then the rooms on air now). None, or nothing in the groups: oldest first.
        self._room_tiers = room_tiers
        self._room_tiers_failed = False
        self._user_settings = userbot_access.user_settings
        self._note = settings.note or userbot_access.note
        self.notices = Notices(lambda: self.timing, emit)  # ONE object: the throttle keys are global
        self.scanner = FileScanner(
            store, paths, registry, get_timing=lambda: self.timing, is_finalized=lambda path: self.media.is_finalized(path)
        )
        self.cleaner = LocalFileCleaner(
            paths, registry, self.notices, get_settings=lambda: self.settings, get_timing=lambda: self.timing,
            active_files=self.scanner.active_files,
        )
        self.topics = TopicResolver(store, get_settings=lambda: self.settings, get_timing=lambda: self.timing)
        self._journal: UploadJournal | None = None
        self._userbot: Userbot | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # asyncio primitives bind to the uploader's loop on first use, so they can exist before its thread starts;
        # that way a stop() racing with the start-up is never lost.
        self._queue = RankedQueue(maxsize=QUEUE_SIZE)
        self._queued: set[str] = set()
        self._uploads: dict[str, UploadHandle] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._abandon = threading.Event()
        self._intake_paused = threading.Event()
        self._stop_requested = asyncio.Event()
        self._probe_busy: dict[str, int] = {}  # file -> times in a row ffmpeg had no time for it
        self._wait_seconds = 0.0
        # The two parts below read the service through getters (the journal and the userbot are made inside the uploader's loop;
        # the settings and the timing are replaced by the settings window and by tests), and share the dicts above.
        self.panel = UploadPanel(
            UploadView(state=self._idle_state(), note=self._note), lambda: self.settings, lambda: self.timing,
            lambda: self._journal, lambda: self._userbot, self._uploads, lambda: self.scanner.slow_parts.counts(),
        )
        self.reconciler = Reconciler(
            lambda: self.settings, lambda: self.timing, lambda: self._journal, lambda: self._userbot, self.cleaner, self.notices,
            thread_for=lambda record: self._reconcile_thread(record),
        )

    def bind(self, journal: UploadJournal | None, userbot: Userbot | None = None) -> None:
        """Hand the journal and the userbot (made inside the uploader's loop) to the service and to the parts that use them."""
        self._journal = journal
        self._userbot = userbot
        self.scanner.bind(journal)
        self.cleaner.bind(journal)
        self.topics.bind(journal, userbot)

    # --- thread-safe API for the dashboard ------------------------------------------------------
    def _idle_state(self) -> str:
        if not self.settings.enabled:
            return STATE_DISABLED
        return STATE_NOT_CONFIGURED if self._user_settings is None else STATE_STARTING

    @property
    def active(self) -> bool:
        return self.settings.enabled and self._user_settings is not None

    def view(self) -> UploadView:
        return self.panel.view()

    def start(self) -> None:
        if not self.active or self._thread is not None:
            self._publish(UploadView(state=self._idle_state(), note=self._note))
            return
        # The loop is created here, not in the thread: stop() may be called before the thread has run a single line.
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="uploads", daemon=True)
        self._thread.start()

    def stop(self, wait_seconds: float = 0.0, timeout: float = 30.0) -> bool:
        """Stop the uploader. In-flight uploads may finish for `wait_seconds`; `abandon()` cuts that short."""
        thread, loop = self._thread, self._loop
        self._intake_paused.set()
        if thread is None or loop is None:
            return True
        self._wait_seconds = wait_seconds
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._request_stop)
        thread.join(timeout + wait_seconds)
        return not thread.is_alive()

    def pause_intake(self) -> None:
        """Do not start new uploads (the dashboard is shutting down); the ones already running carry on."""
        self._intake_paused.set()

    def abandon(self) -> None:
        """Do not wait for uploads any more: they are cancelled and resume at the next start."""
        self._abandon.set()

    @property
    def abandoned(self) -> bool:
        return self._abandon.is_set()

    def backlog_summary(self) -> BacklogSummary:
        return self.panel.backlog_summary()

    def recent_files(self, room_key: str, limit: int = 15) -> list[FileRecord]:
        return self.panel.recent_files(room_key, limit)

    def slow_part_counts(self) -> dict[str, int]:
        return self.panel.slow_part_counts()

    def requeue(self, summary: BacklogSummary) -> int:
        return self.panel.requeue(summary)

    # --- thread body --------------------------------------------------------------------------
    def _run(self) -> None:
        loop = self._loop
        assert loop is not None
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main())
        except BaseException as exc:
            LOG.exception("The Telegram upload thread stopped with an error")
            self._publish(UploadView(state=STATE_ERROR, note=tr("upload stopped: {reason}", reason=str(exc)[:178])))
        finally:
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
            if self._journal is not None:
                with contextlib.suppress(Exception):
                    self._journal.close()

    def _request_stop(self) -> None:
        self._stop_requested.set()

    async def _main(self) -> None:
        assert self._user_settings is not None
        try:
            self.paths.tmp_dir.mkdir(parents=True, exist_ok=True)
            for leftover in self.paths.tmp_dir.glob("*.jpg"):
                leftover.unlink(missing_ok=True)
            self._journal = UploadJournal(self.paths.journal_file)  # closed by _run, whatever happens below
            if self._journal.get_meta("since") is None:
                self._journal.set_meta("since", str(time.time() - self.timing.fresh_margin_seconds))
            self._journal.recover_interrupted()
            userbot = self._userbot_factory(self._user_settings, self.settings.chat_id, self.settings.parallel_parts)
            self.bind(self._journal, userbot)
            await userbot.start()
            if not cryptg_available():
                self.notices.emit("Telegram", tr("cryptg is not installed: large files will be uploaded slowly"))
            cleaner = (
                [asyncio.create_task(self._supervised("cleaner", self.cleaner.run), name="cleaner")]
                if self.settings.delete_after_upload
                else []
            )
            self._tasks = [
                *cleaner,
                asyncio.create_task(self.scanner.run(), name="scanner"),
                asyncio.create_task(self._supervised("pump", self._pump), name="pump"),
                asyncio.create_task(self._supervised("reconciler", self._reconciler), name="reconciler"),
                asyncio.create_task(self._supervised("publisher", self._publisher), name="publisher"),
                asyncio.create_task(self._sync_topic_titles(), name="topic-titles"),
                *(
                    asyncio.create_task(self._supervised(f"uploader-{n + 1}", self._worker), name=f"uploader-{n + 1}")
                    for n in range(self.settings.workers)
                ),
            ]
            await self._stop_requested.wait()
        finally:
            await self._shutdown()

    async def _sync_topic_titles(self) -> None:
        """Once per start, when Telegram is connected: the topics of the Tango rooms get their current titles. It runs beside the
        pipeline, which it does not wait for (a rename holds only the lock of topic creation); whatever goes wrong is a warning."""
        for attempt in range(max(1, self.timing.title_sync_attempts)):
            if attempt:
                await asyncio.sleep(self.timing.title_sync_retry_seconds)
            try:
                userbot = self._userbot
                assert userbot is not None
                while not await userbot.wait_ready(self.timing.title_sync_ready_seconds):
                    # Not connected yet (the task is cancelled with the others when the service stops). `wait_ready` answers at
                    # once when the connection is lost while its flag is still set: give the loop its time.
                    await asyncio.sleep(self.timing.title_sync_poll_seconds)
                await self.topics.sync_titles()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("Could not match the Telegram topic titles: %s", exc)

    async def _supervised(self, name: str, body: Callable[[], Awaitable[None]]) -> None:
        """Run a never-ending loop; if it dies from an unexpected error, say so and start it again."""
        while True:
            try:
                await body()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.exception("The upload task “%s” crashed, restarting it", name)
                self.notices.throttled(f"task:{name}", "Telegram", tr(EVENT_TASK_CRASHED, name=name, reason=reason_of(exc, 80)))
                await asyncio.sleep(self.timing.task_restart_seconds)

    async def _shutdown(self) -> None:
        deadline = time.monotonic() + self._wait_seconds
        while self._uploads and time.monotonic() < deadline and not self._abandon.is_set():
            await asyncio.sleep(self.timing.shutdown_poll_seconds)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # A deletion that already started finishes (and is journaled) before the journal is closed.
        settle = time.monotonic() + self.timing.shutdown_settle_seconds
        while self.cleaner.deleting and time.monotonic() < settle:
            await asyncio.sleep(self.timing.shutdown_settle_poll_seconds)
        if self._userbot is not None:
            await self._userbot.stop()
        self._publish(UploadView(state=STATE_STOPPED))

    # --- snapshot ---------------------------------------------------------------------------
    def _publish(self, view: UploadView) -> None:
        self.panel.publish(view)

    async def _publisher(self) -> None:
        await self.panel.run()

    # --- delivery ------------------------------------------------------------------------------
    async def _pump(self) -> None:
        journal, userbot, queue = self._journal, self._userbot, self._queue
        assert journal is not None and userbot is not None
        while True:
            await asyncio.sleep(self.timing.pump_interval_seconds)
            if not userbot.ready or self._intake_paused.is_set():
                continue  # offline or shutting down: keep the files in the journal instead of burning attempts
            room = queue.maxsize - queue.qsize()
            if room <= 0:
                continue
            paths, ranked = await asyncio.to_thread(self._pending, journal, room + len(self._queued))
            # The rank is the place in the journal's answer. Files that already wait are put in that order too, so that
            # a room that became a favorite while they waited does not stay behind them; without a ranking they are
            # all of rank 0, which is the order they came in.
            queue.reorder({path: index for index, path in enumerate(paths)} if ranked else {})
            for index, path in enumerate(paths):
                if path in self._queued or queue.full():
                    continue
                queue.put_nowait(path, index if ranked else 0)
                self._queued.add(path)

    def _pending(self, journal: UploadJournal, limit: int) -> tuple[list[str], bool]:
        """The files to queue, best first, and whether the rooms were ranked. Runs in a thread."""
        groups = self._ranked_rooms()
        return journal.pending_paths(self.settings.max_attempts, limit, groups), bool(groups)

    def _ranked_rooms(self) -> tuple[frozenset[str], ...]:
        if self._room_tiers is None:
            return ()
        try:
            groups = tuple(frozenset(group) for group in self._room_tiers())
        except Exception:  # the order of the files is not worth stopping the uploads for
            if not self._room_tiers_failed:
                self._room_tiers_failed = True
                LOG.exception("Could not work out the order of the rooms for the upload: files go oldest first")
            return ()
        self._room_tiers_failed = False
        return groups if any(groups) else ()

    async def _worker(self) -> None:
        queue = self._queue
        while True:
            path = await queue.get()
            try:
                if self._intake_paused.is_set():
                    continue  # still `pending` in the journal: it goes out at the next start
                await self._upload_one(path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if is_transient(exc):  # the network, not a bug: one line, the attempt is counted all the same
                    LOG.warning("Uploading %s failed: %s", path, f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
                else:
                    LOG.exception("Unexpected failure while uploading %s", path)
                self._failed(path, exc)
            finally:
                self._queued.discard(path)
                queue.task_done()

    def _failed(self, path: str, exc: BaseException) -> None:
        journal = self._journal
        assert journal is not None
        record = journal.get(path)
        if record is None:
            return
        if record.state == states.UPLOADING and record.stage == states.STAGE_SEND and not isinstance(
            exc, (tg_errors.RPCError, UserbotUnavailable)
        ):
            # The message request may have reached Telegram, and nothing says it did not: this is not a failure that is retried
            # (it would send the file twice) but an unconfirmed delivery, which the reconciler looks for in the topic. An
            # explicit refusal never gets here with the send stage: `_send` has put such a file back at the file stage.
            self._unconfirmed(journal, record, exc)
            return
        # `begin_upload` counts the attempt; a failure before it (the probe, the checks) has to count it here, or the
        # same file would fail every few seconds for ever.
        spend = record.state != states.UPLOADING
        attempts = record.attempts + (1 if spend else 0)
        terminal = attempts >= self.settings.max_attempts
        delay = min(self.timing.retry_backoff_cap_seconds, self.timing.retry_backoff_base_seconds * (2 ** max(0, attempts - 1)))
        journal.mark_failed(
            path, str(exc) or type(exc).__name__, None if terminal else time.time() + delay, spend_attempt=spend
        )
        self.notices.emit(
            record.folder,
            tr(
                EVENT_UPLOAD_ERROR, attempt=attempts, limit=self.settings.max_attempts, reason=reason_of(exc, 100),
                retry="" if terminal else tr("; retrying in {seconds:.0f} s", seconds=delay),
            ),
        )

    def _unconfirmed(self, journal: UploadJournal, record: FileRecord, exc: BaseException) -> None:
        reason = str(exc) or type(exc).__name__
        try:
            retry_write(lambda: journal.mark_uncertain(record.path, reason), self.timing.journal_write_tries)
        except sqlite3.Error:
            # Still at the send stage in the journal: the next start makes it unconfirmed (`recover_interrupted`), and this run
            # never offers it again (only `pending` and `failed` files are queued).
            LOG.exception("Could not mark %s as unconfirmed", record.path)
            return
        self.notices.emit(record.folder, tr(EVENT_UNCONFIRMED, reason=reason_of(exc)))

    async def _upload_one(self, path_text: str) -> None:
        """One file, start to finish. Each step either hands on or has already put the file off / marked it, and returns None."""
        journal = self._journal
        assert journal is not None
        record = journal.get(path_text)
        if record is None or record.state not in (states.PENDING, states.FAILED):
            return
        checked = await self._check(path_text, record)
        if checked is None or not journal.begin_upload(path_text):
            return
        prepared = await self._prepare(path_text, record, checked)
        if prepared is None:
            return
        message_id = await self._send(path_text, record, checked, prepared)
        if message_id is None:
            return
        # Nothing may come between a confirmed send and its record in the journal.
        removed = await self.reconciler.confirm_delivery(path_text, prepared.chat_id, prepared.thread_id, message_id)
        self.notices.emit(
            record.folder,
            tr("uploaded to Telegram · {size:.0f} MB · deleted from disk", size=checked.size / 1e6) if removed
            else tr("uploaded to Telegram · {size:.0f} MB", size=checked.size / 1e6),
        )

    async def _check(self, path_text: str, record: FileRecord) -> _Checked | None:
        """Can the file go out now? If not, it is skipped for good or put off, and None comes back."""
        journal, userbot = self._journal, self._userbot
        assert journal is not None and userbot is not None
        try:
            size = record.path.stat().st_size
        except (FileNotFoundError, NotADirectoryError):
            journal.mark_skipped(path_text, states.MISSING, tr("the file was deleted or moved"))
            return None
        except OSError as exc:  # a lock, a drive that hiccuped: not a verdict on the file (it would be skipped for good)
            LOG.warning("Could not look at %s: %s", record.path, exc)
            self._failed(path_text, exc)  # spends an attempt, like a file that is never checked
            return None
        if size < self.settings.min_file_bytes:
            journal.mark_skipped(path_text, states.SKIPPED_SMALL, tr("the file is smaller than the minimum size"))
            return None
        if size > self.settings.upload_limit_bytes:
            journal.mark_skipped(path_text, states.SKIPPED_LARGE, tr("the file exceeds the limit ({size} bytes)", size=size))
            return None
        if not await userbot.wait_ready(self.timing.ready_wait_seconds):
            journal.defer(path_text, self.timing.offline_delay_seconds)
            return None
        if size > userbot.max_upload_bytes:
            journal.mark_skipped(path_text, states.SKIPPED_LARGE, tr("the file exceeds the limit of the Telegram account"))
            return None
        try:
            info: MediaInfo = await asyncio.to_thread(self.media.probe, record.path)
        except MediaBusy as exc:
            busy = self._probe_busy[path_text] = self._probe_busy.get(path_text, 0) + 1
            if busy >= self.timing.probe_busy_limit:
                self._probe_busy.pop(path_text, None)
                self._failed(path_text, exc)  # spends an attempt: a file that is never checked ends as a failure
                return None
            journal.defer(path_text, self.timing.probe_retry_seconds, str(exc))
            self.notices.throttled("probe", record.folder, tr("the file cannot be checked yet: {reason}", reason=reason_of(exc)))
            return None
        except MediaError as exc:
            journal.mark_skipped(path_text, states.SKIPPED_INVALID, tr("not a video: {reason}", reason=reason_of(exc)))
            return None
        self._probe_busy.pop(path_text, None)
        if info.duration < self.settings.min_duration_seconds:
            journal.mark_skipped(path_text, states.SKIPPED_SHORT, tr("shorter than the minimum ({seconds:.0f} s)", seconds=info.duration))
            return None
        return _Checked(size, info)

    async def _prepare(self, path_text: str, record: FileRecord, checked: _Checked) -> _Prepared | None:
        """The room's topic and the thumbnail. The attempt has begun: every way out here gives it back (`defer`)."""
        journal = self._journal
        assert journal is not None
        title, display_name = self.topics.room_info(record)
        thumbnail_path = self.paths.tmp_dir / f"{hashlib.sha1(path_text.encode('utf-8')).hexdigest()[:16]}.jpg"
        try:
            chat_id, thread_id = await self.topics.ensure_topic(record.room_key, title, self.topics.topic_aliases(record, display_name))
            thumbnail = await asyncio.to_thread(
                self.media.thumbnail, record.path, thumbnail_path, min(1.0, checked.info.duration / 2)
            )
        except asyncio.CancelledError:
            journal.defer(path_text, 0, tr("interrupted before the upload began"))
            thumbnail_path.unlink(missing_ok=True)
            raise
        except RetryLater as exc:  # a long flood wait was turned down (see `Userbot._call`): the file waits, no attempt is spent
            wait = tr("Telegram asks to wait {seconds:.0f} s", seconds=exc.seconds)
            journal.defer(path_text, exc.seconds, wait)
            self.notices.throttled("flood", record.folder, wait)
            return None
        except (UserbotUnavailable, ConnectionError, TimeoutError, asyncio.TimeoutError) as exc:
            journal.defer(path_text, self.timing.offline_delay_seconds, str(exc))
            self.notices.throttled("topic", record.folder, tr("upload postponed: {reason}", reason=reason_of(exc, 100)))
            return None
        except (TopicUnavailable, tg_errors.RPCError) as exc:
            # No right to manage topics, topic creation refused, forum switched off...: it concerns the whole room,
            # not this file. Wait and retry without spending an attempt; the dashboard shows the reason.
            journal.defer(path_text, self.timing.topic_retry_seconds, str(exc))
            self.notices.throttled(f"topic:{record.room_key}", record.folder, tr(EVENT_TOPIC_UNAVAILABLE, reason=reason_of(exc, 100)))
            return None
        return _Prepared(chat_id, thread_id, thumbnail, thumbnail_path, self._caption(record, checked.info, display_name, self.topics.room_link(record)))

    async def _send(self, path_text: str, record: FileRecord, checked: _Checked, prepared: _Prepared) -> int | None:
        """The upload and the message. The message id, or None when the delivery was put off or left for reconciling.

        The transfer is registered only around the send itself: the exit waits for registered transfers, not for the
        topic lookup or the thumbnail.
        """
        journal, userbot = self._journal, self._userbot
        assert journal is not None and userbot is not None
        handle = UploadHandle(record.path.name, checked.size)
        self._uploads[path_text] = handle
        try:
            return await userbot.send_video(
                record.path,
                caption=prepared.caption,
                thread_id=prepared.thread_id,
                marker=record.marker,
                duration=checked.info.duration,
                width=checked.info.width,
                height=checked.info.height,
                thumbnail=prepared.thumbnail,
                handle=handle,
                before_send=lambda: journal.mark_sending(path_text, prepared.chat_id, prepared.thread_id),
                send_rejected=lambda: journal.mark_unsent(path_text),
            )
        except asyncio.CancelledError:
            if handle.stage == "send":
                journal.mark_uncertain(path_text, tr("interrupted while the message was being sent"))
            else:
                journal.defer(path_text, 0, tr("interrupted before the message was sent"))
            raise
        except DeliveryUncertain as exc:
            journal.mark_uncertain(path_text, str(exc))
            self.notices.emit(record.folder, tr(EVENT_UNCONFIRMED, reason=reason_of(exc)))
        except RetryLater as exc:
            wait = tr("Telegram asks to wait {seconds:.0f} s", seconds=exc.seconds)
            journal.defer(path_text, exc.seconds, wait)
            self.notices.emit(record.folder, wait)
        except UserbotUnavailable as exc:
            journal.defer(path_text, self.timing.offline_delay_seconds, str(exc))
        except tg_errors.RPCError as exc:
            if not _topic_gone(exc):
                journal.mark_unsent(path_text)  # Telegram refused the message: at the send stage it would be taken for unconfirmed
                raise
            # The remembered topic was deleted or closed by hand: forget it, the next attempt looks it up again.
            journal.forget_topic(record.room_key)
            self.topics.unblock(record.room_key)
            journal.defer(path_text, self.timing.topic_retry_seconds, str(exc))
            self.notices.throttled(f"topic:{record.room_key}", record.folder, tr(EVENT_TOPIC_GONE, reason=reason_of(exc, 100)))
        finally:
            self._uploads.pop(path_text, None)
            prepared.thumbnail_path.unlink(missing_ok=True)
        return None

    @staticmethod
    def _caption(record: FileRecord, info: MediaInfo, display_name: str, link: str) -> str:
        started = datetime.fromtimestamp(record.mtime - info.duration)
        minutes, seconds = divmod(int(info.duration), 60)
        lines = [
            display_name,
            link,
            f"{started:%Y-%m-%d %H:%M} · {minutes}:{seconds:02d}",
            record.marker,
        ]
        return "\n".join(lines)

    # --- reconciliation of unconfirmed deliveries -------------------------------------------------
    async def _reconciler(self) -> None:
        await self.reconciler.run()

    def _reconcile_thread(self, record: FileRecord) -> int | None:
        return self.reconciler.topic_to_search(record)
