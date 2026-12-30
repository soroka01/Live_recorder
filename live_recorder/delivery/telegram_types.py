"""What the Telegram userbot is made of apart from the client class: the errors it raises, the limits, the deadlines
(`TelegramTiming`, defined here next to its only user), the live state of one transfer, and the helpers that make a
Telethon client and name an account."""
from __future__ import annotations

import asyncio
import contextlib
import random
import time
from dataclasses import dataclass, field
from typing import Any

from telethon import TelegramClient, errors, utils
from telethon.tl.core.gzippacked import GzipPacked

from ..core.logging_setup import LOG
from .telegram_credentials import TelegramUserSettings


@dataclass(frozen=True)
class TelegramMessageMatch:
    chat_id: int
    thread_id: int
    message_id: int


# Telegram: 2000 MiB for regular accounts, 4000 MiB for Premium. Slightly lower decimal values keep a margin.
FREE_UPLOAD_LIMIT_BYTES = 2_000_000_000
PREMIUM_UPLOAD_LIMIT_BYTES = 4_000_000_000
TOPIC_PAGE_SIZE = 100
RECONCILE_SCAN_LIMIT = 500


@dataclass(frozen=True)
class TelegramTiming:
    """The deadlines of the userbot. It keeps one as `self.timing` and reads it whenever it needs a value."""

    # A connection that Telegram's side (or something in between) silently stops answering must not freeze the
    # userbot forever: every network step has a deadline, and a stalled connection is dropped and rebuilt.
    connect_timeout_seconds: float = 30.0
    handshake_timeout_seconds: float = 30.0
    resolve_timeout_seconds: float = 180.0  # a fresh session may have to walk many dialogs to find the group
    request_timeout_seconds: float = 90.0
    send_timeout_seconds: float = 120.0
    reconcile_scan_timeout_seconds: float = 120.0  # the topic scan is a series of requests: it needs a deadline of its own
    disconnect_timeout_seconds: float = 10.0  # saying goodbye to Telegram must not hold the exit back
    upload_stall_seconds: float = 150.0  # no new file part for this long = the connection is dead
    upload_watch_interval_seconds: float = 5.0
    # A flood wait longer than this is not slept through (the topic lock and a worker would be held that long): the request
    # is turned down with `RetryLater` and the file waits in the journal.
    flood_wait_cap_seconds: float = 120.0
    supervise_poll_seconds: float = 5.0  # a working connection is looked at this often
    reconnect_delay_seconds: float = 3.0  # the first pause after a connection failed; it doubles up to the cap
    reconnect_delay_cap_seconds: float = 60.0
    session_error_retry_seconds: float = 30.0  # the session is not valid (any more): looked at again after this long
    config_error_retry_seconds: float = 60.0  # the group is not found or is not a forum: the owner has to change the settings
    # The quiet client's own loops (see `QuietTelegramClient`): how long it waits on the unasked updates it drops, and
    # how often it pings and saves its session.
    idle_update_wait_seconds: float = 30.0
    keepalive_interval_seconds: float = 60.0


# Telethon's own upload_file sends one 512 KB part per round trip; official clients keep several in flight.
# Measured here: 1.3 MB/s with one part, 2.8 MB/s with sixteen. Files up to 2000 MB use 512 KB parts (<= 4000 parts).
DEFAULT_PARALLEL_PARTS = 8
BIG_FILE_THRESHOLD_BYTES = 10 * 1024 * 1024
PARALLEL_UPLOAD_MAX_BYTES = 2_000_000_000

# Telegram counts requests, not bytes, and 512 KB is the largest part it accepts, so every file is sent in 512 KB parts
# (Telethon's own choice is 128 KB up to 100 MB and 256 KB up to 750 MB: two to four times the requests). The part
# count is limited to 4000 for a regular account and 8000 for Premium: a file of up to `upload_limit_bytes` (at most
# 4_194_304_000 B) is 8000 parts at the very most, and the 2 GB a regular account can send is 3815.
UPLOAD_PART_SIZE_KB = 512
UPLOAD_PART_SIZE_BYTES = UPLOAD_PART_SIZE_KB * 1024


class UserbotUnavailable(RuntimeError):
    """Telegram is not connected (yet); nothing was sent."""


# Telethon sleeps through these itself while the wait is short (and the userbot's client is told not to): each of them
# means "not now, nothing was done", and each is handled here.
FLOOD_ERRORS = (errors.FloodWaitError, errors.FloodPremiumWaitError, errors.SlowModeWaitError)

SESSION_ERRORS = (
    errors.AuthKeyDuplicatedError,
    errors.AuthKeyUnregisteredError,
    errors.SessionRevokedError,
    errors.SessionExpiredError,
    errors.UserDeactivatedError,
    errors.UserDeactivatedBanError,
)


class RetryLater(RuntimeError):
    """Telegram asked to wait (flood control); the delivery has not been sent and is not an attempt."""

    def __init__(self, seconds: float, reason: str = "") -> None:
        super().__init__(reason or f"retry in {seconds:.0f}s")
        self.seconds = float(seconds)


class DeliveryUncertain(RuntimeError):
    """The send request may have reached Telegram; the message must be reconciled before any resend."""


def is_transient(exc: BaseException) -> bool:
    """Trouble on the way to Telegram, not an answer from it: it says nothing about whether a message exists."""
    return isinstance(
        exc,
        (UserbotUnavailable, RetryLater, ConnectionError, TimeoutError, asyncio.TimeoutError,
         errors.FloodError, errors.ServerError, errors.TimedOutError),
    )


@dataclass
class UploadHandle:
    """Live state of one delivery; the UI reads it, the userbot updates it."""

    name: str
    total: int
    sent: int = 0
    # queued -> upload (file parts; nothing visible in Telegram yet) -> send (the message request is in flight)
    stage: str = "queued"
    started_at: float = field(default_factory=time.monotonic)


def cryptg_available() -> bool:
    try:
        import cryptg  # noqa: F401
    except ImportError:
        return False
    return True


# Telethon gzips every request over 512 bytes (at level 9, on the event loop) and keeps the result only if it is smaller.
# A part of a video never is, so while a file is being sent this took 38% of the loop's time (measured with py-spy), and a
# loop that is late serves the recordings' video pipes late. Only small requests are still tried.
GZIP_TRY_UP_TO_BYTES = 64 * 1024

_gzip_if_smaller_original = GzipPacked.gzip_if_smaller


def _gzip_small_requests_only(content_related: bool, data: bytes) -> bytes:
    if len(data) > GZIP_TRY_UP_TO_BYTES:
        return data
    return _gzip_if_smaller_original(content_related, data)


def install_gzip_patch() -> None:
    """Makes Telethon skip gzip for big requests. The patch is process-wide and is applied once: asking again does nothing."""
    if GzipPacked.gzip_if_smaller is not _gzip_small_requests_only:
        GzipPacked.gzip_if_smaller = staticmethod(_gzip_small_requests_only)  # type: ignore[method-assign]


class QuietTelegramClient(TelegramClient):
    """A client that never listens for updates (the uploader only sends) and whose background loops cannot hang.

    Telethon's own update loop keeps running (and asking `getDifference`) even for a client that asked for no updates;
    after a network outage it can crash on a half-finished difference and disconnect the client, which cancels every
    request in flight, uploads included. Here it is replaced by an idle loop that drops whatever arrives unasked.
    It keeps its own `self.timing` and reads it whenever a loop waits.
    """

    def __init__(self, *args: Any, timing: TelegramTiming | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.timing = timing or TelegramTiming()

    async def _update_loop(self) -> None:
        queue = getattr(self, "_updates_queue", None)
        while self.is_connected():
            if queue is None:
                await asyncio.sleep(self.timing.idle_update_wait_seconds)
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(queue.get(), self.timing.idle_update_wait_seconds)  # whatever arrives unasked is dropped

    async def _keepalive_loop(self) -> None:
        """Telethon's loop waits on `self.disconnected` with a 60 s timeout. After a transport-level flood the client can
        still count as connected while that future is already finished: `wait_for` then returns at once, the loop
        never yields and the whole event loop starves (no log lines, uploads stuck, memory growing by tens of MB/s
        from timers that are never processed: a process went from 16 to 49 GB). This version
        always sleeps first.
        """
        failing = False
        while self.is_connected():
            await asyncio.sleep(self.timing.keepalive_interval_seconds)
            try:
                await self._clean_exported_senders()
                if not self._sender._transport_connected():
                    continue
                self._sender._keepalive_ping(random.randrange(-(2**63), 2**63))
                await self._save_states_and_entities()
                await utils.maybe_async(self.session.save())
                failing = False
            except ConnectionError:
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a failed housekeeping step must not stop the loop
                # (Telethon's private names are used here: if a new version renames one, this is where it shows. Once per run of failures.)
                if not failing:
                    LOG.warning("Telegram keepalive step failed: %s", exc)
                else:
                    LOG.debug("Telegram keepalive step failed: %s", exc)
                failing = True


def new_client(
    user_settings: TelegramUserSettings,
    *,
    connection_retries: int = 3,
    receive_updates: bool = False,
    flood_sleep_threshold: int = 60,
    timing: TelegramTiming | None = None,
) -> TelegramClient:
    """receive_updates must stay on for the QR sign-in (the login token arrives as an update): that client is Telethon's
    own. Without updates the client is the `QuietTelegramClient` and Telethon's gzip of big requests is switched off.

    `flood_sleep_threshold=0` makes Telethon hand every flood wait to the caller instead of sleeping inside the
    request (up to 60 s by default): the uploader needs to know that a send was rejected, not still in flight.
    """
    user_settings.session_path.parent.mkdir(parents=True, exist_ok=True)
    options: dict[str, Any] = dict(
        connection_retries=connection_retries,
        request_retries=5,
        retry_delay=2,
        auto_reconnect=True,
        receive_updates=receive_updates,
        flood_sleep_threshold=flood_sleep_threshold,
    )
    session, api_id, api_hash = str(user_settings.session_path), user_settings.api_id, user_settings.api_hash
    if receive_updates:
        return TelegramClient(session, api_id, api_hash, **options)
    install_gzip_patch()
    return QuietTelegramClient(session, api_id, api_hash, timing=timing, **options)


INVISIBLE_CHARS = dict.fromkeys(
    [0x115F, 0x1160, 0x3164, 0xFFA0, 0x2060, 0xFEFF, *range(0x200B, 0x2010)], None
)
MAX_NAME_LENGTH = 40


def _clean(text: str) -> str:
    text = " ".join(text.translate(INVISIBLE_CHARS).split())
    return text if len(text) <= MAX_NAME_LENGTH else text[: MAX_NAME_LENGTH - 1] + "…"


def display_name(entity: Any) -> str:
    name = _clean(
        " ".join(
            str(part)
            for part in (getattr(entity, "first_name", None), getattr(entity, "last_name", None))
            if part
        )
    )
    username = getattr(entity, "username", None)
    if name and username:
        return f"{name} (@{username})"
    return name or (f"@{username}" if username else str(getattr(entity, "id", "unknown")))
