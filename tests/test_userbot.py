"""The real `Userbot.send_video` / `find_uploaded` / `_call` on a stand-in Telethon client."""
from __future__ import annotations

import asyncio
import dataclasses
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

SANDBOX = h.build_sandbox()

from telethon import errors, functions, types  # noqa: E402

from live_recorder.delivery import telegram_types as tt  # noqa: E402
from live_recorder.delivery import userbot as tg  # noqa: E402
from live_recorder.core.vocabulary import STATE_READY  # noqa: E402
from live_recorder.delivery.telegram_credentials import TelegramUserSettings  # noqa: E402


class FakeClient:
    """Answers `client(request)` from a script: an exception is raised, anything else is returned."""

    def __init__(self) -> None:
        self.script: list = []
        self.requests: list = []
        self.connected = True
        self.messages: list = []
        self.scan_forever = False
        self.disconnected = False
        self.drop_after_call = False  # the link goes down right after the message request was answered
        self.upload_error: BaseException | None = None  # raised by upload_file
        self.upload_part_sizes: list = []  # the part_size_kb of every upload_file call

    def is_connected(self) -> bool:
        return self.connected

    async def __call__(self, request):
        self.requests.append(request)
        item = self.script.pop(0) if self.script else "ok"
        if isinstance(item, BaseException):
            raise item
        if self.drop_after_call:
            self.connected = False
        if item == "no-id":
            return SimpleNamespace(updates=[])
        if callable(item):
            return item(request)
        return SimpleNamespace(updates=[types.UpdateMessageID(id=555, random_id=getattr(request, "random_id", 0))])

    async def upload_file(self, file, file_name=None, progress_callback=None, part_size_kb=None):
        self.upload_part_sizes.append(part_size_kb)
        if self.upload_error is not None:
            raise self.upload_error
        if progress_callback:
            progress_callback(10, 10)
        return types.InputFile(id=1, parts=1, name="x", md5_checksum="")

    def iter_messages(self, peer, reply_to=None, limit=None):
        async def generate():
            if self.scan_forever:
                await asyncio.sleep(30)
            for message in self.messages:
                yield message

        return generate()

    async def disconnect(self) -> None:
        self.disconnected = True


def make_userbot(tmp: Path, client: FakeClient) -> tg.Userbot:
    bot = tg.Userbot(TelegramUserSettings(1, "hash", tmp / "session"), -100500)
    bot.state = STATE_READY
    bot.client = client  # type: ignore[assignment]
    bot._peer = object()
    bot.account_id = 777
    bot._ready.set()
    return bot


class SendVideoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.video = base / "part001.mp4"
        self.video.write_bytes(b"\x00" * 4096)
        self.client = FakeClient()
        self.bot = make_userbot(base, self.client)
        self.events: list[str] = []
        self.handle = tt.UploadHandle(self.video.name, 4096)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def send(self, **extra) -> int:
        return await self.bot.send_video(
            self.video, caption="cap\nbg:abc", thread_id=9, marker="bg:abc", duration=60, width=320, height=240,
            thumbnail=None, handle=self.handle, before_send=lambda: self.events.append("before"),
            send_rejected=lambda: self.events.append("rejected"), **extra,
        )

    def delivered_message(self) -> SimpleNamespace:
        return SimpleNamespace(
            sender_id=777, date=datetime.now(timezone.utc), message="cap\nbg:abc",
            id=4321,
            document=SimpleNamespace(size=4096, attributes=[types.DocumentAttributeFilename(file_name=self.video.name)]),
        )

    async def test_the_message_id_comes_from_the_answer(self) -> None:
        self.assertEqual(await self.send(), 555)
        self.assertEqual(self.events, ["before"])
        self.assertEqual(self.handle.stage, "send")

    async def test_only_own_messages_with_the_same_size_name_and_marker_count_as_delivered(self) -> None:
        stranger = self.delivered_message()
        stranger.sender_id = 1
        other_size = self.delivered_message()
        other_size.document.size = 4095
        other_name = self.delivered_message()
        other_name.document.attributes = [types.DocumentAttributeFilename(file_name="other.mp4")]
        other_marker = self.delivered_message()
        other_marker.message = "cap\nbg:other"
        no_document = self.delivered_message()
        no_document.document = None
        good = self.delivered_message()
        for number, message in enumerate((stranger, other_size, other_name, other_marker, no_document), start=1):
            message.id = number
        self.client.messages = [stranger, other_size, other_name, other_marker, no_document, good]
        matches = await self.bot.find_uploaded(
            thread_id=9, marker="bg:abc", filename=self.video.name, file_size=4096, window_start=None, window_end=None
        )
        self.assertEqual([match.message_id for match in matches], [4321])

    async def test_an_answer_without_an_id_is_looked_up_in_the_topic(self) -> None:
        self.client.script = ["no-id"]
        self.client.messages = [self.delivered_message()]
        self.assertEqual(await self.send(), 4321)

    async def test_a_duplicate_random_id_is_looked_up_too(self) -> None:
        self.client.script = [errors.RandomIdDuplicateError(None)]
        self.client.messages = [self.delivered_message()]
        self.assertEqual(await self.send(), 4321)

    async def test_trouble_after_the_send_is_uncertain_never_a_reason_to_resend(self) -> None:
        for how, prepare in {
            "flood": lambda: setattr(self.client, "iter_messages", self.raising(errors.FloodWaitError(None, 30))),
            "rpc": lambda: setattr(self.client, "iter_messages", self.raising(errors.ChannelPrivateError(None))),
            "link": lambda: setattr(self.client, "drop_after_call", True),
            "nothing found": lambda: None,
            "twice found": lambda: setattr(self.client, "messages", [self.delivered_message(), self.delivered_message()]),
        }.items():
            self.client = FakeClient()
            self.bot.client = self.client  # type: ignore[assignment]
            self.client.script = ["no-id"]
            prepare()
            with self.assertRaises(tt.DeliveryUncertain, msg=how):
                await self.send()

    @staticmethod
    def raising(error: BaseException):
        def iter_messages(peer, reply_to=None, limit=None):
            async def generate():
                raise error
                yield  # pragma: no cover

            return generate()

        return iter_messages

    async def test_a_flood_wait_on_the_send_puts_the_delivery_back_at_the_upload_stage(self) -> None:
        self.client.script = [errors.FloodWaitError(None, 1)]
        self.assertEqual(await self.send(), 555)
        self.assertEqual(self.events, ["before", "rejected", "before"], "announced, turned down, announced again")
        self.assertEqual(self.handle.stage, "send")
        self.assertEqual(len(self.client.requests), 2)

    async def test_every_kind_of_flood_wait_is_waited_out_not_failed(self) -> None:
        # With the client told not to sleep itself, Premium-only throttling and slow mode arrive here as well.
        for error in (errors.FloodPremiumWaitError(None, 1), errors.SlowModeWaitError(None, 1)):
            self.client.script = [error]
            self.events.clear()
            self.assertEqual(await self.send(), 555, type(error).__name__)
            self.assertEqual(self.events, ["before", "rejected", "before"], type(error).__name__)

    async def test_a_flood_wait_while_the_file_goes_up_is_a_retry_not_a_failure(self) -> None:
        for error in (errors.FloodWaitError(None, 7), errors.FloodPremiumWaitError(None, 7)):
            self.client.upload_error = error
            with self.assertRaises(tt.RetryLater, msg=type(error).__name__) as caught:
                await self.send()
            self.assertGreaterEqual(caught.exception.seconds, 7)
        self.assertEqual(self.events, [], "the message request was never made")

    async def test_a_long_flood_wait_on_the_send_is_turned_down_not_slept_through(self) -> None:
        self.client.script = [errors.FloodWaitError(None, 500)]
        with self.assertRaises(tt.RetryLater) as caught:
            await asyncio.wait_for(self.send(), 5)  # it used to sleep 501 s, holding whatever lock the caller held
        self.assertEqual(caught.exception.seconds, 501)
        self.assertEqual(self.events, ["before", "rejected"], "announced, turned down: the delivery is at the upload stage again")
        self.assertEqual(self.handle.stage, "upload")
        self.assertEqual(len(self.client.requests), 1)

    async def test_a_flood_wait_that_is_already_on_is_not_slept_through_by_the_next_request_either(self) -> None:
        self.bot.flood_until = time.monotonic() + 500
        with self.assertRaises(tt.RetryLater):
            await asyncio.wait_for(self.send(), 5)
        self.assertEqual((self.events, self.client.requests), ([], []), "nothing was announced and nothing was asked")
        with self.assertRaises(tt.RetryLater):
            await asyncio.wait_for(self.bot.list_topics(), 5)  # a request that would hold the topic lock
        self.bot.timing = dataclasses.replace(self.bot.timing, flood_wait_cap_seconds=1000)
        self.bot.flood_until = 0.0
        self.client.script = [errors.FloodWaitError(None, 1)]
        self.assertEqual(await self.send(), 555, "the cap is the timing's")

    async def test_a_dropped_connection_is_disconnected_in_the_background_and_the_task_is_kept(self) -> None:
        self.bot._drop_connection("test")
        self.assertIsNone(self.bot.client)
        self.assertEqual(len(self.bot._disconnecting), 1, "a task nobody holds can be collected before it ends")
        await asyncio.sleep(0.05)
        self.assertTrue(self.client.disconnected)
        self.assertEqual(self.bot._disconnecting, set())

    async def test_the_stop_waits_for_the_connections_that_are_being_dropped(self) -> None:
        release = asyncio.Event()

        async def slow_goodbye() -> None:
            await release.wait()
            self.client.disconnected = True

        self.client.disconnect = slow_goodbye  # type: ignore[method-assign]
        self.bot._drop_connection("test")
        asyncio.get_running_loop().call_later(0.05, release.set)
        await self.bot.stop()
        self.assertTrue(self.client.disconnected)

    async def test_cancelling_the_upload_waits_for_its_task_to_clean_up(self) -> None:
        inner: list[asyncio.Task] = []
        cleaned: list[int] = []

        async def hang(client, path, handle, progress) -> None:
            inner.append(asyncio.current_task())  # type: ignore[arg-type]
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.05)  # the parts in flight are cancelled and awaited
                cleaned.append(1)

        self.bot._upload_file = hang  # type: ignore[method-assign]
        task = asyncio.create_task(self.bot._upload_with_watchdog(self.client, self.video, self.handle, lambda sent, total: None))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(cleaned, [1], "the cancellation went on only after the task had cleaned up")
        self.assertTrue(inner[0].done())

    async def test_cancel_during_the_flood_pause_leaves_the_stage_at_upload(self) -> None:
        self.client.script = [errors.FloodWaitError(None, 30)]
        task = asyncio.create_task(self.send())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if "rejected" in self.events:
                break
        self.assertIn("rejected", self.events)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.handle.stage, "upload", "the uploader must not call this one uncertain")

    async def test_a_server_error_after_all_retries_is_uncertain(self) -> None:
        self.client.script = [ValueError("Request was unsuccessful 5 time(s)")]  # what Telethon raises after its retries
        with self.assertRaises(tt.DeliveryUncertain):
            await self.send()

    async def test_trouble_on_telegrams_side_is_uncertain_never_a_rejection(self) -> None:
        for error in (errors.ServerError(None, "INTERNAL"), errors.TimedOutError(None, "Timeout")):
            self.client.script = [error]
            with self.assertRaises(tt.DeliveryUncertain, msg=type(error).__name__):
                await self.send()

    async def test_saying_goodbye_does_not_hold_the_exit_back(self) -> None:
        async def never_finishes() -> None:
            await asyncio.sleep(60)

        self.client.disconnect = never_finishes  # type: ignore[method-assign]
        self.bot.timing = dataclasses.replace(self.bot.timing, disconnect_timeout_seconds=0.3)
        started = asyncio.get_running_loop().time()
        await self.bot.stop()
        self.assertLess(asyncio.get_running_loop().time() - started, 5)

    async def test_a_plain_rejection_is_not_uncertain(self) -> None:
        self.client.script = [errors.ChatWriteForbiddenError(None)]
        with self.assertRaises(errors.ChatWriteForbiddenError):
            await self.send()

    async def test_the_topic_scan_has_a_deadline_and_drops_a_dead_connection(self) -> None:
        self.client.scan_forever = True
        self.bot.timing = dataclasses.replace(self.bot.timing, reconcile_scan_timeout_seconds=0.2)
        with self.assertRaises(asyncio.TimeoutError):
            await self.bot.find_uploaded(
                thread_id=9, marker="bg:abc", filename=self.video.name, file_size=4096, window_start=None, window_end=None
            )
        self.assertIsNone(self.bot.client, "the stalled connection is forgotten so a fresh one is built")
        await asyncio.sleep(0.1)
        self.assertTrue(self.client.disconnected)


class DestinationTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_wrong_group_is_reported_with_the_key_of_the_config(self) -> None:
        class Client:
            async def get_input_entity(self, chat_id):
                return "peer"

            async def get_entity(self, peer):
                return SimpleNamespace(title="Another group")

        with tempfile.TemporaryDirectory() as folder:
            bot = make_userbot(Path(folder), FakeClient())
            with mock.patch.object(tg.utils, "get_peer_id", return_value=bot.chat_id + 1), self.assertRaises(ValueError) as caught:
                await bot._resolve_peer(Client())
        self.assertIn("telegram.chat_id", str(caught.exception))
        self.assertNotIn("recordings_chat_id", str(caught.exception), "there is no such key in config.json")

    async def test_what_the_panel_shows_of_a_wrong_destination_is_in_russian(self) -> None:
        class Client:
            async def get_input_entity(self, chat_id):
                return "peer"

            async def get_entity(self, peer):
                return SimpleNamespace(title="Not a forum")

        class Unknown:
            async def get_input_entity(self, chat_id):
                raise ValueError("unknown")

            def iter_dialogs(self):
                async def generate():
                    return
                    yield

                return generate()

        with tempfile.TemporaryDirectory() as folder:
            bot = make_userbot(Path(folder), FakeClient())
            with mock.patch.object(tg.utils, "get_peer_id", return_value=bot.chat_id), self.assertRaises(ValueError) as plain:
                await bot._resolve_peer(Client())
            with self.assertRaises(ValueError) as missing:
                await bot._resolve_peer(Unknown())
        self.assertEqual(str(plain.exception), "группа Telegram должна быть форумом: супергруппой с включёнными темами")
        self.assertEqual(str(missing.exception), f"группа Telegram {bot.chat_id} не найдена среди чатов этого аккаунта")

    async def test_a_connection_that_does_not_answer_is_described_in_russian(self) -> None:
        async def never(*args, **kwargs):
            await asyncio.sleep(60)

        class Silent(FakeClient):
            async def connect(self):
                await never()

        with tempfile.TemporaryDirectory() as folder:
            bot = make_userbot(Path(folder), Silent())
            bot.timing = dataclasses.replace(bot.timing, connect_timeout_seconds=0.1)
            with self.assertRaises(ConnectionError) as caught:
                await bot._connect_once()
        self.assertEqual(str(caught.exception), "Telegram не отвечает (подключение)")
        self.assertEqual(bot.error, "Telegram не отвечает (подключение)")


class ClientTests(unittest.TestCase):
    def test_the_parallel_parts_are_a_constructor_argument(self) -> None:
        user_settings = TelegramUserSettings(1, "hash", Path("session"))
        self.assertEqual(tg.Userbot(user_settings, -100).parallel_parts, tt.DEFAULT_PARALLEL_PARTS)
        self.assertEqual(tg.Userbot(user_settings, -100, 3).parallel_parts, 3)

    def test_the_userbot_gets_every_flood_wait_but_the_sign_in_client_keeps_telethons_default(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            user_settings = TelegramUserSettings(1, "hash", Path(folder) / "session")
            default = tt.new_client(user_settings)
            strict = tt.new_client(user_settings, flood_sleep_threshold=0)
            try:
                self.assertEqual(default.flood_sleep_threshold, 60)
                self.assertEqual(strict.flood_sleep_threshold, 0)
            finally:
                default.session.close()
                strict.session.close()


class QuietClientTests(unittest.IsolatedAsyncioTestCase):
    """The upload client is `QuietTelegramClient`; its loops are exercised without a network."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = TelegramUserSettings(1, "hash", Path(self.tmp.name) / "session")
        self.clients: list = []

    async def asyncTearDown(self) -> None:
        for client in self.clients:
            client.session.close()
        self.tmp.cleanup()

    def make(self, **kwargs):
        client = tt.new_client(self.settings, **kwargs)
        self.clients.append(client)
        return client

    def fast(self, **fields):
        return dataclasses.replace(tt.TelegramTiming(), idle_update_wait_seconds=0.02, keepalive_interval_seconds=0.02, **fields)

    async def test_the_upload_client_is_quiet_and_the_sign_in_client_is_telethons_own(self) -> None:
        from telethon import TelegramClient

        quiet = self.make(flood_sleep_threshold=0)
        login = self.make(receive_updates=True)
        self.assertIsInstance(quiet, tt.QuietTelegramClient)
        self.assertTrue(quiet._no_updates)
        self.assertFalse(quiet._catch_up)  # no catch-up of the account's missed updates either
        self.assertEqual((quiet._request_retries, quiet._retry_delay, quiet._connection_retries), (5, 2, 3))
        self.assertTrue(quiet._auto_reconnect)
        self.assertEqual(quiet.flood_sleep_threshold, 0)
        self.assertIs(type(login), TelegramClient)  # the QR sign-in needs the real update loop
        self.assertFalse(login._no_updates)
        self.assertEqual(login.flood_sleep_threshold, 60)

    async def test_the_client_keeps_the_timing_it_is_given_and_the_userbot_gives_its_own(self) -> None:
        timing = self.fast()
        self.assertIs(self.make(timing=timing).timing, timing)
        self.assertEqual(self.make().timing, tt.TelegramTiming())
        seen: dict = {}

        class Refusing(FakeClient):
            async def connect(self):
                raise ConnectionError("no network in the test")

        def fake_new_client(user_settings, **kwargs):
            seen.update(kwargs)
            return Refusing()

        bot = tg.Userbot(self.settings, -100500, timing=timing)
        with mock.patch.object(tg, "new_client", fake_new_client), self.assertRaises(ConnectionError):
            await bot._connect_once()
        self.assertIs(seen["timing"], timing)
        self.assertEqual(seen["flood_sleep_threshold"], 0)

    async def test_the_update_loop_drops_what_arrives_and_survives_a_strange_update(self) -> None:
        client = self.make(timing=self.fast())
        connected = [True]
        client.is_connected = lambda: connected[0]  # type: ignore[method-assign]
        with mock.patch.object(tt.QuietTelegramClient, "__call__", side_effect=AssertionError("a request was sent")):
            task = asyncio.ensure_future(client._update_loop())
            unreadable = SimpleNamespace(date=1, seq=None, seq_start=None, users=[], chats=[], updates=[3])
            for update in ("not an update", unreadable, types.UpdatesTooLong()):
                client._updates_queue.put_nowait(update)
            await asyncio.sleep(0.15)
            self.assertTrue(client._updates_queue.empty())
            self.assertFalse(task.done())  # Telethon's own loop dies on the first thing it cannot read
            self.assertIsNone(client._updates_error)
            connected[0] = False
            await asyncio.wait_for(task, 2)

    async def keepalive_run(self, *, ping_error: BaseException | None = None, pings_wanted: int = 3):
        """Runs the keepalive loop against a connection whose `disconnected` future is already finished (the state
        after a transport-level flood). Returns (pings, how many times the loop asked whether it is connected)."""
        client = self.make(timing=self.fast())
        ended = asyncio.get_running_loop().create_future()
        ended.set_result(None)
        pings: list = []
        asked = [0]

        def ping(rnd_id) -> None:
            pings.append(rnd_id)
            if ping_error is not None:
                raise ping_error

        async def nothing() -> None:
            return None

        def is_connected() -> bool:
            asked[0] += 1
            return len(pings) < pings_wanted and asked[0] < 500  # 500: a loop that never yields must still end the test

        client.is_connected = is_connected  # type: ignore[method-assign]
        client._sender = SimpleNamespace(disconnected=ended, _transport_connected=lambda: True, _keepalive_ping=ping)
        client._clean_exported_senders = nothing  # type: ignore[method-assign]
        client._save_states_and_entities = nothing  # type: ignore[method-assign]
        await asyncio.wait_for(client._keepalive_loop(), 5)
        return pings, asked[0]

    async def test_the_keepalive_sleeps_before_it_pings_even_when_the_connection_future_is_already_done(self) -> None:
        pings, asked = await self.keepalive_run()
        self.assertEqual(len(pings), 3)
        self.assertLess(asked, 10)  # Telethon's loop spins here without ever yielding and starves the event loop

    async def test_a_failing_housekeeping_step_is_one_warning_not_one_per_round(self) -> None:
        with self.assertLogs("live_recorder", "WARNING") as logs:
            pings, _ = await self.keepalive_run(ping_error=RuntimeError("housekeeping failed"), pings_wanted=4)
        self.assertEqual(len(pings), 4)
        self.assertEqual(len(logs.records), 1, "a version of Telethon that renamed a private name shows here, once")
        self.assertIn("housekeeping failed", logs.output[0])

    async def test_the_private_names_of_telethon_that_the_quiet_client_relies_on_are_still_there(self) -> None:
        from telethon import TelegramClient
        from telethon.network import MTProtoSender

        client = self.make()
        for name in ("_update_loop", "_keepalive_loop", "_clean_exported_senders", "_save_states_and_entities"):
            self.assertTrue(callable(getattr(TelegramClient, name, None)), f"TelegramClient.{name} is gone: QuietTelegramClient must follow")
        for name in ("_transport_connected", "_keepalive_ping"):
            self.assertTrue(callable(getattr(MTProtoSender, name, None)), f"MTProtoSender.{name} is gone: the keepalive loop must follow")
        self.assertIsInstance(client._sender, MTProtoSender)
        for name in ("_no_updates", "_catch_up", "_request_retries", "_retry_delay", "_connection_retries", "_auto_reconnect"):
            self.assertTrue(hasattr(client, name), f"the client has no {name}")

    async def test_a_lost_connection_ends_the_keepalive_and_other_errors_do_not(self) -> None:
        pings, _ = await self.keepalive_run(ping_error=ConnectionError("gone"))
        self.assertEqual(len(pings), 1)
        pings, _ = await self.keepalive_run(ping_error=RuntimeError("housekeeping failed"))
        self.assertEqual(len(pings), 3)


class GzipPatchTests(unittest.TestCase):
    def setUp(self) -> None:
        from telethon.tl.core.gzippacked import GzipPacked

        self.gzip_packed = GzipPacked
        self.before = GzipPacked.gzip_if_smaller

    def tearDown(self) -> None:
        self.gzip_packed.gzip_if_smaller = staticmethod(self.before)

    def test_a_big_request_is_not_compressed_a_small_one_still_is_and_the_patch_is_applied_once(self) -> None:
        tt.install_gzip_patch()
        patched = self.gzip_packed.gzip_if_smaller
        tt.install_gzip_patch()
        tt.install_gzip_patch()
        self.assertIs(self.gzip_packed.gzip_if_smaller, patched)
        self.assertIs(patched, tt._gzip_small_requests_only)
        big = b"\x00" * (tt.GZIP_TRY_UP_TO_BYTES + 1)  # compressible: Telethon's own function would have packed it
        self.assertIs(patched(True, big), big)
        small = b"\x00" * 2000
        packed = patched(True, small)
        self.assertLess(len(packed), len(small))
        self.assertIs(patched(False, small), small)  # requests that are not content related are never packed

    def test_the_upload_client_applies_the_patch_and_the_sign_in_client_leaves_it_alone(self) -> None:
        self.gzip_packed.gzip_if_smaller = staticmethod(tt._gzip_if_smaller_original)
        with tempfile.TemporaryDirectory() as folder:
            user_settings = TelegramUserSettings(1, "hash", Path(folder) / "session")
            login = tt.new_client(user_settings, receive_updates=True)
            login.session.close()
            self.assertIsNot(self.gzip_packed.gzip_if_smaller, tt._gzip_small_requests_only)
            upload = tt.new_client(user_settings)
            upload.session.close()
            self.assertIs(self.gzip_packed.gzip_if_smaller, tt._gzip_small_requests_only)


class PartSizeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.client = FakeClient()
        self.bot = make_userbot(self.base, self.client)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    def test_512_kb_parts_fit_the_part_limits_of_every_file_that_can_be_sent(self) -> None:
        from live_recorder.core.settings import MAX_UPLOAD_LIMIT_BYTES

        def parts(size: int) -> int:
            return -(-size // tt.UPLOAD_PART_SIZE_BYTES)

        self.assertLessEqual(tt.UPLOAD_PART_SIZE_KB, 512)  # Telethon refuses more
        self.assertEqual(tt.UPLOAD_PART_SIZE_BYTES % 1024, 0)
        self.assertEqual(524288 % tt.UPLOAD_PART_SIZE_BYTES, 0)  # Telegram wants a part size that divides 512 KB
        self.assertLessEqual(parts(tt.PARALLEL_UPLOAD_MAX_BYTES), 4000)  # regular account: the 2 GB limit
        self.assertLessEqual(parts(tt.FREE_UPLOAD_LIMIT_BYTES), 4000)
        self.assertLessEqual(parts(MAX_UPLOAD_LIMIT_BYTES), 8000)  # Premium: the largest limit the settings accept

    async def test_a_big_file_goes_in_512_kb_parts(self) -> None:
        path = self.base / "big.mp4"
        size = 11 * 1024 * 1024 + 123  # Telethon would pick 128 KB parts for it
        path.write_bytes(b"\x00" * size)
        handle = tt.UploadHandle(path.name, size)
        expected = -(-size // (512 * 1024))
        self.client.script = [lambda request: True] * expected  # Telegram answers every part with "true"
        await self.bot._upload_file(self.client, path, handle, lambda sent, total: None)  # type: ignore[arg-type]
        requests = self.client.requests
        self.assertEqual(len(requests), expected)
        self.assertEqual({request.file_total_parts for request in requests}, {expected})
        sizes = {request.file_part: len(request.bytes) for request in requests}
        self.assertTrue(all(length == 512 * 1024 for part, length in sizes.items() if part < expected - 1))
        self.assertEqual(sum(sizes.values()), size)
        self.assertEqual(handle.sent, size)

    async def test_a_file_sent_without_parallel_parts_asks_telethon_for_512_kb_parts(self) -> None:
        path = self.base / "small.mp4"
        path.write_bytes(b"\x00" * 4096)
        handle = tt.UploadHandle(path.name, 4096)
        await self.bot._upload_file(self.client, path, handle, lambda sent, total: None)  # type: ignore[arg-type]
        self.assertEqual(self.client.upload_part_sizes, [512])


def forum_topic(topic_id: int, title: str, date: datetime | None = None, top_message: int | None = None) -> types.ForumTopic:
    return types.ForumTopic(
        id=topic_id, date=date or datetime.now(timezone.utc), peer=None, title=title, icon_color=0,
        top_message=topic_id if top_message is None else top_message,
        read_inbox_max_id=0, read_outbox_max_id=0, unread_count=0, unread_mentions_count=0, unread_reactions_count=0,
        unread_poll_votes_count=0, from_id=None, notify_settings=None,
    )


class TopicTitleTests(unittest.IsolatedAsyncioTestCase):
    """Renaming a forum topic and reading the titles of the topics."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.client = FakeClient()
        self.bot = make_userbot(Path(self.tmp.name), self.client)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_a_rename_is_an_edit_of_the_title_of_that_topic_only(self) -> None:
        await self.bot.rename_topic(77, "  demostreamer01 tango ")
        (request,) = self.client.requests
        self.assertIsInstance(request, functions.messages.EditForumTopicRequest)
        self.assertEqual((request.peer, request.topic_id, request.title), (self.bot._peer, 77, "demostreamer01 tango"))
        self.assertEqual((request.icon_emoji_id, request.closed, request.hidden), (None, None, None), "the icon and the state stay")

    async def test_a_title_is_cut_to_the_limit_of_telegram_and_cannot_be_empty(self) -> None:
        await self.bot.rename_topic(77, "x" * 300)
        self.assertEqual(len(self.client.requests[0].title), 128)
        with self.assertRaises(ValueError):
            await self.bot.rename_topic(77, "   ")
        self.assertEqual(len(self.client.requests), 1, "nothing was asked of Telegram")

    async def test_a_topic_that_already_has_the_title_is_not_an_error_any_other_refusal_is(self) -> None:
        self.client.script = [errors.BadRequestError(None, "TOPIC_NOT_MODIFIED")]
        await self.bot.rename_topic(77, "same")
        self.client.script = [errors.ChatAdminRequiredError(None)]
        with self.assertRaises(errors.ChatAdminRequiredError):
            await self.bot.rename_topic(77, "other")

    async def test_only_telegrams_own_not_modified_answer_is_forgiven_not_a_message_that_merely_contains_it(self) -> None:
        for message in ("NOT_TOPIC_NOT_MODIFIED_AT_ALL", "TOPIC_NOT_MODIFIED_X", "topic_not_modified"):
            self.client.script = [errors.BadRequestError(None, message)]
            with self.assertRaises(errors.BadRequestError, msg=message):
                await self.bot.rename_topic(77, "other")
        self.client.script = [errors.RPCError(None, "TOPIC_NOT_MODIFIED", 400)]  # a plain RPCError, as Telethon 1.45 raises it
        await self.bot.rename_topic(77, "same")

    async def test_the_length_of_a_title_is_counted_in_utf16_units_like_telegram_does(self) -> None:
        await self.bot.rename_topic(77, "\U0001F600" * 100)
        title = self.client.requests[0].title
        self.assertLessEqual(len(title.encode("utf-16-le")) // 2, 128)
        self.assertEqual(title, "\U0001F600" * 64, "64 characters of two units each, none cut in half")
        await self.bot.rename_topic(77, "a" + "\U0001F600" * 100)
        self.assertEqual(self.client.requests[1].title, "a" + "\U0001F600" * 63, "127 units: the next character does not fit")

    async def test_a_new_topic_is_cut_the_same_way(self) -> None:
        stop = RuntimeError("stop here")
        self.client.script = [lambda request: SimpleNamespace(topics=[]), stop]
        with self.assertRaises(RuntimeError):
            await self.bot.create_topic("\U0001F600" * 100)
        self.assertEqual(self.client.requests[1].title, "\U0001F600" * 64)

    async def test_a_flood_wait_is_waited_out_and_the_rename_repeated(self) -> None:
        self.client.script = [errors.FloodWaitError(None, 1)]
        await self.bot.rename_topic(77, "again")
        self.assertEqual(len(self.client.requests), 2)

    async def test_a_rename_needs_a_connection(self) -> None:
        self.bot.state = "offline"
        with self.assertRaises(tt.UserbotUnavailable):
            await self.bot.rename_topic(77, "x")

    async def test_titles_by_topic_id_keep_the_case_and_every_topic_and_the_list_by_title_is_as_before(self) -> None:
        topics = [forum_topic(1, "General"), forum_topic(5, "Storm Tiger tango-DemoAccount01XXXXXXXXX"), forum_topic(6, "storm tiger"), forum_topic(7, "Storm Tiger")]
        self.client.script = [lambda request: SimpleNamespace(topics=topics)]
        self.assertEqual(
            await self.bot.topic_titles(),
            {1: "General", 5: "Storm Tiger tango-DemoAccount01XXXXXXXXX", 6: "storm tiger", 7: "Storm Tiger"},
        )
        self.client.script = [lambda request: SimpleNamespace(topics=topics)]
        self.assertEqual(
            await self.bot.list_topics(), {"general": 1, "storm tiger tango-demoaccount01xxxxxxxxx": 5, "storm tiger": 6},
            "a title shared by two topics belongs to the first",
        )

    async def test_the_titles_of_a_group_with_more_topics_than_a_page_are_read_page_by_page(self) -> None:
        first = [forum_topic(number, f"room {number}") for number in range(1, tt.TOPIC_PAGE_SIZE + 1)]
        second = [forum_topic(tt.TOPIC_PAGE_SIZE + 1, "last")]
        self.client.script = [lambda request: SimpleNamespace(topics=first), lambda request: SimpleNamespace(topics=second)]
        titles = await self.bot.topic_titles()
        self.assertEqual((len(titles), titles[tt.TOPIC_PAGE_SIZE + 1]), (tt.TOPIC_PAGE_SIZE + 1, "last"))
        self.assertEqual(len(self.client.requests), 2)

    async def test_the_next_page_of_topics_is_asked_for_by_the_date_of_the_last_message_of_the_last_topic(self) -> None:
        # Telegram gives the next page only for the date of the last topic's top message; the date the topic was created
        # (what `ForumTopic.date` is) returns an empty page, and every topic past the first page is lost.
        size = tt.TOPIC_PAGE_SIZE
        created = datetime(2026, 1, 1, tzinfo=timezone.utc)
        posted = datetime(2026, 6, 1, tzinfo=timezone.utc)

        def topic(number: int) -> types.ForumTopic:
            return forum_topic(number, f"room {number}", date=created, top_message=1000 + number)

        def message(topic_id: int) -> types.Message:
            return types.Message(id=1000 + topic_id, peer_id=None, date=posted, message="")

        page_one = [topic(number) for number in range(1, size + 1)]
        page_two = [topic(number) for number in range(size + 1, size + 6)]
        asked: list = []

        def answer(request):
            asked.append((request.offset_date, request.offset_id, request.offset_topic))
            if request.offset_topic == 0:
                return SimpleNamespace(topics=page_one, messages=[message(item.id) for item in page_one])
            if request.offset_date == posted:  # the only date that Telegram turns into the second page
                return SimpleNamespace(topics=page_two, messages=[message(item.id) for item in page_two])
            return SimpleNamespace(topics=[], messages=[])

        self.client.script = [answer, answer]
        titles = await self.bot.topic_titles()
        self.assertEqual(len(titles), size + 5, "the topics of the second page are not lost")
        self.assertEqual(asked[1], (posted, 1000 + size, size))

    async def test_when_the_message_of_the_last_topic_is_not_in_the_answer_its_own_date_is_used(self) -> None:
        size = tt.TOPIC_PAGE_SIZE
        page_one = [forum_topic(number, f"room {number}") for number in range(1, size + 1)]
        asked: list = []

        def answer(request):
            asked.append(request.offset_date)
            return SimpleNamespace(topics=page_one if request.offset_topic == 0 else [])

        self.client.script = [answer, answer]
        await self.bot.topic_titles()
        self.assertEqual(asked, [None, page_one[-1].date])


if __name__ == "__main__":
    unittest.main(verbosity=1)
