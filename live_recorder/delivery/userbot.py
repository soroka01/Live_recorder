"""Telegram userbot: one long-lived Telethon client that delivers finished recordings to the forum supergroup.

Runs on the uploader's own event loop (its own thread), never on the dashboard's loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from telethon import TelegramClient, errors, functions, types, utils

from ..core.logging_setup import LOG
from ..core.vocabulary import STATE_ERROR, STATE_OFFLINE, STATE_READY, STATE_STARTING, STATE_UNAUTHORIZED
from ..i18n import localize, tr
from ..i18n.reasons import reason_of
from ..sites import TOPIC_TITLE_LIMIT, cut_utf16
from .telegram_credentials import TelegramUserSettings
from .telegram_types import (
    BIG_FILE_THRESHOLD_BYTES,
    DEFAULT_PARALLEL_PARTS,
    FLOOD_ERRORS,
    FREE_UPLOAD_LIMIT_BYTES,
    PARALLEL_UPLOAD_MAX_BYTES,
    PREMIUM_UPLOAD_LIMIT_BYTES,
    RECONCILE_SCAN_LIMIT,
    SESSION_ERRORS,
    TOPIC_PAGE_SIZE,
    UPLOAD_PART_SIZE_BYTES,
    UPLOAD_PART_SIZE_KB,
    DeliveryUncertain,
    RetryLater,
    TelegramMessageMatch,
    TelegramTiming,
    UploadHandle,
    UserbotUnavailable,
    display_name,
    new_client,
)


class Userbot:
    def __init__(
        self,
        user_settings: TelegramUserSettings,
        chat_id: int,
        parallel_parts: int = DEFAULT_PARALLEL_PARTS,
        timing: TelegramTiming | None = None,
    ) -> None:
        self.user_settings = user_settings
        self.timing = timing or TelegramTiming()  # read whenever a deadline is needed, never copied
        self.chat_id = chat_id
        self.state = STATE_STARTING
        self.error: str = ""  # why the state is not ready: a `tr()` text, shown in the language of whoever looks
        self.account_id: int | None = None
        self.account_name = ""
        self.chat_title = ""
        self.premium = False
        self.flood_until = 0.0
        self.parallel_parts = parallel_parts
        self.client: TelegramClient | None = None
        self._peer: Any = None
        self._ready = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._disconnecting: set[asyncio.Task[None]] = set()  # connections being dropped in the background (a reference keeps a task alive)

    # --- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        # (Telethon needs plain lazy tasks: the uploader runs on a loop of its own, which has no eager task factory.)
        if self._task is None:
            self._task = asyncio.create_task(self._supervise(), name="userbot")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._ready.clear()
        if self.client is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.client.disconnect(), self.timing.disconnect_timeout_seconds)
        if self._disconnecting:  # the connections dropped earlier are given the same time to say goodbye
            await asyncio.wait(self._disconnecting, timeout=self.timing.disconnect_timeout_seconds)

    @property
    def ready(self) -> bool:
        return self.state == STATE_READY and self.client is not None and self.client.is_connected()

    async def wait_ready(self, timeout: float | None = None) -> bool:
        if self.ready:
            return True
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        return self.ready

    @property
    def max_upload_bytes(self) -> int:
        return PREMIUM_UPLOAD_LIMIT_BYTES if self.premium else FREE_UPLOAD_LIMIT_BYTES

    def _set_state(self, state: str, error: str = "") -> None:
        if state != self.state or error != self.error:
            LOG.info("Telegram userbot state: %s%s", state, f" ({localize(error, 'en')})" if error else "")
        self.state = state
        self.error = error
        if state != STATE_READY:
            self._ready.clear()

    async def _supervise(self) -> None:
        delay = self.timing.reconnect_delay_seconds
        while not self._stopping:
            try:
                if self.state == STATE_READY and self.client is not None and self.client.is_connected():
                    await asyncio.sleep(self.timing.supervise_poll_seconds)
                    continue
                if self.state == STATE_READY:
                    self._set_state(STATE_OFFLINE, tr("connection lost"))
                await self._connect_once()
                delay = self.timing.reconnect_delay_seconds
            except asyncio.CancelledError:
                raise
            except SESSION_ERRORS as exc:
                self._set_state(STATE_UNAUTHORIZED, tr("{error}: the session is no longer valid", error=type(exc).__name__))
                await asyncio.sleep(self.timing.session_error_retry_seconds)
            except _Unauthorized:
                self._set_state(STATE_UNAUTHORIZED, tr("the session is not authorized: restart the program and sign in"))
                await asyncio.sleep(self.timing.session_error_retry_seconds)
            except ValueError as exc:
                self._set_state(STATE_ERROR, reason_of(exc))
                await asyncio.sleep(self.timing.config_error_retry_seconds)
            except Exception as exc:
                self._set_state(
                    STATE_OFFLINE,
                    tr("{error}: {reason}", error=type(exc).__name__, reason=reason_of(exc, 198 - len(type(exc).__name__))),
                )
                LOG.warning("Telegram userbot connection failed: %s", exc)
                await asyncio.sleep(delay)
                delay = min(self.timing.reconnect_delay_cap_seconds, delay * 2)

    async def _connect_once(self) -> None:
        if self.client is None:
            self.client = new_client(self.user_settings, flood_sleep_threshold=0, timing=self.timing)
        client = self.client
        step = tr("connecting")
        try:
            await asyncio.wait_for(client.connect(), self.timing.connect_timeout_seconds)
            step = tr("signing in to the account")
            me = await asyncio.wait_for(self._authorize(client), self.timing.handshake_timeout_seconds)
            self.account_id = int(me.id)
            self.account_name = display_name(me)
            self.premium = bool(getattr(me, "premium", False))
            step = tr("looking for the group")
            await asyncio.wait_for(self._resolve_peer(client), self.timing.resolve_timeout_seconds)
        except asyncio.TimeoutError:
            message = tr("Telegram is not responding ({step})", step=step)
            self._drop_connection(message)
            raise ConnectionError(message) from None
        self._set_state(STATE_READY)
        self._ready.set()

    @staticmethod
    async def _authorize(client: TelegramClient) -> Any:
        if not await client.is_user_authorized():
            raise _Unauthorized
        return await client.get_me()

    def _drop_connection(self, reason: str) -> None:
        """Forget a connection that stopped answering: the supervisor builds a fresh client."""
        client, self.client = self.client, None
        self._set_state(STATE_OFFLINE, reason)
        if client is not None:
            task = asyncio.ensure_future(self._safe_disconnect(client))
            self._disconnecting.add(task)
            task.add_done_callback(self._disconnecting.discard)

    async def _safe_disconnect(self, client: TelegramClient) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.disconnect(), self.timing.disconnect_timeout_seconds)

    async def _resolve_peer(self, client: TelegramClient) -> None:
        try:
            peer = await client.get_input_entity(self.chat_id)
        except ValueError:
            # A fresh session knows no entities yet: walk the dialogs until the group shows up.
            async for dialog in client.iter_dialogs():
                if dialog.id == self.chat_id:
                    break
            try:
                peer = await client.get_input_entity(self.chat_id)
            except ValueError:
                raise ValueError(tr("the Telegram group {chat_id} is not found among the chats of this account", chat_id=self.chat_id)) from None
        entity = await client.get_entity(peer)
        if utils.get_peer_id(entity) != self.chat_id:
            raise ValueError(tr("the Telegram group found does not match telegram.chat_id"))
        if not isinstance(entity, types.Channel) or not entity.megagroup or not entity.forum:
            raise ValueError(tr("the Telegram group must be a forum: a supergroup with topics turned on"))
        self._peer = peer
        self.chat_title = str(getattr(entity, "title", "") or "")

    # --- requests ----------------------------------------------------------
    def _require_ready(self) -> TelegramClient:
        if not self.ready or self.client is None:
            if self.error:
                raise UserbotUnavailable(tr("Telegram is not connected ({state}: {error})", state=self.state, error=self.error))
            raise UserbotUnavailable(tr("Telegram is not connected ({state})", state=self.state))
        return self.client

    @contextlib.contextmanager
    def _session_guard(self):
        """A session revoked while connected means nothing was sent: report it as unavailable, not as a failure."""
        try:
            yield
        except SESSION_ERRORS as exc:
            self._set_state(STATE_UNAUTHORIZED, tr("{error}: the session is no longer valid", error=type(exc).__name__))
            raise UserbotUnavailable(tr("the Telegram session is no longer valid ({error})", error=type(exc).__name__)) from exc

    async def _call(
        self,
        request: Any,
        before: Callable[[], None] | None = None,
        timeout: float | None = None,
        rejected: Callable[[], None] | None = None,
    ) -> Any:
        """One RPC; a FloodWait rejects the request outright, so it is safe to wait and repeat it.

        `rejected` runs when a flood wait turned the request down: whatever `before` announced is not true any more.

        `before` runs right before every actual send, after any flood-control pause.

        A flood wait longer than `timing.flood_wait_cap_seconds` is not slept through (the caller may hold the topic lock):
        `rejected` runs and `RetryLater` is raised, which the caller treats as "not sent, try again later".
        """
        client = self._require_ready()
        if timeout is None:
            timeout = self.timing.request_timeout_seconds
        while True:
            # One flood wait pauses every worker, not only the one that was rejected.
            if (pause := self.flood_until - time.monotonic()) > 0:
                if pause > self.timing.flood_wait_cap_seconds:
                    raise RetryLater(pause, f"Telegram flood wait, {pause:.0f}s left")  # nothing was announced yet
                await asyncio.sleep(pause)
            try:
                if before is not None:
                    before()
                with self._session_guard():
                    return await asyncio.wait_for(client(request), timeout)
            except asyncio.TimeoutError:
                if client is self.client:
                    self._drop_connection(f"Telegram did not answer {type(request).__name__} in {timeout:.0f}s")
                raise
            except FLOOD_ERRORS as exc:
                self.flood_until = max(self.flood_until, time.monotonic() + exc.seconds + 1)
                LOG.warning("Telegram flood wait: sleeping %s s before repeating %s", exc.seconds, type(request).__name__)
                if rejected is not None:
                    rejected()
                if exc.seconds + 1 > self.timing.flood_wait_cap_seconds:
                    raise RetryLater(exc.seconds + 1, f"Telegram flood wait {exc.seconds}s") from exc

    async def list_topics(self) -> dict[str, int]:
        """Casefolded topic title -> topic id."""
        topics: dict[str, int] = {}
        for topic in await self._forum_topics():
            topics.setdefault(topic.title.strip().casefold(), int(topic.id))
        return topics

    async def topic_titles(self) -> dict[int, str]:
        """Topic id -> its title as it is in Telegram, for every topic of the group (the inverse of `list_topics`, with the case kept
        and with the topics that share a title all present)."""
        return {int(topic.id): topic.title.strip() for topic in await self._forum_topics()}

    async def _forum_topics(self) -> list[types.ForumTopic]:
        """Every topic of the group, page by page, in the order Telegram gives them."""
        found: list[types.ForumTopic] = []
        offset_date = None
        offset_id = 0
        offset_topic = 0
        while True:
            result = await self._call(
                functions.messages.GetForumTopicsRequest(
                    peer=self._peer,
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_topic=offset_topic,
                    limit=TOPIC_PAGE_SIZE,
                    q="",
                )
            )
            batch = [topic for topic in result.topics if isinstance(topic, types.ForumTopic)]
            found.extend(batch)
            if len(batch) < TOPIC_PAGE_SIZE:
                break
            last = batch[-1]
            next_offset = (int(last.id), int(last.top_message))
            if next_offset == (offset_topic, offset_id):
                break
            offset_topic, offset_id = next_offset
            # Telegram pages by the date of the topic's last message, not by the date the topic was created: with the
            # creation date the next page comes back empty and every topic past the first page is lost.
            top_message = next((m for m in getattr(result, "messages", []) if int(getattr(m, "id", 0)) == offset_id), None)
            offset_date = getattr(top_message, "date", None) or last.date
        return found

    async def _topic_by_title(self, title: str) -> int | None:
        result = await self._call(
            functions.messages.GetForumTopicsRequest(
                peer=self._peer, offset_date=None, offset_id=0, offset_topic=0, limit=TOPIC_PAGE_SIZE, q=title
            )
        )
        wanted = title.strip().casefold()
        for topic in result.topics:
            if isinstance(topic, types.ForumTopic) and topic.title.strip().casefold() == wanted:
                return int(topic.id)
        return None

    async def create_topic(self, title: str) -> int:
        title = cut_utf16(title.strip(), TOPIC_TITLE_LIMIT)
        existing = await self._topic_by_title(title)
        if existing is not None:
            return existing
        result = await self._call(
            functions.messages.CreateForumTopicRequest(peer=self._peer, title=title, random_id=_random_id())
        )
        for update in getattr(result, "updates", []):
            message = getattr(update, "message", None)
            action = getattr(message, "action", None)
            if isinstance(action, types.MessageActionTopicCreate) and getattr(message, "id", None):
                return int(message.id)
        created = await self._topic_by_title(title)
        if created is None:
            raise RuntimeError(tr("Telegram did not return the topic it created: {title}", title=title))
        return created

    async def rename_topic(self, thread_id: int, title: str) -> None:
        """Give the forum topic a new title (Telegram's editForumTopic: only the title is sent, so the icon and the rest stay).
        A topic that already has this title is not an error. Errors and flood waits are those of `_call`."""
        title = cut_utf16(title.strip(), TOPIC_TITLE_LIMIT).rstrip()
        if not title:
            raise ValueError(tr("the title of a Telegram topic cannot be empty"))
        try:
            await self._call(functions.messages.EditForumTopicRequest(peer=self._peer, topic_id=int(thread_id), title=title))
        except errors.RPCError as exc:
            if not _topic_not_modified(exc):
                raise

    async def send_video(
        self,
        path: Path,
        *,
        caption: str,
        thread_id: int,
        marker: str,
        duration: float | None,
        width: int | None,
        height: int | None,
        thumbnail: Path | None,
        handle: UploadHandle,
        before_send: Callable[[], None] | None = None,
        send_rejected: Callable[[], None] | None = None,
    ) -> int:
        """Upload a video into a topic and return the message id.

        Failures before the final request ("upload" stage) leave nothing in Telegram and are safe to retry.
        A failure of the final request raises DeliveryUncertain unless Telegram explicitly rejected it.
        `before_send` runs right before the message request; `send_rejected` when a flood wait turned that request down.
        """
        client = self._require_ready()
        handle.stage = "upload"
        handle.sent = 0
        uploaded, thumb = await self._upload_media(client, path, thumbnail, handle)
        request, random_id = self._send_request(path, caption, thread_id, duration, width, height, uploaded, thumb)
        return await self._send_confirmed(request, random_id, thread_id, marker, path.name, handle, before_send, send_rejected)

    async def _upload_media(
        self, client: TelegramClient, path: Path, thumbnail: Path | None, handle: UploadHandle
    ) -> tuple[Any, Any]:
        """The file (and its thumbnail) into Telegram's storage. Nothing is visible in the chat yet."""

        def progress(sent: int, _total: int) -> None:
            handle.sent = sent

        try:
            with self._session_guard():
                uploaded = await self._upload_with_watchdog(client, path, handle, progress)
                thumb = (
                    await asyncio.wait_for(client.upload_file(thumbnail), self.timing.request_timeout_seconds)
                    if thumbnail is not None
                    else None
                )
        except FLOOD_ERRORS as exc:
            raise RetryLater(exc.seconds + 1, f"Telegram flood wait {exc.seconds}s") from exc
        return uploaded, thumb

    def _send_request(
        self,
        path: Path,
        caption: str,
        thread_id: int,
        duration: float | None,
        width: int | None,
        height: int | None,
        uploaded: Any,
        thumb: Any,
    ) -> tuple[Any, int]:
        attributes: list[Any] = []
        if duration and width and height:
            attributes.append(
                types.DocumentAttributeVideo(
                    duration=float(duration), w=int(width), h=int(height), supports_streaming=True
                )
            )
        attributes.append(types.DocumentAttributeFilename(file_name=path.name))
        media = types.InputMediaUploadedDocument(
            file=uploaded, mime_type="video/mp4", attributes=attributes, thumb=thumb
        )
        random_id = _random_id()
        request = functions.messages.SendMediaRequest(
            peer=self._peer,
            media=media,
            message=caption,
            random_id=random_id,
            reply_to=types.InputReplyToMessage(reply_to_msg_id=int(thread_id)),
        )
        return request, random_id

    async def _send_confirmed(
        self,
        request: Any,
        random_id: int,
        thread_id: int,
        marker: str,
        filename: str,
        handle: UploadHandle,
        before_send: Callable[[], None] | None,
        send_rejected: Callable[[], None] | None,
    ) -> int:
        """The message request, and the message id it produced.

        Until Telegram has answered, only an explicit rejection is "not sent". Once it has answered, the message is
        in the chat: whatever goes wrong while finding its id is DeliveryUncertain, never a reason to send it again.
        """
        result = await self._request_message(request, handle, before_send, send_rejected)
        return await self._message_id(result, random_id, thread_id, marker, filename, handle)

    async def _request_message(
        self,
        request: Any,
        handle: UploadHandle,
        before_send: Callable[[], None] | None,
        send_rejected: Callable[[], None] | None,
    ) -> Any:
        """The message request itself: Telegram's answer (None when it says the random id was used before)."""

        def mark_sending() -> None:
            handle.stage = "send"
            handle.sent = handle.total
            if before_send is not None:
                before_send()

        def mark_rejected() -> None:  # a flood wait: nothing was sent, the delivery is back at the upload stage
            handle.stage = "upload"
            if send_rejected is not None:
                send_rejected()

        try:
            return await self._call(request, before=mark_sending, rejected=mark_rejected, timeout=self.timing.send_timeout_seconds)
        except errors.RandomIdDuplicateError:
            return None
        except (errors.ServerError, errors.TimedOutError) as exc:
            # Telegram's own trouble: the request may well have been carried out, so it is reconciled, never resent.
            raise DeliveryUncertain(f"{type(exc).__name__}: {exc}") from exc
        except (errors.RPCError, UserbotUnavailable, RetryLater):
            # Telegram answered with an error, or the link was already down, or a long flood wait was turned down
            # (`_call` has put the delivery back at the upload stage): the message was not accepted.
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise DeliveryUncertain(f"{type(exc).__name__}: {exc}") from exc

    async def _message_id(
        self, result: Any, random_id: int, thread_id: int, marker: str, filename: str, handle: UploadHandle
    ) -> int:
        """The id of the message Telegram accepted: from its answer, else by looking for it in the topic."""
        try:
            message_id = _message_id_for(result, random_id)
            if message_id is not None:
                return message_id
            matches = await self.find_uploaded(
                thread_id=thread_id,
                marker=marker,
                filename=filename,
                file_size=handle.total,
                window_start=None,
                window_end=None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise DeliveryUncertain(
                tr("the message was sent, but its number could not be read: {error}: {reason}", error=type(exc).__name__, reason=exc)
            ) from exc
        if len(matches) == 1:
            return matches[0].message_id
        raise DeliveryUncertain(tr("Telegram did not confirm the delivered message"))

    async def _upload_file(
        self,
        client: TelegramClient,
        path: Path,
        handle: UploadHandle,
        progress: Callable[[int, int], None],
    ) -> Any:
        size = path.stat().st_size
        if self.parallel_parts > 1 and BIG_FILE_THRESHOLD_BYTES < size <= PARALLEL_UPLOAD_MAX_BYTES:
            return await self._upload_big_parallel(client, path, size, handle)
        return await client.upload_file(
            path, file_name=path.name, progress_callback=progress, part_size_kb=UPLOAD_PART_SIZE_KB
        )

    async def _upload_big_parallel(
        self,
        client: TelegramClient,
        path: Path,
        size: int,
        handle: UploadHandle,
    ) -> types.InputFileBig:
        """Big-file upload with several parts in flight; any failure cancels the rest and restarts the file later."""
        part_size = UPLOAD_PART_SIZE_BYTES
        part_count = (size + part_size - 1) // part_size
        file_id = _random_id()
        uploaded = 0

        async def send(index: int, data: bytes) -> None:
            nonlocal uploaded
            ok = await asyncio.wait_for(
                client(functions.upload.SaveBigFilePartRequest(file_id, index, part_count, data)),
                self.timing.request_timeout_seconds,
            )
            if not ok:
                raise RuntimeError(tr("Telegram rejected part {index}/{count} of the file", index=index + 1, count=part_count))
            uploaded += len(data)
            handle.sent = uploaded

        pending: set[asyncio.Future[None]] = set()
        try:
            with path.open("rb") as stream:
                for index in range(part_count):
                    data = stream.read(part_size)
                    while len(pending) >= self.parallel_parts:
                        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        for finished in done:
                            finished.result()
                    pending.add(asyncio.ensure_future(send(index, data)))
            if pending:
                await asyncio.gather(*pending)
        except BaseException:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise
        return types.InputFileBig(id=file_id, parts=part_count, name=path.name)

    async def _upload_with_watchdog(
        self,
        client: TelegramClient,
        path: Path,
        handle: UploadHandle,
        progress: Callable[[int, int], None],
    ) -> Any:
        """upload_file with a stall detector: no new part for `timing.upload_stall_seconds` means a dead connection."""
        task = asyncio.ensure_future(self._upload_file(client, path, handle, progress))
        last_sent = handle.sent
        idle_since = time.monotonic()
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self.timing.upload_watch_interval_seconds)
                if done:
                    return task.result()
                if handle.sent != last_sent:
                    last_sent, idle_since = handle.sent, time.monotonic()
                elif time.monotonic() - idle_since > self.timing.upload_stall_seconds:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                    stalled = tr("the upload stalled for {seconds:.0f} s", seconds=self.timing.upload_stall_seconds)
                    if client is self.client:
                        self._drop_connection(stalled)
                    raise ConnectionError(stalled)
        except asyncio.CancelledError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task  # its own clean-up (the parts in flight) is over before the cancellation goes on
            raise

    async def _recent_messages(self, client: TelegramClient, thread_id: int) -> list[Any]:
        return [m async for m in client.iter_messages(self._peer, reply_to=int(thread_id), limit=RECONCILE_SCAN_LIMIT)]

    async def find_uploaded(
        self,
        *,
        thread_id: int,
        marker: str,
        filename: str,
        file_size: int,
        window_start: float | None,
        window_end: float | None,
    ) -> list[TelegramMessageMatch]:
        """Own messages in a topic that match a recording by marker, file name and exact size."""
        client = self._require_ready()
        lower = datetime.fromtimestamp(window_start, tz=timezone.utc) if window_start else None
        upper = datetime.fromtimestamp(window_end, tz=timezone.utc) if window_end else None
        matches: list[TelegramMessageMatch] = []
        try:
            with self._session_guard():
                messages = await asyncio.wait_for(self._recent_messages(client, thread_id), self.timing.reconcile_scan_timeout_seconds)
        except asyncio.TimeoutError:
            if client is self.client:
                self._drop_connection(f"Telegram did not answer the topic scan in {self.timing.reconcile_scan_timeout_seconds:.0f}s")
            raise
        for message in messages:
            if lower and message.date < lower:
                break
            if upper and message.date > upper:
                continue
            if int(getattr(message, "sender_id", 0) or 0) != self.account_id:
                continue
            document = getattr(message, "document", None)
            if document is None or int(getattr(document, "size", -1)) != file_size:
                continue
            found_name = next(
                (
                    Path(attribute.file_name).name
                    for attribute in document.attributes
                    if isinstance(attribute, types.DocumentAttributeFilename)
                ),
                None,
            )
            if found_name != Path(filename).name or marker not in (message.message or ""):
                continue
            matches.append(TelegramMessageMatch(self.chat_id, int(thread_id), int(message.id)))
        return matches


class _Unauthorized(Exception):
    pass


_TOPIC_NOT_MODIFIED = getattr(errors, "TopicNotModifiedError", ())  # a class of its own in newer Telethon versions; 1.45 has none


def _topic_not_modified(exc: BaseException) -> bool:
    """Telegram's answer to renaming a topic to the title it already has: not a failure."""
    return isinstance(exc, _TOPIC_NOT_MODIFIED) or getattr(exc, "message", None) == "TOPIC_NOT_MODIFIED"


def _random_id() -> int:
    value = int.from_bytes(os.urandom(8), "big", signed=True)
    return value or 1


def _message_id_for(result: Any, random_id: int) -> int | None:
    if isinstance(result, types.UpdateShortSentMessage):
        return int(result.id)
    for update in getattr(result, "updates", []) or []:
        if isinstance(update, types.UpdateMessageID) and update.random_id == random_id:
            return int(update.id)
    return None
