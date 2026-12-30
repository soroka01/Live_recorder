from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder.core import settings as settings_module  # noqa: E402
from live_recorder.core.settings import AppSettings, UploadSettings  # noqa: E402
from live_recorder.delivery import journal as states  # noqa: E402
from live_recorder.delivery import uploads as up  # noqa: E402
from live_recorder.delivery.journal import UploadJournal  # noqa: E402
from live_recorder.delivery.ranked_queue import RankedQueue  # noqa: E402
from live_recorder.delivery.slow_parts import SlowParts  # noqa: E402
from live_recorder.delivery.media import MediaInspector  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.core.registry import RecordingRegistry  # noqa: E402
from live_recorder.streaming.recorder import SEGMENT_SECONDS, StreamRecorder  # noqa: E402
from live_recorder.streaming.tails import StreamTails  # noqa: E402
from live_recorder.delivery.timing import UploadTiming  # noqa: E402
from live_recorder.delivery.views import BacklogSummary  # noqa: E402
from live_recorder.delivery.telegram_credentials import UserbotAccess  # noqa: E402
from live_recorder.delivery.telegram_types import DeliveryUncertain, RetryLater, UserbotUnavailable  # noqa: E402

CHAT = -1001234567890  # the destination group of these tests

VIDEO = SANDBOX / "template.mp4"
h.make_video(VIDEO, 3)


class StubMedia(MediaInspector):
    """The real inspector, except that `probe` is the given function."""

    def __init__(self, probe) -> None:
        self._probe = probe

    def probe(self, path):
        return self._probe(path)


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.paths = h.paths(tmp)
        self.paths.tmp_dir.mkdir(parents=True)
        self.recordings = h.RECORDINGS
        for child in list(self.recordings.iterdir()):
            import shutil

            shutil.rmtree(child, ignore_errors=True)
        self.store = RoomStore(tmp / "rooms.json")
        self.store.add(Room("demo03", "Bravo"))
        self.store.add(Room("demo02", "Alpha"))
        self.events: list[tuple[str, str]] = []
        self.settings = UploadSettings(chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000)
        self.registry = RecordingRegistry()
        self.service = up.UploadService(
            self.settings, self.store, self.paths, self.registry, emit=lambda room, text: self.events.append((room, text)),
            userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
        )
        self.journal = UploadJournal(self.paths.journal_file)
        self.userbot = h.FakeUserbot()
        self.service.bind(self.journal, self.userbot)  # type: ignore[arg-type]
        self.journal.set_meta("since", str(time.time() - 3600))

    def set_timing(self, **changes) -> None:
        self.service.timing = dataclasses.replace(self.service.timing, **changes)

    async def asyncTearDown(self) -> None:
        for path in list(self.registry.snapshot()):
            self.registry.remove(path)
        self.journal.close()
        self.tmp.cleanup()

    def part(self, room_folder: str, session: str, number: int, *, old: bool = True, valid: bool = True) -> Path:
        path = self.recordings / room_folder / session / f"{session}-part{number:03d}.mp4"
        if valid:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(VIDEO.read_bytes())
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = VIDEO.read_bytes()
            path.write_bytes(data[: len(data) // 2])
        h.age(path, 300 if old else 1)
        return path

    def scan_twice(self) -> None:
        self.service.scanner.scan_once()
        self.service.scanner.scan_once()


class ScannerTests(Base):
    async def test_finished_part_becomes_pending_after_two_scans(self) -> None:
        path = self.part("Bravo demo03", "S1", 1)
        self.service.scanner.scan_once()
        self.assertIsNone(self.journal.get(path), "first sighting only observes the file")
        self.service.scanner.scan_once()
        record = self.journal.get(path)
        self.assertEqual(record.state, states.PENDING)
        self.assertEqual(record.room_key, "demo03")
        self.assertTrue(record.marker.startswith("bg:"))

    async def test_files_older_than_the_feature_are_backlog_not_pending(self) -> None:
        path = self.part("Bravo demo03", "S0", 1)
        h.age(path, 3 * 24 * 3600)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.BACKLOG)
        self.assertEqual(self.journal.pending_paths(5, 10), [])

    async def test_the_part_being_recorded_is_never_taken(self) -> None:
        first = self.part("Bravo demo03", "S2", 1)
        second = self.part("Bravo demo03", "S2", 2)        # complete on disk, but it is the newest of an active session
        self.registry.add(first.parent)
        self.scan_twice()
        self.assertEqual(self.journal.get(first).state, states.PENDING)
        self.assertIsNone(self.journal.get(second))
        self.registry.remove(first.parent)
        self.scan_twice()
        self.assertEqual(self.journal.get(second).state, states.PENDING)

    async def test_unfinished_mp4_is_left_alone_until_it_is_clearly_cut_off(self) -> None:
        fresh = self.part("Bravo demo03", "S3", 1, valid=False, old=False)
        stale = self.part("Bravo demo03", "S3", 2, valid=False)
        h.age(stale, 20 * 60)
        self.scan_twice()
        self.assertIsNone(self.journal.get(fresh), "no moov yet and recently modified: maybe still being written")
        self.assertEqual(self.journal.get(stale).state, states.SKIPPED_INVALID)

    async def test_a_part_that_gets_finalized_later_is_picked_up(self) -> None:
        path = self.part("Bravo demo03", "S4", 1, valid=False, old=False)
        self.scan_twice()
        self.assertIsNone(self.journal.get(path))
        path.write_bytes(VIDEO.read_bytes())
        h.age(path, 300)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)

    async def test_unlisted_folders_are_ignored_and_a_renamed_room_is_matched_by_id(self) -> None:
        unlisted = self.part("Lika demo01", "S5", 1)          # a room that is not in rooms.json
        junk = self.part("not a room", "S6", 1)
        renamed = self.part("Old Name demo03", "S8", 1)           # folder created before the room was renamed
        self.scan_twice()
        self.assertIsNone(self.journal.get(unlisted))
        self.assertIsNone(self.journal.get(junk))
        self.assertEqual(self.journal.get(renamed).room_key, "demo03")

    async def test_known_files_are_not_rescanned_or_reset(self) -> None:
        path = self.part("Bravo demo03", "S7", 1)
        self.scan_twice()
        self.journal.mark_skipped(path, states.SKIPPED_SHORT, "x")
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.SKIPPED_SHORT)


class SlowPartTests(Base):
    """A closed part that took far longer to fill than its length is noted by the scanner (warning + a count per room)."""

    FOLDER = "Bravo demo03"

    def session(self, began_ago: float = 3500) -> tuple[str, float]:
        """A session name whose stamp is `began_ago` seconds old, and that moment (the stamp has whole seconds)."""
        from datetime import datetime

        began = float(int(time.time() - began_ago))
        return f"{self.FOLDER}-{datetime.fromtimestamp(began).strftime('%Y.%m.%d-%H.%M.%S')}", began

    def closed(self, session: str, number: int, closed_at: float) -> Path:
        path = self.part(self.FOLDER, session, number)
        os.utime(path, (closed_at, closed_at))
        return path

    def scan_logged(self) -> list[str]:
        """Scans twice and returns the warnings about slow parts."""
        with self.assertLogs("live_recorder", "DEBUG") as logged:
            self.scan_twice()
        return [record.getMessage() for record in logged.records if record.levelno == logging.WARNING and "to fill instead of" in record.getMessage()]

    def counts(self) -> dict[str, int]:
        return self.service.slow_part_counts()

    async def test_a_part_that_took_far_longer_than_its_length_is_noted_and_normal_ones_are_not(self) -> None:
        session, began = self.session()
        first = self.closed(session, 1, began + 900)
        second = self.closed(session, 2, began + 1800)
        third = self.closed(session, 3, began + 1800 + 1100)  # 1100 s for 900 s of video
        told = self.scan_logged()
        self.assertEqual(len(told), 1, told)
        self.assertIn("The part took 1100 s to fill instead of 900: possible gaps or a delayed source", told[0])
        self.assertIn(third.name, told[0])
        self.assertEqual(self.counts(), {"demo03": 1})
        for path in (first, second, third):
            self.assertEqual(self.journal.get(path).state, states.PENDING, "the delivery is the same as ever")

    async def test_the_limit_is_ten_percent_and_fifteen_seconds_over_the_length(self) -> None:
        session, began = self.session(3550)
        self.closed(session, 1, began + 900)
        self.closed(session, 2, began + 900 + 1005)  # 900 * 1.10 + 15 = 1005: not over
        self.closed(session, 3, began + 900 + 1005 + 1006)  # one second over
        self.assertEqual(len(self.scan_logged()), 1)
        self.assertEqual(self.counts(), {"demo03": 1})

    async def test_the_limit_is_read_from_the_timing_and_the_length_of_a_part_from_the_recorder(self) -> None:
        self.assertEqual(self.service.scanner.segment_seconds, SEGMENT_SECONDS, "one number, in one place")
        self.assertEqual(StreamRecorder(RecordingRegistry(), StreamTails()).segment_seconds, SEGMENT_SECONDS)
        self.set_timing(slow_part_ratio=1.0, slow_part_slack_seconds=0.0)
        session, began = self.session()
        self.closed(session, 1, began + 900)
        self.closed(session, 2, began + 900 + 901)
        self.assertEqual(len(self.scan_logged()), 1, "901 s is over 900 when the limit is the length itself")

    async def test_the_first_part_is_judged_by_the_start_of_its_session(self) -> None:
        slow, began = self.session(3500)
        self.closed(slow, 1, began + 1100)
        normal, began = self.session(3000)
        self.part(self.FOLDER, normal, 1)
        os.utime(self.recordings / self.FOLDER / normal / f"{normal}-part001.mp4", (began + 930, began + 930))
        self.assertEqual(len(self.scan_logged()), 1)
        self.assertEqual(self.counts(), {"demo03": 1})

    async def test_a_part_whose_predecessor_is_not_known_is_not_judged(self) -> None:
        session, began = self.session()
        self.closed(session, 3, began + 5000)  # parts 1 and 2 are not here and not in the journal
        self.assertEqual(self.scan_logged(), [])
        self.assertEqual(self.counts(), {})

    async def test_a_session_folder_with_no_stamp_is_not_judged_by_its_first_part(self) -> None:
        self.part(self.FOLDER, "S1", 1)  # (the name of a folder that is not made by the recorder)
        self.assertEqual(self.scan_logged(), [])
        self.assertEqual(self.counts(), {})

    async def test_the_part_before_may_be_delivered_and_deleted_already_its_record_is_enough(self) -> None:
        session, began = self.session()
        first = self.closed(session, 1, began + 900)
        self.scan_twice()
        self.assertEqual(self.journal.get(first).state, states.PENDING)
        first.unlink()  # sent and removed
        self.closed(session, 2, began + 900 + 1300)
        self.assertEqual(len(self.scan_logged()), 1)

    async def test_a_restart_in_the_middle_of_a_session_judges_by_the_journal(self) -> None:
        session, began = self.session()
        self.closed(session, 1, began + 900)
        self.scan_twice()
        # the program starts again: nothing is remembered but the journal; the next part is seen for the first time
        self.service.scanner.slow_parts = SlowParts(lambda: 86400.0)
        self.service.scanner._observed.clear()
        self.closed(session, 2, began + 900 + 880)  # a normal part: no false alarm
        self.assertEqual(self.scan_logged(), [])
        self.assertEqual(self.counts(), {})

    async def test_parts_from_before_the_feature_and_from_before_the_window_are_not_counted(self) -> None:
        session, began = self.session(3500)
        self.closed(session, 1, began + 900)
        self.closed(session, 2, began + 900 + 2000)
        self.journal.set_meta("since", str(began + 900 + 2000 + 5))  # both parts are older than the first start
        self.assertEqual(self.scan_logged(), [])
        self.assertEqual(self.counts(), {})
        # a part of two days ago that is not backlog (the feature is older) is not news either
        self.journal.set_meta("since", str(time.time() - 10 * 24 * 3600))
        old_session, old_began = self.session(2 * 24 * 3600)
        self.closed(old_session, 1, old_began + 900)
        self.closed(old_session, 2, old_began + 900 + 2000)
        self.assertEqual(self.scan_logged(), [])
        self.assertEqual(self.counts(), {})

    async def test_a_part_is_noted_once_not_at_every_scan(self) -> None:
        session, began = self.session()
        self.closed(session, 1, began + 900)
        self.closed(session, 2, began + 900 + 1500)
        self.assertEqual(len(self.scan_logged()), 1)
        with self.assertNoLogs("live_recorder", "WARNING"):
            self.scan_twice()
        self.assertEqual(self.counts(), {"demo03": 1})

    async def test_the_counts_forget_what_is_older_than_the_window(self) -> None:
        now = [1_000_000.0]
        window = [24 * 3600.0]
        slow = SlowParts(lambda: window[0], clock=lambda: now[0])
        slow.note("a", now[0])
        slow.note("a", now[0] + 10)
        slow.note("b", now[0] + 20)
        self.assertEqual(slow.counts(), {"a": 2, "b": 1})
        now[0] += 24 * 3600 + 5
        self.assertEqual(slow.counts(), {"a": 1, "b": 1}, "the first of a's is out, the second is not yet")
        now[0] += 20
        self.assertEqual(slow.counts(), {}, "a room with nothing left is absent")
        slow.note("a", now[0])
        window[0] = 10.0  # the window is read when it is needed
        now[0] += 11
        self.assertEqual(slow.counts(), {})


class UploadTests(Base):
    def pending(self, folder="Bravo demo03", session="U1", number=1, **kw) -> Path:
        path = self.part(folder, session, number, **kw)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path

    async def test_happy_path_creates_the_topic_and_sends_with_caption(self) -> None:
        path = self.pending()
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual(record.state, states.UPLOADED, record.last_error)
        self.assertEqual(self.userbot.created, ["Bravo demo03"])
        sent = self.userbot.sent[0]
        self.assertEqual(sent["thread_id"], record.thread_id)
        lines = sent["caption"].splitlines()
        self.assertEqual(lines[0], "Bravo")
        self.assertEqual(lines[1], "https://www.bigo.tv/demo03")
        self.assertEqual(lines[-1], record.marker)
        self.assertEqual((sent["width"], sent["height"]), (320, 240))
        self.assertEqual(self.journal.topic_for("demo03"), (self.settings.chat_id, record.thread_id))
        self.assertTrue(any("отправлено" in text for _, text in self.events))
        self.assertEqual(list(self.paths.tmp_dir.glob("*.jpg")), [], "thumbnails are cleaned up")

    async def test_existing_topic_is_reused_and_not_duplicated(self) -> None:
        self.userbot.topics["bravo demo03"] = 42
        path = self.pending()
        await self.service._upload_one(str(path))
        self.assertEqual(self.userbot.created, [])
        self.assertEqual(self.journal.get(path).thread_id, 42)

    async def test_topics_follow_the_room_not_the_folder_name(self) -> None:
        path = self.pending()
        await self.service._upload_one(str(path))
        thread = self.journal.topic_for("demo03")
        other = self.pending(session="U2", number=1)
        self.store.remove(Room("demo03", "Bravo"))
        self.store.add(Room("demo03", "Renamed"))
        await self.service._upload_one(str(other))
        self.assertEqual(self.journal.topic_for("demo03"), thread)
        self.assertEqual(self.userbot.created, ["Bravo demo03"])

    async def test_skips(self) -> None:
        small = self.pending(session="K1")
        small.write_bytes(small.read_bytes()[:100])
        self.service.settings = UploadSettings(chat_id=CHAT, enabled=True, min_file_bytes=1000, min_duration_seconds=60)
        short = self.pending(session="K2")
        for p, expected in ((small, states.SKIPPED_SMALL), (short, states.SKIPPED_SHORT)):
            await self.service._upload_one(str(p))
            self.assertEqual(self.journal.get(p).state, expected)
        self.assertEqual(self.userbot.sent, [])

    async def test_oversized_for_the_account_is_skipped(self) -> None:
        path = self.pending(session="L1")
        self.userbot.max_upload_bytes = 1000
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.SKIPPED_LARGE)

    async def test_deleted_file_is_marked_missing(self) -> None:
        path = self.pending(session="M1")
        path.unlink()
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.MISSING)

    async def test_offline_defers_without_burning_an_attempt(self) -> None:
        path = self.pending(session="O1")
        self.userbot.state = "offline"
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertGreater(record.next_attempt_at, time.time())

    async def test_flood_wait_defers_without_burning_an_attempt(self) -> None:
        path = self.pending(session="F1")
        self.userbot.next_error = RetryLater(120)
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertGreater(record.next_attempt_at, time.time() + 100)

    async def test_topic_creation_failure_unavailable_is_deferred_other_errors_count(self) -> None:
        path = self.pending(session="T1")
        self.userbot.create_error = UserbotUnavailable("offline")
        await self.service._upload_one(str(path))
        self.assertEqual((self.journal.get(path).state, self.journal.get(path).attempts), (states.PENDING, 0))
        self.userbot.create_error = RuntimeError("CHAT_ADMIN_REQUIRED")
        with self.assertRaises(RuntimeError):
            await self.service._upload_one(str(path))
        self.service._failed(str(path), RuntimeError("CHAT_ADMIN_REQUIRED"))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.FAILED, 1))
        self.assertIn("CHAT_ADMIN_REQUIRED", record.last_error)

    async def test_connection_loss_before_send_is_a_counted_failure(self) -> None:
        path = self.pending(session="C1")
        self.userbot.next_error = ConnectionError("reset")
        with self.assertRaises(ConnectionError):
            await self.service._upload_one(str(path))
        self.service._failed(str(path), ConnectionError("reset"))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.FAILED, 1))
        self.assertIsNotNone(record.next_attempt_at)

    async def test_unconfirmed_delivery_is_reconciled_not_resent(self) -> None:
        path = self.pending(session="R1")
        error = DeliveryUncertain("timeout")
        error.stage = "send"
        self.userbot.next_error = error
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN)
        from live_recorder.delivery.telegram_types import TelegramMessageMatch

        self.userbot.found = [TelegramMessageMatch(self.settings.chat_id, 1, 777)]
        self.set_timing(reconcile_interval_seconds=0.01)
        task = asyncio.create_task(self.service._reconciler())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if self.journal.get(path).state == states.UPLOADED:
                break
        task.cancel()
        self.assertEqual(self.journal.get(path).message_id, 777)

    async def test_reconcile_exhaustion_becomes_a_retryable_failure(self) -> None:
        path = self.pending(session="R2")
        self.journal.begin_upload(path)
        self.journal.mark_uncertain(path, "x")
        for _ in range(3):
            self.journal.record_reconcile(path, "not found", 3)
        record = self.journal.get(path)
        self.assertEqual(record.state, states.FAILED)
        self.assertEqual(self.journal.exhausted(5)[0].path, path)
        self.assertEqual(self.journal.requeue([path], 0), 1)
        self.assertEqual(self.journal.get(path).state, states.PENDING)

    async def test_cancel_in_the_file_stage_goes_back_to_pending(self) -> None:
        self.userbot.send_delay = 0.3
        path = self.pending(session="X1")
        task = asyncio.create_task(self.service._upload_one(str(path)))
        for _ in range(200):
            await asyncio.sleep(0.1)
            if str(path) in self.service._uploads:
                break
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertEqual(self.service._uploads, {})

    async def test_cancel_while_sending_is_uncertain(self) -> None:
        self.userbot.send_delay = 0.2
        path = self.pending(session="X2")
        task = asyncio.create_task(self.service._upload_one(str(path)))
        for _ in range(200):
            await asyncio.sleep(0.05)
            handle = self.service._uploads.get(str(path))
            if handle and handle.stage == "send":
                break
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN)

    async def test_backlog_is_opt_in_and_goes_after_fresh_files(self) -> None:
        old = self.part("Bravo demo03", "B0", 1)
        h.age(old, 5 * 24 * 3600)
        fresh = self.part("Bravo demo03", "B1", 1)
        self.scan_twice()
        summary = self.service.backlog_summary()
        self.assertEqual(summary.backlog_paths, (str(old),))
        self.assertGreater(summary.backlog_bytes, 0)
        self.assertEqual(self.service.requeue(summary), 1)
        self.assertEqual(self.journal.pending_paths(5, 10), [str(fresh), str(old)])

    async def test_crash_recovery_depends_on_the_stage(self) -> None:
        a = self.pending(session="Y1")
        b = self.pending(session="Y2")
        self.journal.begin_upload(a)
        self.journal.begin_upload(b)
        self.journal.mark_sending(b)
        self.journal.recover_interrupted()
        self.assertEqual((self.journal.get(a).state, self.journal.get(a).attempts), (states.PENDING, 0))
        self.assertEqual(self.journal.get(b).state, states.UNCERTAIN)


class ReviewFixesTests(Base):
    """Findings of the final architect review."""

    def pending(self, folder="Bravo demo03", session="V1", number=1, **kw) -> Path:
        path = self.part(folder, session, number, **kw)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path

    async def test_topic_rights_error_waits_without_burning_attempts(self) -> None:
        from telethon import errors

        path = self.pending(session="V1")
        self.userbot.create_error = errors.ChatAdminRequiredError(request=None)
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertGreater(record.next_attempt_at, time.time() + self.service.timing.topic_retry_seconds - 5)
        self.assertTrue(any("тема" in text for _, text in self.events), self.events)
        self.assertEqual(self.userbot.sent, [])

    async def test_topic_creation_switched_off_waits_without_burning_attempts(self) -> None:
        self.service.settings = UploadSettings(
            chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000, auto_create_topics=False
        )
        path = self.pending(session="V2")
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertIn("создание тем выключено", record.last_error)

    async def test_topic_deleted_by_hand_is_forgotten_and_the_file_waits(self) -> None:
        from telethon import errors

        path = self.pending(session="V3")
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.UPLOADED)
        second = self.pending(session="V4")
        self.assertIsNotNone(self.journal.topic_for("demo03"))
        error = errors.TopicDeletedError(request=None)
        error.stage = "send"
        self.userbot.next_error = error
        await self.service._upload_one(str(second))
        record = self.journal.get(second)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0), record.last_error)
        self.assertIsNone(self.journal.topic_for("demo03"), "the stale topic id is dropped")
        # the next attempt looks the topic up again (creates it, since it is gone)
        self.userbot.topics.clear()
        self.journal.defer(second, 0)
        await self.service._upload_one(str(second))
        self.assertEqual(self.journal.get(second).state, states.UPLOADED)
        self.assertEqual(self.userbot.created, ["Bravo demo03", "Bravo demo03"])

    async def test_other_server_rejections_still_count_as_failures(self) -> None:
        from telethon import errors

        path = self.pending(session="V5")
        error = errors.ChatWriteForbiddenError(request=None)
        error.stage = "send"
        self.userbot.next_error = error
        with self.assertRaises(errors.ChatWriteForbiddenError):
            await self.service._upload_one(str(path))
        self.assertIsNotNone(self.journal.topic_for("demo03"), "an unrelated rejection keeps the topic")

    async def test_offline_reconcile_rounds_do_not_count_as_evidence(self) -> None:
        path = self.pending(session="V6")
        error = DeliveryUncertain("timeout")
        error.stage = "send"
        self.userbot.next_error = error
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN)

        async def dropped(**kwargs):
            raise UserbotUnavailable("link dropped")

        self.userbot.find_uploaded = dropped  # type: ignore[method-assign]
        self.set_timing(reconcile_interval_seconds=0.01)
        task = asyncio.create_task(self.service._reconciler())
        await asyncio.sleep(0.5)
        task.cancel()
        record = self.journal.get(path)
        self.assertEqual((record.state, record.reconcile_attempts), (states.UNCERTAIN, 0))

    async def test_a_failure_before_the_upload_began_spends_an_attempt(self) -> None:
        path = self.pending(session="B1")

        def broken(_path):
            raise RuntimeError("ffmpeg is broken")

        real_media = self.service.media
        self.service.media = StubMedia(broken)
        try:
            for expected in range(1, self.settings.max_attempts + 1):
                with self.assertRaises(RuntimeError):
                    await self.service._upload_one(str(path))
                self.service._failed(str(path), RuntimeError("ffmpeg is broken"))
                record = self.journal.get(path)
                self.assertEqual((record.state, record.attempts), (states.FAILED, expected))
                self.journal.defer(path, 0)  # the retry comes back round
        finally:
            self.service.media = real_media
        self.service._failed(str(path), RuntimeError("once more"))
        self.assertEqual(self.journal.get(path).attempts, self.settings.max_attempts + 1)
        failed = self.journal.get(path)
        self.assertIsNone(failed.next_attempt_at, "the last attempt is final: no more retries on its own")

    async def test_a_failure_after_the_upload_began_is_not_counted_twice(self) -> None:
        path = self.pending(session="B2")
        self.journal.begin_upload(path)
        self.service._failed(str(path), RuntimeError("boom"))
        self.assertEqual(self.journal.get(path).attempts, 1)

    async def test_a_probe_timeout_is_not_a_verdict_on_the_file(self) -> None:
        from live_recorder.delivery.media import MediaBusy

        path = self.pending(session="B3")

        def slow(_path):
            raise MediaBusy("ffmpeg не успел")

        real_media = self.service.media
        self.service.media = StubMedia(slow)
        try:
            await self.service._upload_one(str(path))
        finally:
            self.service.media = real_media
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertGreater(record.next_attempt_at, time.time() + 30)
        self.assertTrue(any("пока не проверить" in text for _, text in self.events), self.events)
        self.journal.defer(path, 0)
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.UPLOADED, "looked at again, it goes out")

    async def test_the_destination_is_written_down_when_the_send_goes_out(self) -> None:
        path = self.pending(session="B4")
        error = DeliveryUncertain("timeout")
        error.stage = "send"
        self.userbot.next_error = error
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual(record.state, states.UNCERTAIN)
        self.assertEqual((record.chat_id, record.thread_id), (self.settings.chat_id, self.journal.topic_for("demo03")[1]))

    async def run_reconciler(self, seconds: float = 0.6) -> None:
        self.set_timing(reconcile_interval_seconds=0.01)
        task = asyncio.create_task(self.service._reconciler())
        await asyncio.sleep(seconds)
        task.cancel()

    async def uncertain(self, session: str):
        path = self.pending(session=session)
        error = DeliveryUncertain("timeout")
        error.stage = "send"
        self.userbot.next_error = error
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN)
        return path

    async def test_reconcile_looks_in_the_topic_the_message_was_sent_to(self) -> None:
        from live_recorder.delivery.telegram_types import TelegramMessageMatch

        path = await self.uncertain("B5")
        sent_to = self.journal.get(path).thread_id
        self.journal.forget_topic("demo03")  # another file of the room hit a deleted topic meanwhile
        seen: list[int] = []

        async def find(**kwargs):
            seen.append(kwargs["thread_id"])
            return [TelegramMessageMatch(self.settings.chat_id, sent_to, 4242)]

        self.userbot.find_uploaded = find  # type: ignore[method-assign]
        await self.run_reconciler()
        self.assertEqual(seen[0], sent_to)
        record = self.journal.get(path)
        self.assertEqual((record.state, record.message_id), (states.UPLOADED, 4242))

    async def test_reconcile_without_a_stored_destination_uses_the_rooms_topic(self) -> None:
        from live_recorder.delivery.telegram_types import TelegramMessageMatch

        path = self.pending(session="B6")
        self.journal.begin_upload(path)
        self.journal.mark_uncertain(path, "old row")  # a row from before the destination was written down
        self.journal.set_topic("demo03", self.settings.chat_id, 321)
        seen: list[int] = []

        async def find(**kwargs):
            seen.append(kwargs["thread_id"])
            return [TelegramMessageMatch(self.settings.chat_id, 321, 77)]

        self.userbot.find_uploaded = find  # type: ignore[method-assign]
        await self.run_reconciler()
        self.assertEqual(seen[0], 321)
        self.assertEqual(self.journal.get(path).state, states.UPLOADED)

    async def test_reconcile_trouble_on_the_way_is_not_evidence(self) -> None:
        from telethon import errors as tg_errors

        for number, error in enumerate((
            tg_errors.FloodWaitError(request=None, capture=30),
            tg_errors.ServerError(None, "INTERNAL"),
            tg_errors.TimedOutError(None, "Timeout"),
            asyncio.TimeoutError(),
        )):
            path = await self.uncertain(f"B7{number}")

            async def broken(**kwargs):
                raise error

            self.userbot.find_uploaded = broken  # type: ignore[method-assign]
            await self.run_reconciler(0.4)
            record = self.journal.get(path)
            self.assertEqual((record.state, record.reconcile_attempts), (states.UNCERTAIN, 0), type(error).__name__)

    async def test_reconcile_a_deleted_topic_spends_a_check(self) -> None:
        from telethon import errors as tg_errors

        path = await self.uncertain("B8")

        async def gone(**kwargs):
            raise tg_errors.MsgIdInvalidError(request=None)

        self.userbot.find_uploaded = gone  # type: ignore[method-assign]
        await self.run_reconciler(0.4)
        self.assertGreaterEqual(self.journal.get(path).reconcile_attempts, 1)

    async def test_reconcile_several_matches_mean_it_is_delivered(self) -> None:
        from live_recorder.delivery.telegram_types import TelegramMessageMatch

        path = await self.uncertain("B9")
        chat = self.settings.chat_id
        self.userbot.found = [TelegramMessageMatch(chat, 1, 900), TelegramMessageMatch(chat, 1, 901)]
        await self.run_reconciler()
        record = self.journal.get(path)
        self.assertEqual((record.state, record.message_id), (states.UPLOADED, 900))

    async def test_a_file_ffmpeg_never_gets_to_look_at_ends_as_a_failure(self) -> None:
        from live_recorder.delivery.media import MediaBusy

        path = self.pending(session="B10")

        def slow(_path):
            raise MediaBusy("ffmpeg не успел")

        real_media = self.service.media
        self.service.media = StubMedia(slow)
        try:
            for round_number in range(1, self.service.timing.probe_busy_limit):
                await self.service._upload_one(str(path))
                record = self.journal.get(path)
                self.assertEqual((record.state, record.attempts), (states.PENDING, 0), round_number)
                self.journal.defer(path, 0)
            await self.service._upload_one(str(path))
        finally:
            self.service.media = real_media
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.FAILED, 1), "an attempt is spent at last")
        self.assertNotIn(str(path), self.service._probe_busy)

    async def test_a_late_failure_does_not_take_back_a_confirmed_delivery(self) -> None:
        path = self.pending(session="B11")
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, self.settings.chat_id, 5, 99)
        self.service._failed(str(path), RuntimeError("a hiccup after the confirmation"))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.message_id), (states.UPLOADED, 99))
        other = self.pending(session="B12")
        self.journal.begin_upload(other)
        self.journal.mark_uncertain(other, "left for reconciling")
        self.service._failed(str(other), RuntimeError("and after that"))
        self.assertEqual(self.journal.get(other).state, states.UNCERTAIN)

    async def test_supervisor_restarts_a_loop_that_died(self) -> None:
        calls: list[int] = []

        async def body() -> None:
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("boom")

        self.set_timing(task_restart_seconds=0.01)
        await asyncio.wait_for(self.service._supervised("probe", body), 5)
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("сбой внутри отправки" in text for _, text in self.events), self.events)

    async def test_paused_intake_leaves_queued_files_pending(self) -> None:
        path = self.pending(session="V7")
        self.service._intake_paused.set()
        self.service._queue.put_nowait(str(path))
        self.service._queued.add(str(path))
        task = asyncio.create_task(self.service._worker())
        await asyncio.sleep(0.4)
        task.cancel()
        self.assertEqual(self.userbot.sent, [])
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertEqual(self.service._queued, set())

    async def test_active_part_is_excluded_even_if_the_folder_case_differs(self) -> None:
        stale = self.part("bravo DEMO03", "V8", 1, valid=False)   # spelled differently from the room's folder
        h.age(stale, 20 * 60)
        self.registry.add(self.recordings / "Bravo demo03" / "V8")
        self.scan_twice()
        self.assertIsNone(self.journal.get(stale), "the part of a running recording must not be declared cut off")


class NewGroupTests(Base):
    """Moving the recordings to another supergroup (2026-10-12): reuse topics that exist, create the rest."""

    def pending(self, folder, session, number=1) -> Path:
        path = self.part(folder, session, number)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path

    async def test_a_topic_made_by_hand_as_name_bigo_is_used_not_duplicated(self) -> None:
        self.userbot.topics["alpha bigo"] = 2
        self.userbot.topics["general"] = 1
        path = self.pending("Alpha demo02", "N1")
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.thread_id), (states.UPLOADED, 2))
        self.assertEqual(self.userbot.created, [])
        self.assertEqual(self.journal.topic_for("demo02"), (self.settings.chat_id, 2))

    async def test_exact_folder_title_beats_the_alias(self) -> None:
        self.userbot.topics["alpha bigo"] = 2
        self.userbot.topics["alpha demo02"] = 7
        path = self.pending("Alpha demo02", "N2")
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).thread_id, 7)

    async def test_missing_topics_are_created_with_the_folder_title(self) -> None:
        self.userbot.topics["alpha bigo"] = 2
        path = self.pending("Bravo demo03", "N3")
        await self.service._upload_one(str(path))
        self.assertEqual(self.userbot.created, ["Bravo demo03"])
        self.assertNotEqual(self.journal.get(path).thread_id, 2)

    async def test_alias_is_not_used_when_two_rooms_share_the_name_or_the_topic_is_taken(self) -> None:
        self.store.add(Room("999000111", "Alpha"))             # same display name as demo02
        self.userbot.topics["alpha bigo"] = 2
        path = self.pending("Alpha demo02", "N4")
        await self.service._upload_one(str(path))
        self.assertEqual(self.userbot.created, ["Alpha demo02"])
        self.store.remove(Room("999000111", "Alpha"))
        # another room already owns the topic: do not take it over
        self.userbot.created.clear()
        self.journal.set_topic("someone-else", self.settings.chat_id, 2)
        self.journal.forget_topic("demo02")
        other = self.pending("Alpha demo02", "N5")
        await self.service._upload_one(str(other))
        self.assertEqual(self.userbot.created, [], "its own folder-named topic already exists from the first upload")

    async def test_topics_remembered_for_the_old_group_are_not_used_in_the_new_one(self) -> None:
        self.journal.set_topic("demo03", -1007654321098, 77)       # the previous destination
        path = self.pending("Bravo demo03", "N6")
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.topic_for("demo03")[0], self.settings.chat_id)
        self.assertNotEqual(self.journal.get(path).thread_id, 77)
        self.assertEqual(self.userbot.created, ["Bravo demo03"])


class TangoDeliveryTests(Base):
    """A Tango room's recordings: its topic is named `<ник> tango` (the folder keeps the id), the caption links to its page on
    tango.me, and the old Bigo topic «Имя bigo» is never taken for it."""

    ACCOUNT = "DemoAccount01XXXXXXXXX"

    def tango_room(self, handle: str = "stormtiger", name: str = "Storm Tiger") -> str:
        room = Room(f"tango-{self.ACCOUNT}", name, site="tango", handle=handle)
        self.assertTrue(self.store.add(room))
        return room.folder_name

    def pending(self, folder: str, session: str = "T1") -> Path:
        path = self.part(folder, session, 1)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path

    async def test_the_caption_links_to_the_streamers_page_and_the_topic_is_named_after_the_nick(self) -> None:
        folder = self.tango_room()
        self.assertEqual(folder, f"Storm Tiger tango-{self.ACCOUNT}")
        path = self.pending(folder)
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.room_key), (states.UPLOADED, f"tango-{self.ACCOUNT.lower()}"))
        self.assertEqual(self.userbot.created, ["stormtiger tango"], "the nick and the mark, not the folder with the long id")
        lines = self.userbot.sent[0]["caption"].splitlines()
        self.assertEqual((lines[0], lines[1], lines[-1]), ("Storm Tiger", "https://www.tango.me/stormtiger", record.marker))

    async def test_a_room_whose_handle_is_not_known_links_to_the_front_page(self) -> None:
        path = self.pending(self.tango_room(handle=""))
        await self.service._upload_one(str(path))
        self.assertEqual(self.userbot.sent[0]["caption"].splitlines()[1], "https://www.tango.me/")

    async def test_the_old_bigo_topic_with_the_same_name_is_not_taken(self) -> None:
        self.userbot.topics["storm tiger bigo"] = 2
        path = self.pending(self.tango_room())
        await self.service._upload_one(str(path))
        self.assertEqual(self.userbot.created, ["stormtiger tango"])
        self.assertNotEqual(self.journal.get(path).thread_id, 2)

    async def test_a_bigo_room_still_takes_its_alias_when_a_tango_room_has_the_same_name(self) -> None:
        self.tango_room(name="Alpha")
        self.userbot.topics["alpha bigo"] = 2
        path = self.pending("Alpha demo02", "T2")
        await self.service._upload_one(str(path))
        self.assertEqual((self.journal.get(path).state, self.journal.get(path).thread_id), (states.UPLOADED, 2))
        self.assertEqual(self.userbot.created, [])

    async def test_a_tango_room_removed_from_the_list_has_no_alias_and_the_front_page_link(self) -> None:
        folder = self.tango_room()
        path = self.pending(folder, "T3")
        self.store.remove(Room(f"tango-{self.ACCOUNT}", ""))
        self.userbot.topics["storm tiger bigo"] = 2
        record = self.journal.get(path)
        self.assertEqual(self.service.topics.topic_aliases(record, "Storm Tiger"), ())
        self.assertEqual(self.service.topics.room_link(record), "https://www.tango.me/")

    async def test_a_room_whose_nick_is_not_known_gets_its_name_for_the_topic_never_the_id(self) -> None:
        path = self.pending(self.tango_room(handle=""))
        await self.service._upload_one(str(path))
        self.assertEqual(self.userbot.created, ["Storm Tiger tango"])
        self.assertEqual(self.service.topics.room_info(self.journal.get(path)), ("Storm Tiger tango", "Storm Tiger"))

    async def test_the_topic_a_tango_room_had_under_its_old_title_is_used_again_not_made_twice(self) -> None:
        folder = self.tango_room()
        self.userbot.topics[folder.casefold()] = 7                        # named after the folder, as before; the journal lost it
        path = self.pending(folder)
        record = self.journal.get(path)
        self.assertEqual(self.service.topics.topic_aliases(record, "Storm Tiger"), (folder,))
        await self.service._upload_one(str(path))
        self.assertEqual(self.userbot.created, [])
        self.assertEqual((self.journal.get(path).state, self.journal.get(path).thread_id), (states.UPLOADED, 7))
        self.assertEqual(self.journal.topic_for(f"tango-{self.ACCOUNT.lower()}"), (CHAT, 7))

    async def test_a_topic_with_the_title_of_the_room_that_is_another_rooms_is_not_taken_over(self) -> None:
        from live_recorder.delivery.topics import TopicUnavailable

        first = self.pending(self.tango_room(handle="", name="Luna"), "T6")
        await self.service._upload_one(str(first))
        self.assertEqual(self.userbot.created, ["Luna tango"])
        other = Room("tango-Xyz0123456789abcdefGHI", "Luna", site="tango")           # another streamer with the same name, no nick yet
        self.assertTrue(self.store.add(other))
        with self.assertRaises(TopicUnavailable):
            await self.service.topics.ensure_topic(other.key, other.topic_title)
        self.assertEqual((self.userbot.created, self.journal.topic_for(other.key)), (["Luna tango"], None), "no second topic, no merge")

    async def test_a_topic_with_the_exact_title_is_still_found_when_no_other_room_has_it(self) -> None:
        self.userbot.topics["stormtiger tango"] = 8
        path = self.pending(self.tango_room())
        await self.service._upload_one(str(path))
        self.assertEqual((self.userbot.created, self.journal.get(path).thread_id), ([], 8))

    async def test_links_of_bigo_rooms_are_unchanged(self) -> None:
        listed = self.pending("Bravo demo03", "T4")
        self.store.add(Room("demo01", "Lika"))
        gone = self.pending("Lika demo01", "T5")
        topics = self.service.topics
        self.assertEqual(topics.room_link(self.journal.get(listed)), "https://www.bigo.tv/demo03")
        record = self.journal.get(gone)
        self.assertEqual(topics.room_link(record), "https://www.bigo.tv/demo01")
        self.store.remove(Room("demo01", "Lika"))
        self.assertEqual(topics.room_link(record), "https://www.bigo.tv/demo01", "a room removed from the list: from its folder")
        self.assertEqual(topics.room_info(record), ("Lika demo01", "Lika"))
        self.assertEqual(topics.room_info(self.journal.get(listed)), ("Bravo demo03", "Bravo"), "Bigo: the folder name, as ever")


class TopicTitleSyncTests(Base):
    """`TopicResolver.sync_titles`: the topics of the Tango rooms made under the old title (the folder name) get `<ник> tango`."""

    ACCOUNT = "DemoAccount01XXXXXXXXX"
    OTHER = "Xyz0123456789abcdefGHI"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.set_timing(title_rename_pause_seconds=0)

    def tango_room(self, account: str, handle: str, name: str, topic: int | None, title: str | None = None) -> Room:
        """A listed Tango room; its topic (id `topic`, title `title` or the folder name as before) exists and the journal knows it."""
        room = Room(f"tango-{account}", name, site="tango", handle=handle)
        self.assertTrue(self.store.add(room))
        if topic is not None:
            self.userbot.topics[(title or room.folder_name).casefold()] = topic
            self.userbot.titles[topic] = title or room.folder_name
            self.journal.set_topic(room.key, CHAT, topic)
        return room

    def bigo_topic(self, room_key: str, title: str, topic: int) -> None:
        self.userbot.topics[title.casefold()] = topic
        self.userbot.titles[topic] = title
        self.journal.set_topic(room_key, CHAT, topic)

    async def test_the_old_titled_tango_topics_are_renamed_once_and_only_those(self) -> None:
        old_a = self.tango_room(self.ACCOUNT, "demostreamer01", "Storm Tiger", 11)
        old_b = self.tango_room(self.OTHER, "luna", "Luna", 12)
        right = self.tango_room("AAAAAAAAAAAAAAAAAAAAAA", "okay", "Okay", 13, "okay tango")
        self.bigo_topic("demo03", "Bravo demo03", 14)
        self.bigo_topic("demo02", "Alpha bigo", 15)
        with self.assertLogs("live_recorder", "INFO") as logs:
            renamed = await self.service.topics.sync_titles()
        self.assertEqual(renamed, 2)
        self.assertEqual(self.userbot.renamed, [(11, "demostreamer01 tango"), (12, "luna tango")])
        self.assertEqual(self.userbot.list_calls, 1, "one list of the topics")
        self.assertEqual(self.userbot.titles[13], "okay tango")
        self.assertEqual((self.userbot.titles[14], self.userbot.titles[15]), ("Bravo demo03", "Alpha bigo"))
        self.assertTrue(any(f"Telegram topic renamed: {old_a.folder_name} -> demostreamer01 tango" in line for line in logs.output), logs.output)
        self.assertTrue(any(f"{old_b.folder_name} -> luna tango" in line for line in logs.output), logs.output)
        self.assertEqual(self.journal.topic_for(old_a.key), (CHAT, 11), "the topic is the same, only its title changed")
        self.assertEqual(self.journal.topic_for(right.key), (CHAT, 13))
        self.userbot.renamed.clear()
        self.assertEqual(await self.service.topics.sync_titles(), 0)                  # idempotent
        self.assertEqual(self.userbot.renamed, [])

    async def test_a_title_that_differs_only_in_case_is_not_renamed(self) -> None:
        self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11, "StormTiger Tango")
        self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertEqual(self.userbot.renamed, [])

    async def test_the_old_title_is_recognised_whatever_its_case(self) -> None:
        room = self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11, "STORM TIGER TANGO-DEMOACCOUNT01XXXXXXXXX")
        self.assertEqual(await self.service.topics.sync_titles(), 1)
        self.assertEqual(self.userbot.renamed, [(11, room.topic_title)])

    async def test_the_old_title_is_recognised_although_telegram_keeps_one_space_where_the_folder_has_two(self) -> None:
        room = self.tango_room(self.ACCOUNT, "ivan", "IV@N@T.  Ivan", 11, "x")      # a name with two spaces in a row: «IV@N@T.  Ivan tango-…»
        self.assertIn("  ", room.folder_name)
        del self.userbot.topics["x"]
        title = " ".join(room.folder_name.split())                                    # what Telegram stores
        self.userbot.topics[title.casefold()] = 11
        self.userbot.titles[11] = title
        self.assertEqual(await self.service.topics.sync_titles(), 1)
        self.assertEqual(self.userbot.renamed, [(11, "ivan tango")])

    async def test_a_topic_that_does_not_have_the_old_title_is_the_owners_and_is_left_alone(self) -> None:
        # renamed by hand, a mark added to the old title, an earlier nick: none of them is the title the room had before
        self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11, "Мой любимый стример")
        self.tango_room(self.OTHER, "luna", "Luna", 12, f"Luna tango-{self.OTHER} (архив)")
        self.tango_room("AAAAAAAAAAAAAAAAAAAAAA", "newnick", "Okay", 13, "oldnick tango")
        with self.assertLogs("live_recorder", "INFO") as logs:
            self.assertEqual(await self.service.topics.sync_titles(), 0)
            self.assertEqual(await self.service.topics.sync_titles(), 0)             # and not "back" at the next start either
        self.assertEqual((self.userbot.renamed, self.userbot.rename_calls), ([], 0))
        self.assertEqual(sum("not the former title of the room" in line for line in logs.output), 6, logs.output)

    async def test_a_room_whose_nick_is_not_known_yet_is_renamed_when_it_is(self) -> None:
        room = self.tango_room(self.ACCOUNT, "", "Luna", 11)                          # imported from a folder: no nick yet
        self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertEqual((self.userbot.list_calls, self.userbot.renamed), (0, []))
        self.assertTrue(self.store.set_handle(room.key, "luna-1"))
        self.assertEqual(await self.service.topics.sync_titles(), 1)
        self.assertEqual(self.userbot.renamed, [(11, "luna-1 tango")], "once, to the nick; never to «Luna tango» first")

    async def test_the_general_topic_is_never_renamed(self) -> None:
        room = self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", None)
        self.userbot.topics[room.folder_name.casefold()] = 1
        self.userbot.titles[1] = room.folder_name
        self.journal.set_topic(room.key, CHAT, 1)
        self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertEqual(self.userbot.renamed, [])

    async def test_the_plan_changes_nothing(self) -> None:
        self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11)
        self.tango_room(self.OTHER, "luna", "Luna", 12, "mine")
        plan = await self.service.topics.plan_titles()
        self.assertEqual([(change.thread_id, change.new) for change in plan], [(11, "stormtiger tango")])
        self.assertEqual((self.userbot.renamed, self.userbot.rename_calls, self.userbot.list_calls), ([], 0, 1))

    async def test_the_first_refusal_for_lack_of_rights_ends_the_attempts_with_one_warning(self) -> None:
        from telethon import errors

        for error in (errors.ChatAdminRequiredError(None), errors.ChatWriteForbiddenError(None)):
            self.userbot.topics.clear()
            self.userbot.rename_calls = 0
            self.userbot.rename_error = error
            self.store.rooms.clear()
            for number, account in enumerate((self.ACCOUNT, self.OTHER, "AAAAAAAAAAAAAAAAAAAAAA")):
                self.tango_room(account, f"nick{number}", f"Name{number}", 20 + number)
            with self.assertLogs("live_recorder", "WARNING") as logs:
                self.assertEqual(await self.service.topics.sync_titles(), 0)
            self.assertEqual(self.userbot.rename_calls, 1, type(error).__name__)
            self.assertEqual(len(logs.output), 1, logs.output)
            self.assertIn("No permission to rename Telegram topics", logs.output[0])

    async def test_another_failure_does_not_end_the_attempts(self) -> None:
        for number, account in enumerate((self.ACCOUNT, self.OTHER)):
            self.tango_room(account, f"nick{number}", f"Name{number}", 20 + number)
        self.userbot.rename_error = ConnectionError("обрыв")
        with self.assertLogs("live_recorder", "WARNING") as logs:
            self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertEqual((self.userbot.rename_calls, len(logs.output)), (2, 2))

    async def test_there_is_a_pause_between_the_renames_and_none_before_the_first(self) -> None:
        self.set_timing(title_rename_pause_seconds=0.3)
        self.tango_room(self.ACCOUNT, "nick0", "Name0", 20)
        started = time.monotonic()
        self.assertEqual(await self.service.topics.sync_titles(), 1)
        self.assertLess(time.monotonic() - started, 0.25)
        self.tango_room(self.OTHER, "nick1", "Name1", 21)
        self.tango_room("AAAAAAAAAAAAAAAAAAAAAA", "nick2", "Name2", 22)
        started = time.monotonic()
        self.assertEqual(await self.service.topics.sync_titles(), 2)
        self.assertGreaterEqual(time.monotonic() - started, 0.25, "one pause, between the two renames of this call")

    async def test_no_tango_topic_in_the_journal_means_no_request_at_all(self) -> None:
        self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", None)             # no topic yet: it is made with the new title later
        self.bigo_topic("demo03", "Bravo demo03", 14)
        self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertEqual((self.userbot.list_calls, self.userbot.renamed), (0, []))

    async def test_a_topic_remembered_for_another_group_or_gone_from_the_group_is_left_alone(self) -> None:
        elsewhere = self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11)
        self.journal.set_topic(elsewhere.key, -1007654321098, 11)                    # the previous destination
        gone = self.tango_room(self.OTHER, "luna", "Luna", None)
        self.journal.set_topic(gone.key, CHAT, 99)                                   # deleted in Telegram by hand
        self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertEqual(self.userbot.renamed, [])

    async def test_a_room_removed_from_the_list_is_not_renamed(self) -> None:
        room = self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11)
        self.store.remove(room)
        self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertEqual(self.userbot.renamed, [])

    async def test_a_title_another_topic_already_has_is_skipped_with_a_warning(self) -> None:
        self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11)
        self.userbot.topics["stormtiger tango"] = 99                                  # made by hand, or by an earlier run
        self.userbot.titles[99] = "StormTiger tango"
        other = self.tango_room(self.OTHER, "luna", "Luna", 12)
        with self.assertLogs("live_recorder", "WARNING") as logs:
            renamed = await self.service.topics.sync_titles()
        self.assertEqual(renamed, 1)
        self.assertEqual(self.userbot.renamed, [(12, "luna tango")], "the other room is still renamed")
        self.assertEqual(self.userbot.titles[11], f"Storm Tiger tango-{self.ACCOUNT}")
        self.assertTrue(any("already taken by another topic" in line and "stormtiger tango" in line for line in logs.output), logs.output)
        self.assertEqual(self.journal.topic_for(other.key), (CHAT, 12))

    async def test_two_rooms_that_want_the_same_title_do_not_both_take_it(self) -> None:
        self.tango_room(self.ACCOUNT, "luna", "Luna", 11)
        self.tango_room(self.OTHER, "luna", "Luna B", 12)                              # the same nick (one of them is out of date)
        with self.assertLogs("live_recorder", "WARNING"):
            self.assertEqual(await self.service.topics.sync_titles(), 1)
        self.assertEqual(self.userbot.renamed, [(11, "luna tango")])

    async def test_a_failing_rename_is_a_warning_and_the_uploads_go_on(self) -> None:
        room = self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11)
        self.userbot.rename_error = RuntimeError("CHAT_ADMIN_REQUIRED")
        with self.assertLogs("live_recorder", "WARNING") as logs:
            self.assertEqual(await self.service.topics.sync_titles(), 0)
        self.assertTrue(any("Could not rename the Telegram topic" in line and "CHAT_ADMIN_REQUIRED" in line for line in logs.output), logs.output)
        path = self.part(room.folder_name, "Y1", 1)
        self.scan_twice()
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.thread_id), (states.UPLOADED, 11), "still delivered to the topic with the old title")

    async def test_waiting_for_the_connection_does_not_spin_the_event_loop(self) -> None:
        calls = {"n": 0}

        async def answers_at_once(timeout=None) -> bool:  # the flag is set, the connection is gone: Userbot.wait_ready returns False at once
            calls["n"] += 1
            if calls["n"] > 5000:
                raise RuntimeError("busy loop")
            return False

        self.userbot.wait_ready = answers_at_once  # type: ignore[method-assign]
        self.set_timing(title_sync_poll_seconds=0.05, title_sync_attempts=1)
        task = asyncio.create_task(self.service._sync_topic_titles())
        await asyncio.sleep(0.5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertLess(calls["n"], 30, "about one look per poll interval")

    async def test_the_task_of_the_service_never_raises_and_tries_the_list_again(self) -> None:
        self.tango_room(self.ACCOUNT, "stormtiger", "Storm Tiger", 11)
        self.set_timing(title_sync_attempts=2, title_sync_retry_seconds=0.01)
        calls = {"n": 0}
        real = self.userbot.topic_titles

        async def flaky() -> dict[int, str]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("нет связи")
            return await real()

        self.userbot.topic_titles = flaky  # type: ignore[method-assign]
        with self.assertLogs("live_recorder", "WARNING") as logs:
            await self.service._sync_topic_titles()
        self.assertEqual(self.userbot.renamed, [(11, "stormtiger tango")])
        self.assertTrue(any("Could not match the Telegram topic titles" in line for line in logs.output), logs.output)

        async def always() -> dict[int, str]:
            raise ConnectionError("нет связи")

        self.tango_room("BBBBBBBBBBBBBBBBBBBBBB", "x", "X", 21)
        self.userbot.topic_titles = always  # type: ignore[method-assign]
        with self.assertLogs("live_recorder", "WARNING"):
            await self.service._sync_topic_titles()                                   # gives up after the attempts, raises nothing


class DeleteAfterUploadTests(Base):
    """Permanent removal of delivered files (user request 2026-10-12)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.enable(True)

    def enable(self, on: bool) -> None:
        self.service.settings = UploadSettings(
            chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000, delete_after_upload=on
        )

    def pending(self, folder="Bravo demo03", session="D1", number=1, **kw) -> Path:
        path = self.part(folder, session, number, **kw)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path

    async def test_delivered_file_is_deleted_for_good_and_its_empty_session_folder_goes(self) -> None:
        path = self.pending()
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.local), (states.UPLOADED, states.LOCAL_DELETED))
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists(), "the empty session folder is removed")
        self.assertTrue(path.parent.parent.exists(), "the room folder stays")
        self.assertTrue(any("удалено с диска" in text for _, text in self.events), self.events)
        self.assertEqual(self.journal.deleted_count(), 1)

    async def test_session_folder_stays_while_other_parts_are_in_it(self) -> None:
        first = self.pending(session="D2", number=1)
        second = self.part("Bravo demo03", "D2", 2)
        await self.service._upload_one(str(first))
        self.assertFalse(first.exists())
        self.assertTrue(second.exists() and second.parent.exists())

    async def test_off_by_default_nothing_is_deleted(self) -> None:
        self.enable(False)
        path = self.pending(session="D3")
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.local), (states.UPLOADED, None))
        self.assertTrue(path.exists())

    async def test_undelivered_files_are_never_deleted(self) -> None:
        failed = self.pending(session="D4")
        self.userbot.next_error = RetryLater(60)
        await self.service._upload_one(str(failed))
        uncertain = self.pending(session="D5")
        error = DeliveryUncertain("timeout")
        error.stage = "send"
        self.userbot.next_error = error
        await self.service._upload_one(str(uncertain))
        short = self.pending(session="D6")
        self.service.settings = UploadSettings(
            chat_id=CHAT, enabled=True, min_duration_seconds=60, min_file_bytes=1000, delete_after_upload=True
        )
        await self.service._upload_one(str(short))
        self.assertEqual(self.journal.get(short).state, states.SKIPPED_SHORT)
        for path in (failed, uncertain, short):
            self.assertTrue(path.exists(), path)
        self.assertEqual(self.service.cleaner.delete_local(str(failed)), "skip")
        self.assertEqual(self.service.cleaner.delete_local(str(uncertain)), "skip")

    async def test_a_file_changed_after_registration_is_kept(self) -> None:
        path = self.pending(session="D7")
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, CHAT, 5, 99)
        with path.open("ab") as handle:
            handle.write(b"extra")
        self.assertEqual(self.service.cleaner.delete_local(str(path)), states.LOCAL_KEPT)
        self.assertTrue(path.exists())
        self.assertEqual(self.journal.get(path).local, states.LOCAL_KEPT)
        self.assertIn("не удаляю", self.journal.get(path).last_error)

    async def test_the_open_part_of_a_running_recording_is_not_deleted(self) -> None:
        path = self.pending(session="D8")
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, CHAT, 5, 99)
        self.registry.add(path.parent)
        self.assertEqual(self.service.cleaner.delete_local(str(path)), "retry")
        self.assertTrue(path.exists())
        self.registry.remove(path.parent)
        self.assertEqual(self.service.cleaner.delete_local(str(path)), states.LOCAL_DELETED)

    async def test_a_file_outside_the_recordings_folder_is_never_touched(self) -> None:
        outside = Path(self.tmp.name) / "elsewhere.mp4"
        outside.write_bytes(VIDEO.read_bytes())
        self.journal.add_file(outside, "demo03", "x", outside.stat().st_size, 1.0, states.PENDING, "bg:x")
        self.journal.begin_upload(outside)
        self.journal.mark_uploaded(outside, CHAT, 5, 99)
        self.assertEqual(self.service.cleaner.delete_local(str(outside)), states.LOCAL_KEPT)
        self.assertTrue(outside.exists())

    async def test_an_mp4_directly_in_the_room_folder_never_removes_the_room_folder(self) -> None:
        room = self.recordings / "Bravo demo03"
        room.mkdir(parents=True, exist_ok=True)
        loose = room / "loose-part001.mp4"
        loose.write_bytes(VIDEO.read_bytes())
        h.age(loose, 300)
        self.scan_twice()
        self.assertEqual(self.journal.get(loose).state, states.PENDING)
        await self.service._upload_one(str(loose))
        self.assertFalse(loose.exists())
        self.assertTrue(room.exists())

    async def test_a_locked_file_is_retried_later_not_lost(self) -> None:
        path = self.pending(session="D9")
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, CHAT, 5, 99)
        with path.open("rb"):  # on Windows another program holding the file blocks deleting it
            outcome = self.service.cleaner.delete_local(str(path))
        self.assertEqual(outcome, "retry")
        self.assertTrue(path.exists())
        self.assertIsNone(self.journal.get(path).local)
        self.assertEqual(self.service.cleaner.delete_local(str(path)), states.LOCAL_DELETED)

    async def test_already_missing_file_is_recorded_as_gone(self) -> None:
        path = self.pending(session="D10")
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, CHAT, 5, 99)
        path.unlink()
        self.assertEqual(self.service.cleaner.delete_local(str(path)), states.LOCAL_GONE)

    async def test_cleaner_removes_delivered_leftovers_from_before_the_switch(self) -> None:
        self.enable(False)
        paths = [self.pending(session=f"E{n}") for n in range(3)]
        for path in paths:
            await self.service._upload_one(str(path))
            self.assertTrue(path.exists())
        self.enable(True)
        self.set_timing(clean_start_delay_seconds=0.01)
        task = asyncio.create_task(self.service.cleaner.run())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if not any(path.exists() for path in paths):
                break
        task.cancel()
        self.assertFalse(any(path.exists() for path in paths))
        self.assertEqual(self.journal.deleted_count(), 3)

    async def test_requeued_backlog_is_deleted_after_its_delivery_too(self) -> None:
        old = self.part("Bravo demo03", "B9", 1)
        h.age(old, 5 * 24 * 3600)
        self.scan_twice()
        self.assertEqual(self.journal.get(old).state, states.BACKLOG)
        self.service.requeue(self.service.backlog_summary())
        await self.service._upload_one(str(old))
        self.assertFalse(old.exists())
        self.assertEqual(self.journal.get(old).local, states.LOCAL_DELETED)

    async def test_reconciled_delivery_is_deleted_as_well(self) -> None:
        from live_recorder.delivery.telegram_types import TelegramMessageMatch

        path = self.pending(session="D11")
        error = DeliveryUncertain("timeout")
        error.stage = "send"
        self.userbot.next_error = error
        await self.service._upload_one(str(path))
        self.assertTrue(path.exists(), "unconfirmed: still on disk")
        self.userbot.found = [TelegramMessageMatch(self.settings.chat_id, 1, 777)]
        self.set_timing(reconcile_interval_seconds=0.01)
        task = asyncio.create_task(self.service._reconciler())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if not path.exists():
                break
        task.cancel()
        self.assertFalse(path.exists())
        self.assertEqual(self.journal.get(path).state, states.UPLOADED)

    async def test_a_running_session_counts_parts_deleted_meanwhile(self) -> None:
        older = self.pending(session="G1", number=1)
        newest = self.part("Bravo demo03", "G1", 2)          # still the open part of the running recording
        self.registry.add(older.parent)
        self.journal.begin_upload(older)
        self.journal.mark_uploaded(older, CHAT, 5, 99)
        self.assertEqual(self.service.cleaner.delete_local(str(older)), states.LOCAL_DELETED)
        self.assertTrue(newest.exists() and newest.parent.exists(), "the running session's folder is never removed")
        self.registry.add(self.recordings / "Other" / "S")           # unrelated session: not counted
        self.registry.part_retired(self.recordings / "nowhere" / "x.mp4")
        self.assertEqual(self.registry.remove(older.parent), 1)
        self.assertEqual(self.registry.remove(older.parent), 0)

    async def test_recorder_counts_parts_the_uploader_already_removed(self) -> None:
        import io
        import subprocess
        import threading

        from live_recorder.streaming import recorder as rec

        ts = self.recordings.parent / "clip.ts"
        subprocess.run(
            [h.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=7",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "10", "-f", "mpegts", str(ts)],
            check=True,
        )

        class Stream:
            def open(self):
                return io.BytesIO(ts.read_bytes())

        original_finish = rec._finish_ffmpeg
        recorder = StreamRecorder(self.registry, StreamTails(), segment_seconds=2)
        room = Room("demo03", "Bravo")

        def finish_then_retire(process, tail):
            stderr = original_finish(process, tail)
            for session_dir in self.registry.snapshot():
                parts = sorted(session_dir.glob("*.mp4"))
                self.assertGreaterEqual(len(parts), 3, parts)
                parts[0].unlink()                      # what the uploader does to a delivered part...
                self.registry.part_retired(parts[0])   # ...and what it reports to the running session
            return stderr

        rec._finish_ffmpeg = finish_then_retire
        try:
            produced = await asyncio.to_thread(recorder.record, room, Stream(), threading.Event(), self.paths.room_dir(room))
        finally:
            rec._finish_ffmpeg = original_finish
        remaining = list(self.paths.room_dir(room).glob("*/*.mp4"))
        self.assertGreaterEqual(len(remaining), 2)
        self.assertEqual(produced, len(remaining) + 1, "the deleted part still counts as recorded")

    async def test_files_delivered_to_another_group_stay_on_disk_and_do_not_block_the_cleaner(self) -> None:
        foreign = self.pending(session="H1")
        self.journal.begin_upload(foreign)
        self.journal.mark_uploaded(foreign, -1007654321098, 5, 99)      # the previous destination
        h.age(foreign, 3000)
        mine = self.pending(session="H2")
        self.journal.begin_upload(mine)
        self.journal.mark_uploaded(mine, CHAT, 6, 100)
        self.assertEqual(self.service.cleaner.delete_local(str(foreign)), "skip")
        self.assertTrue(foreign.exists())
        self.set_timing(clean_start_delay_seconds=0.01, clean_batch=1)       # a single slot: the foreign file must not occupy it
        task = asyncio.create_task(self.service.cleaner.run())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if not mine.exists():
                break
        task.cancel()
        self.assertFalse(mine.exists())
        self.assertTrue(foreign.exists())
        self.assertIsNone(self.journal.get(foreign).local)

    async def test_only_the_first_local_outcome_counts(self) -> None:
        path = self.pending(session="G2")
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, CHAT, 5, 99)
        self.journal.mark_local(path, states.LOCAL_DELETED)
        self.journal.mark_local(path, states.LOCAL_GONE)
        self.assertEqual(self.journal.get(path).local, states.LOCAL_DELETED)
        self.assertEqual(self.journal.deleted_count(), 1)

    async def test_two_workers_meeting_at_one_file_delete_it_once(self) -> None:
        path = self.pending(session="G3")
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, CHAT, 5, 99)
        results = await asyncio.gather(
            asyncio.to_thread(self.service.cleaner.delete_local, str(path)),
            asyncio.to_thread(self.service.cleaner.delete_local, str(path)),
        )
        self.assertIn(states.LOCAL_DELETED, results)
        self.assertFalse(path.exists())
        self.assertEqual(self.journal.get(path).local, states.LOCAL_DELETED)
        self.assertEqual(self.service.cleaner.deleting, 0)

    def test_mark_unsent_only_touches_a_delivery_at_the_send_stage(self) -> None:
        base = Path(tempfile.mkdtemp())
        journal = UploadJournal(base / "j.sqlite3")
        for name, (state, stage) in {
            "send": (states.UPLOADING, "send"), "file": (states.UPLOADING, "file"), "pending": (states.PENDING, None),
            "uncertain": (states.UNCERTAIN, "send"), "uploaded": (states.UPLOADED, None),
        }.items():
            journal.add_file(name, "k", "f", 10, 1.0, states.PENDING, "bg:" + name)
            journal._db.execute("UPDATE files SET state=?, stage=?, attempts=1 WHERE path=?", (state, stage, name))
        journal._db.commit()
        for name in ("send", "file", "pending", "uncertain", "uploaded"):
            journal.mark_unsent(name)
        stages = {name: journal.get(name).stage for name in ("send", "file", "pending", "uncertain", "uploaded")}
        self.assertEqual(stages, {"send": "file", "file": "file", "pending": None, "uncertain": "send", "uploaded": None})
        journal.recover_interrupted()  # a crash right after the flood wait: the file starts over, no reconciling
        self.assertEqual((journal.get("send").state, journal.get("send").attempts), (states.PENDING, 0))
        journal.close()

    def test_mark_sending_remembers_the_destination_only_when_it_is_given(self) -> None:
        base = Path(tempfile.mkdtemp())
        journal = UploadJournal(base / "j.sqlite3")
        journal.add_file("a", "k", "f", 10, 1.0, states.PENDING, "bg:a")
        journal.begin_upload("a")
        journal.mark_sending("a")
        self.assertEqual((journal.get("a").chat_id, journal.get("a").thread_id), (None, None))
        journal.mark_sending("a", -1001, 55)
        self.assertEqual((journal.get("a").stage, journal.get("a").chat_id, journal.get("a").thread_id), ("send", -1001, 55))
        journal.close()

    def test_mark_failed_can_spend_the_attempt(self) -> None:
        base = Path(tempfile.mkdtemp())
        journal = UploadJournal(base / "j.sqlite3")
        journal.add_file("a", "k", "f", 10, 1.0, states.PENDING, "bg:a")
        journal.mark_failed("a", "x", None)
        self.assertEqual(journal.get("a").attempts, 0)
        journal.mark_failed("a", "x", None, spend_attempt=True)
        self.assertEqual(journal.get("a").attempts, 1)
        journal.close()

    def test_a_closed_journal_does_not_break_the_late_callers(self) -> None:
        service = up.UploadService(UploadSettings(chat_id=CHAT, enabled=True), RoomStore(Path(tempfile.mkdtemp()) / "r.json"), h.paths(), RecordingRegistry())
        journal = UploadJournal(Path(tempfile.mkdtemp()) / "j.sqlite3")
        service.bind(journal)
        journal.close()
        self.assertEqual(service.backlog_summary(), BacklogSummary((), 0, (), 0))
        self.assertEqual(service.requeue(BacklogSummary(("a",), 1, (), 0)), 0)

    def test_journal_reopens_and_refuses_a_foreign_schema(self) -> None:
        import sqlite3

        base = Path(tempfile.mkdtemp())
        journal = UploadJournal(base / "j.sqlite3")
        journal.add_file("C:/x/a.mp4", "k", "f", 10, 1.0, "uploaded", "bg:1")
        journal.close()
        journal = UploadJournal(base / "j.sqlite3")  # opening a journal again keeps its rows
        self.assertEqual(journal.get("C:/x/a.mp4").state, "uploaded")
        journal.close()
        for foreign in (1, 3):  # an older or a newer layout: refused plainly, never guessed at
            db = sqlite3.connect(base / "j.sqlite3")
            db.execute(f"PRAGMA user_version={foreign}")
            db.commit()
            db.close()
            with self.assertRaises(RuntimeError) as caught:
                UploadJournal(base / "j.sqlite3")
            self.assertIn(f"v{foreign}", str(caught.exception))

    def test_a_config_without_a_telegram_section_switches_uploads_off(self) -> None:
        base = Path(tempfile.mkdtemp())
        (base / "web_only.json").write_text('{"web": {"port": 8765}}', encoding="utf-8")
        settings = AppSettings.load(base / "web_only.json").uploads
        self.assertFalse(settings.enabled)
        self.assertIn("нет раздела telegram", settings.note)
        (base / "flat.json").write_text('{"chat_id": -100123, "workers": 2}', encoding="utf-8")
        flat = AppSettings.load(base / "flat.json").uploads  # the old flat layout is no longer read as a telegram section
        self.assertFalse(flat.enabled)

    def test_the_destination_group_must_come_from_the_config(self) -> None:
        base = Path(tempfile.mkdtemp())
        (base / "nochat.json").write_text('{"telegram": {"workers": 2}}', encoding="utf-8")
        loaded = AppSettings.load(base / "nochat.json").uploads
        self.assertFalse(loaded.enabled)
        self.assertIn("chat_id", loaded.note)
        (base / "off.json").write_text('{"telegram": {"enabled": false}}', encoding="utf-8")
        off = AppSettings.load(base / "off.json").uploads  # switched off on purpose: nothing to complain about
        self.assertFalse(off.enabled)
        self.assertNotIn("chat_id", off.note)
        (base / "ok.json").write_text('{"telegram": {"chat_id": "-1001"}}', encoding="utf-8")
        self.assertEqual(AppSettings.load(base / "ok.json").uploads.chat_id, -1001)
        self.assertFalse(hasattr(up, "DEFAULT_CHAT_ID"), "no group of anybody's is baked into the program")

    def test_the_switch_must_be_a_real_boolean(self) -> None:
        base = Path(tempfile.mkdtemp())
        (base / "on.json").write_text('{"telegram": {"chat_id": -1001, "delete_after_upload": true}}', encoding="utf-8")
        self.assertTrue(AppSettings.load(base / "on.json").uploads.delete_after_upload)
        (base / "str.json").write_text('{"telegram": {"chat_id": -1001, "delete_after_upload": "false"}}', encoding="utf-8")
        broken = AppSettings.load(base / "str.json").uploads
        self.assertFalse(broken.enabled, "a quoted value must not silently count as on")
        self.assertIn("delete_after_upload", broken.note)
        (base / "none.json").write_text('{"telegram": {}}', encoding="utf-8")
        self.assertFalse(AppSettings.load(base / "none.json").uploads.delete_after_upload)


class RankedQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_private_hooks_of_asyncio_queue_that_the_ranked_queue_replaces_are_still_there(self) -> None:
        # RankedQueue overrides `_init`, `_put` and `_get`, which are private to asyncio.Queue: if a new Python renames or
        # re-signs one, the ranks are silently lost. `put_nowait` has to go through `_put`, `get_nowait` through `_get`.
        for name in ("_init", "_put", "_get"):
            self.assertTrue(callable(getattr(asyncio.Queue, name, None)), f"asyncio.Queue.{name} is gone")
        seen: list[str] = []

        class Spy(RankedQueue):
            def _put(self, item: str) -> None:
                seen.append("put")
                super()._put(item)

            def _get(self) -> str:
                seen.append("get")
                return super()._get()

        queue = Spy(maxsize=3)
        queue.put_nowait("a", 1)
        self.assertEqual(queue.get_nowait(), "a")
        self.assertEqual(seen, ["put", "get"])
        self.assertEqual(queue.qsize(), 0)

    async def test_without_ranks_it_is_a_plain_fifo(self) -> None:
        queue = RankedQueue(maxsize=5)
        for item in ("c", "a", "b"):
            queue.put_nowait(item)
        self.assertEqual([queue.get_nowait() for _ in range(3)], ["c", "a", "b"])

    async def test_the_lowest_rank_goes_first_and_equal_ranks_keep_their_arrival_order(self) -> None:
        queue = RankedQueue()
        for item, rank in (("x", 2), ("y", 0), ("z", 2), ("w", 0), ("v", 1)):
            queue.put_nowait(item, rank)
        self.assertEqual([queue.get_nowait() for _ in range(5)], ["y", "w", "v", "x", "z"])

    async def test_reorder_ranks_the_waiting_items_again_and_puts_the_unlisted_ones_behind(self) -> None:
        queue = RankedQueue()
        for item in ("a", "b", "c", "d"):
            queue.put_nowait(item)
        queue.reorder({"c": 0, "a": 1})
        self.assertEqual([queue.get_nowait() for _ in range(4)], ["c", "a", "b", "d"])
        for item in ("a", "b", "c"):
            queue.put_nowait(item, 7)
        queue.reorder({})  # no ranking any more: they are all equal, in the order they came
        self.assertEqual([queue.get_nowait() for _ in range(3)], ["a", "b", "c"])

    async def test_the_queue_still_counts_its_tasks_and_its_size(self) -> None:
        queue = RankedQueue(maxsize=2)
        queue.put_nowait("a", 3)
        queue.put_nowait("b", 1)
        self.assertTrue(queue.full())
        with self.assertRaises(asyncio.QueueFull):
            queue.put_nowait("c")
        queue.reorder({"a": 0, "b": 1})
        self.assertEqual(queue.qsize(), 2)
        self.assertEqual(await queue.get(), "a")
        queue.task_done()
        self.assertEqual(await queue.get(), "b")
        queue.task_done()
        await asyncio.wait_for(queue.join(), 1)  # every put was matched by a task_done: reorder lost none


class UploadOrderTests(Base):
    """The order the waiting files go out in: the favorites' first, then the rooms on air, then the rest; oldest first inside."""

    BASE_TIME = 1_700_000_000.0

    def add(self, room_key: str, name: str, age: int, *, state: str = states.PENDING, priority: int = 0) -> str:
        """A file of the room that is `age` seconds younger than the first one (a bigger age = a newer file)."""
        path = self.recordings / room_key / name
        self.journal.add_file(path, room_key, room_key, 1000, self.BASE_TIME + age, state, f"bg:{name}", priority)
        return str(path)

    def backlog(self) -> dict[str, str]:
        """Two files of each of three rooms, interleaved in time; the oldest belong to the room that is neither."""
        files = {}
        for age, (room, name) in enumerate(
            (("other1", "o1"), ("live1", "l1"), ("fav1", "f1"), ("other1", "o2"), ("live1", "l2"), ("fav1", "f2")), start=1
        ):
            files[name] = self.add(room, name, age)
        return files

    def named(self, files: dict[str, str], paths: list[str]) -> list[str]:
        by_path = {path: name for name, path in files.items()}
        return [by_path[path] for path in paths]

    def service_with(self, tiers) -> up.UploadService:
        service = up.UploadService(
            self.settings, self.store, self.paths, self.registry, userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            room_tiers=tiers,
        )
        service.bind(self.journal, self.userbot)  # type: ignore[arg-type]
        return service

    async def test_without_a_ranking_the_order_is_the_old_one_oldest_first(self) -> None:
        files = self.backlog()
        expected = ["o1", "l1", "f1", "o2", "l2", "f2"]
        self.assertEqual(self.named(files, self.journal.pending_paths(5, 10)), expected)
        self.assertEqual(self.named(files, self.journal.pending_paths(5, 10, ())), expected)
        self.assertEqual(self.named(files, self.journal.pending_paths(5, 10, [set(), frozenset()])), expected)

    async def test_the_favorites_come_first_then_the_rooms_on_air_then_the_rest_and_each_tier_is_oldest_first(self) -> None:
        files = self.backlog()
        ranked = [{"fav1"}, {"live1"}]
        self.assertEqual(self.named(files, self.journal.pending_paths(5, 10, ranked)), ["f1", "f2", "l1", "l2", "o1", "o2"])

    async def test_the_limit_is_applied_after_the_ranking(self) -> None:
        old = [self.add("other1", f"old{index:02d}", index) for index in range(40)]
        favorite = [self.add("fav1", f"new{index}", 1000 + index) for index in range(2)]
        self.assertEqual(self.journal.pending_paths(5, 3), old[:3], "oldest first, as before")
        self.assertEqual(self.journal.pending_paths(5, 3, [{"fav1"}]), [*favorite, old[0]], "a newer favorite file is not cut off")

    async def test_a_room_in_two_groups_counts_in_the_better_one(self) -> None:
        files = self.backlog()
        ranked = [{"fav1"}, {"fav1", "live1"}]
        self.assertEqual(self.named(files, self.journal.pending_paths(5, 10, ranked)), ["f1", "f2", "l1", "l2", "o1", "o2"])

    async def test_priority_still_comes_before_age_inside_a_tier(self) -> None:
        newer = self.add("fav1", "new", 50)
        late = self.add("fav1", "late", 10, priority=1)  # older, but sent on request after the fresh ones
        elsewhere = self.add("other1", "else", 1)
        self.assertEqual(self.journal.pending_paths(5, 10, [{"fav1"}]), [newer, late, elsewhere])
        self.assertEqual(self.journal.pending_paths(5, 10), [elsewhere, newer, late])

    async def test_what_may_be_sent_does_not_depend_on_the_ranking(self) -> None:
        fresh = self.add("fav1", "fresh", 1)
        spent = self.add("fav1", "spent", 2, state=states.FAILED)
        self.journal._update(spent, attempts=5)
        later = self.add("fav1", "later", 3, state=states.FAILED)
        self.journal._update(later, attempts=1, next_attempt_at=time.time() + 3600)
        retry = self.add("fav1", "retry", 4, state=states.FAILED)
        self.journal._update(retry, attempts=1, next_attempt_at=time.time() - 5)
        for state in (states.UPLOADING, states.UPLOADED, states.UNCERTAIN, states.BACKLOG, states.SKIPPED_SMALL):
            self.add("fav1", f"no-{state}", 5, state=state)
        plain = self.add("other1", "plain", 6)
        self.assertEqual(self.journal.pending_paths(5, 50), [fresh, retry, plain])
        self.assertEqual(self.journal.pending_paths(5, 50, [{"fav1"}]), [fresh, retry, plain])
        self.assertEqual(self.journal.pending_paths(5, 50, [{"other1"}]), [plain, fresh, retry])

    async def test_room_keys_with_quotes_and_non_latin_letters_are_matched_as_they_are(self) -> None:
        odd = self.add("it's \"x\" комната", "odd", 5)
        plain = self.add("other1", "plain", 1)
        self.assertEqual(self.journal.pending_paths(5, 10, [{"it's \"x\" комната"}]), [odd, plain])

    async def test_the_service_asks_for_the_ranking_every_time_so_a_changed_star_counts_at_once(self) -> None:
        files = self.backlog()
        favorites: list[str] = []
        service = self.service_with(lambda: (frozenset(favorites),))
        self.assertEqual(self.named(files, service._pending(self.journal, 10)[0]), ["o1", "l1", "f1", "o2", "l2", "f2"])
        self.assertFalse(service._pending(self.journal, 10)[1], "no one is a favorite: nothing is ranked")
        favorites.append("fav1")
        paths, ranked = service._pending(self.journal, 10)
        self.assertEqual((self.named(files, paths), ranked), (["f1", "f2", "o1", "l1", "o2", "l2"], True))
        favorites[:] = ["other1"]
        self.assertEqual(self.named(files, service._pending(self.journal, 10)[0]), ["o1", "o2", "l1", "f1", "l2", "f2"])

    async def test_a_service_given_nothing_to_rank_by_sends_oldest_first(self) -> None:
        files = self.backlog()
        for service in (self.service_with(None), self.service_with(lambda: ()), self.service_with(lambda: (set(), set()))):
            paths, ranked = service._pending(self.journal, 10)
            self.assertEqual((self.named(files, paths), ranked), (["o1", "l1", "f1", "o2", "l2", "f2"], False))

    async def test_a_ranking_that_fails_costs_nothing_but_the_order_and_is_told_once(self) -> None:
        files = self.backlog()

        def broken():
            raise RuntimeError("the rooms are not readable")

        service = self.service_with(broken)
        with self.assertLogs("live_recorder", "ERROR") as logged:
            first = service._pending(self.journal, 10)
        self.assertEqual((self.named(files, first[0]), first[1]), (["o1", "l1", "f1", "o2", "l2", "f2"], False))
        self.assertEqual(len(logged.records), 1)
        with self.assertNoLogs("live_recorder", "ERROR"):
            service._pending(self.journal, 10)  # the same failure again is not logged again

    async def queued_order(self, service: up.UploadService) -> list[str]:
        return [item for _rank, _order, item in sorted(service._queue._queue)]

    async def test_the_pump_puts_a_room_that_became_a_favorite_ahead_of_the_files_that_already_wait(self) -> None:
        files = self.backlog()
        favorites: list[str] = []
        service = self.service_with(lambda: (frozenset(favorites),))
        service.timing = dataclasses.replace(service.timing, pump_interval_seconds=0.05)
        task = asyncio.create_task(service._pump())
        try:
            for _ in range(100):
                if service._queue.qsize() == 6:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(self.named(files, await self.queued_order(service)), ["o1", "l1", "f1", "o2", "l2", "f2"])
            favorites.append("fav1")
            await asyncio.sleep(0.4)
            self.assertEqual(self.named(files, await self.queued_order(service)), ["f1", "f2", "o1", "l1", "o2", "l2"])
            favorites[:] = []  # the star is taken away again: back to oldest first
            await asyncio.sleep(0.4)
            self.assertEqual(self.named(files, await self.queued_order(service)), ["o1", "l1", "f1", "o2", "l2", "f2"])
            self.assertEqual(service._queue.qsize(), 6, "no file was lost or queued twice")
        finally:
            task.cancel()

    async def test_the_pump_hands_out_in_the_order_of_the_tiers(self) -> None:
        files = self.backlog()
        service = self.service_with(lambda: ({"fav1"}, {"live1"}))
        service.timing = dataclasses.replace(service.timing, pump_interval_seconds=0.05)
        task = asyncio.create_task(service._pump())
        try:
            for _ in range(100):
                if service._queue.qsize() == 6:
                    break
                await asyncio.sleep(0.05)
            handed = [await service._queue.get() for _ in range(6)]
        finally:
            task.cancel()
        self.assertEqual(self.named(files, handed), ["f1", "f2", "l1", "l2", "o1", "o2"])

    async def test_a_file_that_comes_later_takes_its_place_by_rank_not_the_front_of_the_line(self) -> None:
        favorite = self.add("fav1", "fav", 10)
        other = self.add("other1", "other", 20)
        service = self.service_with(lambda: ({"fav1"},))
        service.timing = dataclasses.replace(service.timing, pump_interval_seconds=0.05)
        task = asyncio.create_task(service._pump())
        try:
            for _ in range(100):
                if service._queue.qsize() == 2:
                    break
                await asyncio.sleep(0.05)
            newer_other = self.add("other1", "newer", 30)
            newer_favorite = self.add("fav1", "newer-fav", 40)
            for _ in range(100):
                if service._queue.qsize() == 4:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
            self.assertEqual(await self.queued_order(service), [favorite, newer_favorite, other, newer_other])
        finally:
            task.cancel()

    async def test_the_pump_without_a_ranking_keeps_the_order_in_which_files_came_even_for_an_older_late_file(self) -> None:
        service = self.service_with(None)
        service.timing = dataclasses.replace(service.timing, pump_interval_seconds=0.05)
        newer = self.add("other1", "newer", 100)
        task = asyncio.create_task(service._pump())
        try:
            for _ in range(100):
                if service._queue.qsize() == 1:
                    break
                await asyncio.sleep(0.05)
            older = self.add("other1", "older", 1)  # found later, but older (a retry that came due, say)
            for _ in range(100):
                if service._queue.qsize() == 2:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.3)
            self.assertEqual(await self.queued_order(service), [newer, older])
        finally:
            task.cancel()


class MediaBusyTests(unittest.TestCase):
    """What ffmpeg prints about a file decides whether the file is bad (for good) or only busy (try again)."""

    def probe(self, stderr: str):
        from live_recorder.delivery import media as media_module

        completed = mock.Mock(stderr=stderr.encode("utf-8"), returncode=1)
        with mock.patch.object(media_module.subprocess, "run", return_value=completed):
            return media_module.MediaInspector().probe(Path("x.mp4"))

    def test_the_deadlines_of_ffmpeg_are_read_from_the_timing(self) -> None:
        import subprocess

        from live_recorder.delivery import media as media_module

        inspector = media_module.MediaInspector()
        inspector.timing = media_module.MediaTiming(probe_timeout_seconds=7, thumbnail_timeout_seconds=9)
        with mock.patch.object(media_module.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 7)) as run:
            with self.assertRaises(media_module.MediaBusy):
                inspector.probe(Path("x.mp4"))
            self.assertEqual(run.call_args.kwargs["timeout"], 7)
            self.assertIsNone(inspector.thumbnail(Path("x.mp4"), Path("x.jpg")))
            self.assertEqual(run.call_args.kwargs["timeout"], 9)
        self.assertEqual(media_module.MediaInspector().timing, media_module.MediaTiming(60.0, 60.0))

    def test_a_file_that_something_holds_is_busy_not_invalid(self) -> None:
        from live_recorder.delivery.media import MediaBusy

        for text in (
            "x.mp4: Permission denied",
            "x.mp4: The process cannot access the file because it is being used by another process.",
            "x.mp4: Device or resource busy",
            "[mov @ 0000] error reading header\nx.mp4: PERMISSION DENIED",
        ):
            with self.subTest(text), self.assertRaises(MediaBusy):
                self.probe(text)

    def test_a_file_that_is_no_video_is_still_invalid_for_good(self) -> None:
        from live_recorder.delivery.media import MediaBusy, MediaError

        for text in ("x.mp4: Invalid data found when processing input", "x.mp4: No such file or directory", ""):
            with self.subTest(text), self.assertRaises(MediaError) as caught:
                self.probe(text)
            self.assertNotIsInstance(caught.exception, MediaBusy)

    def test_a_readable_file_gives_its_facts_even_if_the_text_mentions_a_denied_stream(self) -> None:
        info = self.probe(
            "Input #0, mov, from 'x.mp4':\n  Duration: 00:01:30.50, start: 0.0, bitrate: 900 kb/s\n"
            "  Stream #0:0: Video: h264, yuv420p, 540x960, 24 fps\n  Metadata: comment: Permission denied"
        )
        self.assertEqual((info.duration, info.width, info.height), (90.5, 540, 960))


class JournalCreationTests(unittest.TestCase):
    def test_the_newest_recording_of_each_room_is_read_without_the_uploaders_connection(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "j.sqlite3"
            self.assertEqual(UploadJournal.last_recorded(path), {}, "no journal yet")
            journal = UploadJournal(path)
            try:
                journal.add_file("C:/rec/a1.mp4", "roomA", "Room A", 10, 100.0, states.UPLOADED, "m1")
                journal.add_file("C:/rec/a2.mp4", "roomA", "Room A", 10, 300.0, states.PENDING, "m2")
                journal.add_file("C:/rec/b1.mp4", "roomB", "Room B", 10, 200.0, states.UPLOADED, "m3")
                self.assertEqual(UploadJournal.last_recorded(path), {"roomA": 300.0, "roomB": 200.0})
            finally:
                journal.close()

    def test_a_journal_whose_creation_was_cut_short_is_finished_at_the_next_start(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "j.sqlite3"
            UploadJournal(path).close()
            db = sqlite3.connect(path)  # the program was killed after the first table: the others and the version are missing
            db.execute("DROP TABLE topics")
            db.execute("DROP TABLE meta")
            db.execute("PRAGMA user_version=0")
            db.commit()
            db.close()
            journal = UploadJournal(path)  # used to fail with "table files already exists"
            try:
                journal.set_meta("k", "v")
                journal.set_topic("room", -100, 7)
                self.assertEqual((journal.get_meta("k"), journal.topic_for("room")), ("v", (-100, 7)))
            finally:
                journal.close()
            db = sqlite3.connect(path)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], states.SCHEMA_VERSION)
            db.close()

    def test_even_the_files_table_and_its_index_may_be_there_already(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "j.sqlite3"
            UploadJournal(path).close()
            db = sqlite3.connect(path)
            db.execute("PRAGMA user_version=0")
            db.commit()
            db.close()
            UploadJournal(path).close()


class StrictSettingsTests(unittest.TestCase):
    def load(self, telegram: dict) -> UploadSettings:
        path = Path(tempfile.mkdtemp()) / "c.json"
        path.write_text(json.dumps({"telegram": {"chat_id": -1001, **telegram}}), encoding="utf-8")
        return AppSettings.load(path).uploads

    def test_every_switch_of_the_section_must_be_a_real_boolean(self) -> None:
        for key in ("enabled", "auto_create_topics", "delete_after_upload"):
            for bad in ("false", "no", "true", 0, 1, None, [], {}):
                with self.subTest(key=key, bad=bad):
                    loaded = self.load({key: bad})
                    self.assertFalse(loaded.enabled, "a value that is not a boolean never switches anything on")
                    self.assertIn(key, loaded.note)
        self.assertFalse(self.load({"enabled": False}).enabled)
        self.assertTrue(self.load({"enabled": True}).enabled)
        self.assertFalse(self.load({"auto_create_topics": False}).auto_create_topics)
        self.assertTrue(self.load({}).auto_create_topics)

    def test_a_chat_id_of_zero_is_a_missing_one(self) -> None:
        for bad in (0, "0", "", None, False):
            with self.subTest(bad=bad):
                loaded = self.load({"chat_id": bad})
                self.assertFalse(loaded.enabled)
                self.assertIn("chat_id", loaded.note)
        off = self.load({"chat_id": 0, "enabled": False})
        self.assertNotIn("chat_id", off.note, "switched off on purpose: nothing to complain about")

    def test_the_numbers_are_checked(self) -> None:
        for key, bad in (("max_attempts", 0), ("max_attempts", -1), ("min_file_mb", -1), ("min_duration_seconds", -5),
                         ("reconcile_max_checks", 0), ("reconcile_window_hours", 0), ("reconcile_window_hours", -2),
                         ("min_file_mb", "nan"), ("min_duration_seconds", "inf")):
            with self.subTest(key=key, bad=bad):
                loaded = self.load({key: bad})
                self.assertFalse(loaded.enabled)
                self.assertIn(key, loaded.note)
        good = self.load({"max_attempts": 1, "min_file_mb": 0, "min_duration_seconds": 0, "reconcile_max_checks": 1, "reconcile_window_hours": 0.5})
        self.assertTrue(good.enabled, good.note)
        self.assertEqual((good.max_attempts, good.min_file_bytes, good.min_duration_seconds, good.reconcile_window_hours), (1, 0, 0.0, 0.5))
        default = self.load({})
        self.assertEqual(
            (default.upload_limit_bytes, default.parallel_parts, default.min_file_bytes, default.max_attempts),
            (UploadSettings().upload_limit_bytes, UploadSettings().parallel_parts, UploadSettings().min_file_bytes, UploadSettings().max_attempts),
        )
        self.assertIn(str(settings_module.MAX_UPLOAD_LIMIT_BYTES), self.load({"upload_limit_bytes": 5_000_000_000}).note)

    def test_the_raw_section_with_the_secrets_is_never_printed(self) -> None:
        loaded = self.load({"api_id": 12345, "api_hash": "0123456789abcdef0123456789abcdef"})
        self.assertEqual(loaded.telegram["api_hash"], "0123456789abcdef0123456789abcdef", "it is still there for the credentials")
        self.assertNotIn("0123456789abcdef", repr(loaded))
        self.assertNotIn("api_hash", repr(loaded))


class GuardTests(Base):
    """Guards of the delivery that the S3 mutation check found nothing watching; each test names its condition."""

    OTHER_CHAT = -1007654321098  # the previous destination

    def enable(self, on: bool) -> None:
        self.service.settings = UploadSettings(
            chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000, delete_after_upload=on
        )

    def pending(self, session: str, number: int = 1) -> Path:
        path = self.part("Bravo demo03", session, number)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path

    def delivered(self, session: str, *, chat: int = CHAT) -> Path:
        path = self.pending(session)
        self.journal.begin_upload(path)
        self.journal.mark_uploaded(path, chat, 5, 99)
        return path

    def sql(self, statement: str, *params) -> None:
        self.journal._db.execute(statement, params)
        self.journal._db.commit()

    async def run_reconciler(self, seconds: float = 0.4) -> None:
        self.set_timing(reconcile_interval_seconds=0.01)
        task = asyncio.create_task(self.service._reconciler())
        await asyncio.sleep(seconds)
        task.cancel()

    async def uncertain(self, session: str) -> Path:
        path = self.pending(session)
        error = DeliveryUncertain("timeout")
        error.stage = "send"  # type: ignore[attr-defined]
        self.userbot.next_error = error
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN)
        return path

    # --- the cleaner: what must be true before a file is deleted ------------------------------------------
    async def test_a_record_that_is_not_uploaded_or_has_no_message_id_is_never_deleted(self) -> None:
        self.enable(True)
        not_uploaded = self.delivered("G10")
        self.sql("UPDATE files SET state=? WHERE path=?", states.FAILED, str(not_uploaded))
        no_message = self.delivered("G11")
        self.sql("UPDATE files SET message_id=NULL WHERE path=?", str(no_message))
        for path in (not_uploaded, no_message):
            self.assertEqual(self.service.cleaner.delete_local(str(path)), "skip", path.name)
            self.assertTrue(path.exists(), path.name)

    async def test_a_file_whose_local_outcome_is_recorded_is_not_deleted_later(self) -> None:
        self.enable(True)
        path = self.delivered("G12")
        self.journal.mark_local(path, states.LOCAL_KEPT, "it had changed")
        self.assertEqual(self.service.cleaner.delete_local(str(path)), "skip")
        self.assertTrue(path.exists())

    async def test_nothing_is_deleted_while_the_switch_is_off(self) -> None:
        self.enable(False)
        path = self.delivered("G13")
        self.assertEqual(self.service.cleaner.delete_local(str(path)), "skip")
        self.assertFalse(await self.service.cleaner.remove_local(str(path)))
        self.assertTrue(path.exists())

    async def test_only_mp4_files_are_deleted(self) -> None:
        self.enable(True)
        note = self.recordings / "Bravo demo03" / "G14" / "notes.txt"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_bytes(b"x" * 2000)
        self.journal.add_file(note, "demo03", "Bravo demo03", 2000, 1.0, states.PENDING, "bg:note")
        self.journal.begin_upload(note)
        self.journal.mark_uploaded(note, CHAT, 5, 99)
        self.assertEqual(self.service.cleaner.delete_local(str(note)), states.LOCAL_KEPT)
        self.assertTrue(note.exists())

    async def test_a_file_that_cannot_be_examined_is_retried_not_marked_gone(self) -> None:
        self.enable(True)
        path = self.delivered("G15")
        real_stat = os.stat

        def failing(target, *args, **kwargs):
            if str(target) == str(path):
                raise PermissionError("denied")
            return real_stat(target, *args, **kwargs)

        with mock.patch("live_recorder.delivery.cleaner.os.stat", failing):
            outcome = self.service.cleaner.delete_local(str(path))
        self.assertEqual(outcome, "retry")
        self.assertTrue(path.exists())
        self.assertIsNone(self.journal.get(path).local)

    async def test_a_read_only_file_is_made_writable_and_deleted(self) -> None:
        self.enable(True)
        path = self.delivered("G16")
        os.chmod(path, stat.S_IREAD)
        self.addCleanup(lambda: path.exists() and os.chmod(path, stat.S_IWRITE))  # a regression must not poison the sandbox
        self.assertEqual(self.service.cleaner.delete_local(str(path)), states.LOCAL_DELETED)
        self.assertFalse(path.exists())

    async def test_the_folder_of_a_running_session_stays_when_its_last_part_goes(self) -> None:
        self.enable(True)
        path = self.delivered("G17")
        self.registry.add(path.parent)
        self.assertEqual(self.service.cleaner.delete_local(str(path), active=set()), states.LOCAL_DELETED)
        self.assertTrue(path.parent.is_dir(), "the recorder is still writing there")

    async def test_the_cleaner_loop_leaves_a_retried_file_alone_for_its_cooldown(self) -> None:
        self.enable(True)
        path = self.delivered("G18")
        self.registry.add(path.parent)  # the only part of a running session is its open part: "retry" every time
        calls: list[str] = []
        real = self.service.cleaner.delete_local

        def counting(key, active=None):
            calls.append(key)
            return real(key, active)

        self.service.cleaner.delete_local = counting  # type: ignore[method-assign]
        rounds: list[int] = []
        real_batch = self.journal.undeleted_uploaded

        def counting_batch(*args, **kwargs):
            rounds.append(1)
            return real_batch(*args, **kwargs)

        self.journal.undeleted_uploaded = counting_batch  # type: ignore[method-assign]
        self.set_timing(clean_start_delay_seconds=0.01, clean_interval_seconds=0.02)
        task = asyncio.create_task(self.service.cleaner.run())
        for _ in range(500):  # the loop has looked again and again, and the file was still left alone
            if len(rounds) >= 8:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        self.assertGreaterEqual(len(rounds), 8)
        self.assertEqual(len(calls), 1, "tried once, then left for `clean_retry_seconds`")
        self.assertTrue(path.exists())

    async def test_a_deletion_in_progress_is_counted_for_the_shutdown(self) -> None:
        self.enable(True)
        path = self.delivered("G19")
        seen: list[int] = []
        real = self.service.cleaner._delete_local_now

        def watching(path_text, active):
            seen.append(self.service.cleaner.deleting)
            return real(path_text, active)

        self.service.cleaner._delete_local_now = watching  # type: ignore[method-assign]
        await asyncio.to_thread(self.service.cleaner.delete_local, str(path))
        self.assertEqual(seen, [1])
        self.assertEqual(self.service.cleaner.deleting, 0)

    async def test_the_shutdown_waits_for_a_deletion_that_has_started(self) -> None:
        self.enable(True)
        path = self.delivered("G20")
        started, finished = threading.Event(), threading.Event()
        real = self.service.cleaner._delete_local_now

        def slow(path_text, active):
            started.set()
            time.sleep(0.6)
            outcome = real(path_text, active)
            finished.set()
            return outcome

        self.service.cleaner._delete_local_now = slow  # type: ignore[method-assign]
        worker = asyncio.create_task(asyncio.to_thread(self.service.cleaner.delete_local, str(path)))
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        self.assertTrue(started.is_set())
        await self.service._shutdown()
        self.assertTrue(finished.is_set(), "the journal must not be closed under a deletion")
        await worker

    # --- the pipeline: no second send, no duplicate queueing --------------------------------------------------
    async def test_an_uploaded_file_is_not_sent_again(self) -> None:
        path = self.delivered("G21")
        path.unlink()  # were it examined again, it would look missing
        await self.service._upload_one(str(path))
        self.assertEqual(self.journal.get(path).state, states.UPLOADED)
        self.assertEqual(self.userbot.sent, [])

    async def test_two_workers_meeting_at_one_file_send_it_once(self) -> None:
        path = self.pending("G22")
        self.userbot.send_delay = 0.1
        await asyncio.gather(self.service._upload_one(str(path)), self.service._upload_one(str(path)))
        self.assertEqual(len(self.userbot.sent), 1)
        self.assertEqual(self.journal.get(path).state, states.UPLOADED)

    async def test_the_pump_queues_each_file_once_and_nothing_while_intake_is_paused(self) -> None:
        paths = [self.pending("G23"), self.pending("G24")]
        self.set_timing(pump_interval_seconds=0.05)
        self.service._intake_paused.set()
        task = asyncio.create_task(self.service._pump())
        await asyncio.sleep(0.3)  # several rounds
        self.assertEqual(self.service._queue.qsize(), 0, "paused: the files stay in the journal")
        self.service._intake_paused.clear()
        for _ in range(200):
            if self.service._queue.qsize() >= len(paths):
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # and more rounds: a file that is queued is not queued again
        task.cancel()
        queued = [self.service._queue.get_nowait() for _ in range(self.service._queue.qsize())]
        self.assertEqual(sorted(queued), sorted(str(path) for path in paths))

    async def test_cancel_while_the_topic_is_looked_up_gives_the_attempt_back(self) -> None:
        path = self.pending("G25")

        async def slow_topics() -> dict:
            await asyncio.sleep(30)
            return {}

        self.userbot.list_topics = slow_topics  # type: ignore[method-assign]
        task = asyncio.create_task(self.service._upload_one(str(path)))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if self.journal.get(path).state == states.UPLOADING:
                break
        await asyncio.sleep(0.1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))

    async def test_a_known_file_is_never_reexamined_by_the_scanner(self) -> None:
        path = self.delivered("G40")
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])  # cut off later, and long untouched
        h.age(path, 20 * 60)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.UPLOADED)

    async def test_the_shutdown_lets_a_running_transfer_finish_within_the_wait(self) -> None:
        path = self.pending("G41")
        self.userbot.send_delay = 0.2
        task = asyncio.create_task(self.service._upload_one(str(path)))
        for _ in range(200):
            await asyncio.sleep(0.02)
            if self.service._uploads:
                break
        self.assertTrue(self.service._uploads)
        self.service._wait_seconds = 15.0
        await self.service._shutdown()
        self.assertEqual(self.journal.get(path).state, states.UPLOADED, "the shutdown did not wait for the transfer")
        await task

    async def test_abandoning_cuts_the_shutdown_wait_short(self) -> None:
        path = self.pending("G42")
        self.userbot.send_delay = 2.0
        task = asyncio.create_task(self.service._upload_one(str(path)))
        for _ in range(200):
            await asyncio.sleep(0.02)
            if self.service._uploads:
                break
        self.assertTrue(self.service._uploads)
        self.service._wait_seconds = 30.0
        self.service.abandon()
        started = time.monotonic()
        await self.service._shutdown()
        self.assertLess(time.monotonic() - started, 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    # --- the reconciler: when "not found" is evidence ---------------------------------------------------------------
    async def test_reconcile_waits_while_offline(self) -> None:
        from live_recorder.delivery.telegram_types import TelegramMessageMatch

        path = await self.uncertain("G30")
        self.userbot.state = "offline"
        self.userbot.found = [TelegramMessageMatch(CHAT, 1, 777)]
        await self.run_reconciler()
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN)

    async def test_nothing_found_over_a_link_that_dropped_proves_nothing(self) -> None:
        path = await self.uncertain("G31")

        async def dropped(**kwargs):
            self.userbot.state = "offline"
            return []

        self.userbot.find_uploaded = dropped  # type: ignore[method-assign]
        await self.run_reconciler()
        record = self.journal.get(path)
        self.assertEqual((record.state, record.reconcile_attempts), (states.UNCERTAIN, 0))

    async def test_nothing_found_spends_a_check(self) -> None:
        path = await self.uncertain("G32")
        self.userbot.found = []
        await self.run_reconciler()
        record = self.journal.get(path)
        self.assertNotEqual((record.state, record.reconcile_attempts), (states.UNCERTAIN, 0))

    async def test_reconcile_never_looks_in_a_topic_of_another_chat(self) -> None:
        path = await self.uncertain("G33")
        self.sql("UPDATE files SET chat_id=?, thread_id=? WHERE path=?", self.OTHER_CHAT, 77, str(path))
        self.journal.set_topic("demo03", CHAT, 321)
        seen: list[int] = []

        async def find(**kwargs):
            seen.append(kwargs["thread_id"])
            return []

        self.userbot.find_uploaded = find  # type: ignore[method-assign]
        await self.run_reconciler(0.2)
        self.assertEqual(set(seen), {321}, "the recorded topic belongs to the old group: the room's topic of this one is used")

    async def test_reconcile_without_a_topic_of_this_chat_spends_a_check_and_looks_nowhere(self) -> None:
        path = await self.uncertain("G34")
        self.sql("UPDATE files SET chat_id=NULL, thread_id=NULL WHERE path=?", str(path))
        self.journal.forget_topic("demo03")
        self.journal.set_topic("demo03", self.OTHER_CHAT, 400)  # the room has a topic, but in the old group
        seen: list[int] = []

        async def find(**kwargs):
            seen.append(kwargs["thread_id"])
            return []

        self.userbot.find_uploaded = find  # type: ignore[method-assign]
        await self.run_reconciler(0.2)
        self.assertEqual(seen, [])
        record = self.journal.get(path)
        self.assertNotEqual((record.state, record.reconcile_attempts), (states.UNCERTAIN, 0))

    # --- the topics: never a second one for a room --------------------------------------------------------------------
    async def test_two_workers_asking_for_a_new_topic_create_it_once(self) -> None:
        created: list[str] = []

        async def stale_list() -> dict:
            return {}  # a list that does not show the topic that was just made

        async def create(title: str) -> int:
            created.append(title)
            await asyncio.sleep(0.05)
            return 600

        self.userbot.list_topics = stale_list  # type: ignore[method-assign]
        self.userbot.create_topic = create  # type: ignore[method-assign]
        results = await asyncio.gather(
            self.service.topics.ensure_topic("demo03", "Bravo demo03"),
            self.service.topics.ensure_topic("demo03", "Bravo demo03"),
        )
        self.assertEqual(created, ["Bravo demo03"])
        self.assertEqual(results[0], results[1])

    async def test_an_alias_topic_that_belongs_to_another_room_is_not_taken(self) -> None:
        self.userbot.topics["bravo bigo"] = 10
        self.journal.set_topic("demo02", CHAT, 10)
        chat_id, thread_id = await self.service.topics.ensure_topic("demo03", "Bravo demo03", ("Bravo bigo",))
        self.assertNotEqual(thread_id, 10)
        self.assertEqual(self.userbot.created, ["Bravo demo03"])


class DeliveryFixesTests(Base):
    """Findings of the delivery audit: each test fails on the code before the fix."""

    def pending(self, folder="Bravo demo03", session="W1", number=1, **kw) -> Path:
        path = self.part(folder, session, number, **kw)
        self.scan_twice()
        self.assertEqual(self.journal.get(path).state, states.PENDING)
        return path

    async def run_worker(self, path: Path) -> None:
        """The path goes through a worker the way the pump hands it over; returns when the worker is done with it."""
        self.service._queue.put_nowait(str(path))
        self.service._queued.add(str(path))
        task = asyncio.create_task(self.service._worker())
        for _ in range(300):
            await asyncio.sleep(0.02)
            if str(path) not in self.service._queued:
                break
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    # --- D1: a confirmed send must never be sent again -------------------------------------------
    async def test_a_journal_that_cannot_record_a_confirmed_send_leaves_it_unconfirmed_and_it_is_never_sent_again(self) -> None:
        import sqlite3

        path = self.pending()
        with mock.patch.object(self.journal, "mark_uploaded", side_effect=sqlite3.OperationalError("disk I/O error")) as write:
            await self.run_worker(path)
        self.assertEqual(write.call_count, self.service.timing.journal_write_tries, "the write was tried again before it was given up")
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN, "a plain failure would be retried and the file sent twice")
        await self.service._upload_one(str(path))  # whatever picks the file up next
        self.assertEqual(len(self.userbot.sent), 1)
        self.assertTrue(any("не подтверждена" in text for _, text in self.events), self.events)

    async def test_a_journal_write_that_fails_once_after_a_confirmed_send_is_tried_again(self) -> None:
        import sqlite3

        path = self.pending(session="W2")
        real = self.journal.mark_uploaded
        calls: list[int] = []

        def flaky(*args):
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            real(*args)

        with mock.patch.object(self.journal, "mark_uploaded", flaky):
            await self.service._upload_one(str(path))
        self.assertEqual((self.journal.get(path).state, len(calls), len(self.userbot.sent)), (states.UPLOADED, 2, 1))

    async def test_a_refusal_at_the_send_stage_is_still_a_retryable_failure_not_an_unconfirmed_delivery(self) -> None:
        from telethon import errors

        path = self.pending(session="W3")
        error = errors.ChatWriteForbiddenError(None)
        error.stage = "send"  # type: ignore[attr-defined]  # raised by the fake after the send stage began
        self.userbot.next_error = error
        await self.run_worker(path)
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts, record.stage), (states.FAILED, 1, None))
        self.assertIsNotNone(record.next_attempt_at)

    async def test_an_unconfirmed_delivery_that_cannot_be_written_stays_at_the_send_stage_for_the_next_start(self) -> None:
        import sqlite3

        path = self.pending(session="W4")
        self.journal.begin_upload(path)
        self.journal.mark_sending(path)
        with mock.patch.object(self.journal, "mark_uncertain", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("live_recorder", "ERROR"):
            self.service._failed(str(path), RuntimeError("boom"))
        self.assertEqual((self.journal.get(path).state, self.journal.get(path).stage), (states.UPLOADING, states.STAGE_SEND))
        self.journal.recover_interrupted()
        self.assertEqual(self.journal.get(path).state, states.UNCERTAIN)

    # --- D2 ---------------------------------------------------------------------------------------
    async def test_a_file_that_cannot_be_examined_right_now_is_not_marked_missing(self) -> None:
        path = self.pending(session="W5")
        real = Path.stat

        def locked(self_, *args, **kwargs):
            if self_ == path:
                raise PermissionError(13, "access denied")
            return real(self_, *args, **kwargs)

        with mock.patch.object(Path, "stat", locked), self.assertLogs("live_recorder", "WARNING"):
            await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.FAILED, 1), "an attempt is spent, the file is still wanted")
        self.assertEqual(self.userbot.sent, [])

    # --- D3 ---------------------------------------------------------------------------------------
    async def test_a_flood_wait_turned_down_while_the_topic_is_made_defers_the_file_without_an_attempt(self) -> None:
        path = self.pending(session="W6")
        self.userbot.create_error = RetryLater(500)
        await self.service._upload_one(str(path))
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.PENDING, 0))
        self.assertGreater(record.next_attempt_at, time.time() + 400)

    # --- D6 ---------------------------------------------------------------------------------------
    async def test_a_room_whose_topic_is_unavailable_costs_one_listing_not_one_per_file(self) -> None:
        self.service.settings = UploadSettings(
            chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000, auto_create_topics=False
        )
        self.set_timing(topic_retry_seconds=0.3)
        first, second = self.pending(session="W7"), self.pending(session="W8")
        await self.service._upload_one(str(first))
        await self.service._upload_one(str(second))
        self.assertEqual(self.userbot.list_calls, 1, "the second file did not ask Telegram again")
        for path in (first, second):
            self.assertEqual((self.journal.get(path).state, self.journal.get(path).attempts), (states.PENDING, 0))
            self.assertIn("создание тем выключено", self.journal.get(path).last_error)
        self.service.settings = UploadSettings(chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000)
        await self.service._upload_one(str(second))  # the settings changed: no waiting for the block to run out
        self.assertEqual(self.journal.get(second).state, states.UPLOADED)
        self.service.settings = UploadSettings(
            chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000, auto_create_topics=False
        )
        one, two = self.pending(folder="Alpha demo02", session="WA"), self.pending(folder="Alpha demo02", session="WB")
        await self.service._upload_one(str(one))
        calls = self.userbot.list_calls
        await self.service._upload_one(str(two))
        self.assertEqual(self.userbot.list_calls, calls)
        await asyncio.sleep(0.4)  # the block runs out
        await self.service._upload_one(str(two))
        self.assertEqual(self.userbot.list_calls, calls + 1, "asked again after topic_retry_seconds")

    # --- D7 ---------------------------------------------------------------------------------------
    async def test_a_network_timeout_while_uploading_is_one_warning_line_not_an_unexpected_failure(self) -> None:
        path = self.pending(session="X7")
        self.userbot.next_error = asyncio.TimeoutError()
        with self.assertLogs("live_recorder", "WARNING") as logs:
            await self.run_worker(path)
        self.assertEqual([record.levelname for record in logs.records], ["WARNING"])
        self.assertIsNone(logs.records[0].exc_info, "no traceback")
        self.assertNotIn("Unexpected", logs.output[0])
        record = self.journal.get(path)
        self.assertEqual((record.state, record.attempts), (states.FAILED, 1), "the attempt is counted all the same")

    async def test_a_bug_while_uploading_is_still_logged_with_its_traceback(self) -> None:
        path = self.pending(session="X8")
        self.userbot.next_error = KeyError("bug")
        with self.assertLogs("live_recorder", "ERROR") as logs:
            await self.run_worker(path)
        self.assertIn("Unexpected failure", logs.output[0])
        self.assertIsNotNone(logs.records[0].exc_info)

    # --- D8 ---------------------------------------------------------------------------------------
    async def test_the_journal_has_its_indexes_whatever_version_of_the_program_made_it(self) -> None:
        wanted = {"idx_files_state", "idx_files_room", "idx_files_local"}

        def indexes(journal: UploadJournal) -> set[str]:
            return {row[0] for row in journal._db.execute("SELECT name FROM sqlite_master WHERE type='index'")}

        self.assertTrue(wanted <= indexes(self.journal))
        self.journal._db.execute("DROP INDEX idx_files_room")  # a journal made before the index existed
        self.journal._db.execute("DROP INDEX idx_files_local")
        self.journal._db.commit()
        self.journal.close()
        reopened = UploadJournal(self.paths.journal_file)
        try:
            self.assertTrue(wanted <= indexes(reopened))
            self.assertEqual(reopened._db.execute("PRAGMA user_version").fetchone()[0], states.SCHEMA_VERSION)
        finally:
            reopened.close()
        self.journal = UploadJournal(self.paths.journal_file)  # for the teardown

    async def test_a_part_that_is_cut_off_is_written_to_the_journal_once(self) -> None:
        stale = self.part("Bravo demo03", "S9", 1, valid=False)
        h.age(stale, 20 * 60)
        before = self.journal._db.total_changes
        self.service.scanner.scan_once()
        self.assertEqual(self.journal._db.total_changes - before, 1)
        record = self.journal.get(stale)
        self.assertEqual(record.state, states.SKIPPED_INVALID)
        self.assertIn("moov", record.last_error)

    async def test_a_journal_that_cannot_be_read_for_the_last_recordings_says_so(self) -> None:
        broken = Path(self.tmp.name) / "not-a-journal.sqlite3"
        broken.write_bytes(b"this is not a database" * 100)
        with self.assertLogs("live_recorder", "WARNING"):
            self.assertEqual(UploadJournal.last_recorded(broken), {})

    # --- D9 ---------------------------------------------------------------------------------------
    @unittest.skipUnless(os.name == "nt", "the file system folds the case of names only on Windows")
    async def test_the_scanner_knows_a_file_by_the_name_the_file_system_gives_it_whatever_the_case(self) -> None:
        path = self.part("Bravo demo03", "K9", 1)
        known = str(path).upper()
        self.journal.add_file(known, "demo03", "Bravo demo03", 10, 1.0, states.UPLOADED, "bg:known")
        self.scan_twice()
        self.assertEqual(self.journal.known_paths(), {known}, "the same file was not registered a second time")

    # --- the pauses of the service are the timing's -----------------------------------------------
    async def test_the_shutdown_reads_its_pauses_from_the_timing(self) -> None:
        self.set_timing(shutdown_poll_seconds=0.01, shutdown_settle_seconds=0.2, shutdown_settle_poll_seconds=0.01)
        self.service._wait_seconds = 5.0
        self.service._uploads["x"] = up.UploadHandle("x.mp4", 10)
        asyncio.get_running_loop().call_later(0.05, self.service._uploads.pop, "x")
        started = time.monotonic()
        await self.service._shutdown()
        self.assertLess(time.monotonic() - started, 1.0)


class CredentialsMessagesTests(unittest.TestCase):
    """What the owner reads about the Telegram credentials is in Russian."""

    def test_the_reasons_for_missing_credentials_are_russian(self) -> None:
        from live_recorder.delivery.telegram_credentials import load_userbot_access

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            paths = h.paths(base)
            (base / "loop.json").write_text(json.dumps({"telegram": {"credentials_config_path": "loop.json"}}), encoding="utf-8")
            (base / "list.json").write_text("[1]", encoding="utf-8")
            cases = {
                "loop.json": "credentials_config_path ссылается на файл по кругу: ",
                "list.json": "Файл настроек должен содержать объект JSON: ",
            }
            for name, start in cases.items():
                settings = UploadSettings(enabled=True, chat_id=CHAT, telegram={"credentials_config_path": name})
                access = load_userbot_access(settings, paths)
                self.assertIsNone(access.user_settings)
                self.assertTrue(access.note.startswith(start), access.note)
            (base / "inner.json").write_text(json.dumps({"telegram": 5}), encoding="utf-8")
            access = load_userbot_access(UploadSettings(enabled=True, chat_id=CHAT, telegram={"credentials_config_path": "inner.json"}), paths)
            self.assertTrue(access.note.startswith("Настройки Telegram должны быть объектом JSON: "), access.note)


class ServiceLifecycleTests(unittest.TestCase):
    def test_the_userbot_gets_its_user_settings_chat_and_parallel_parts_through_the_factory(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        made: list[h.FakeUserbot] = []
        marker = object()

        def factory(user_settings, chat_id, parallel_parts):
            made.append(h.FakeUserbot(user_settings, chat_id, parallel_parts))
            return made[-1]

        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True, parallel_parts=3), RoomStore(base / "rooms.json"), h.paths(base),
            RecordingRegistry(), userbot_access=UserbotAccess(marker), userbot_factory=factory,  # type: ignore[arg-type]
        )
        service.start()
        try:
            self.assertTrue(h.wait_until(lambda: bool(made) and made[0].started, 10))
            self.assertEqual(made[0].parallel_parts, 3)
        finally:
            self.assertTrue(service.stop(0, 10))
            tmp.cleanup()

    def test_the_emit_given_to_the_service_is_the_one_of_its_notices(self) -> None:
        events: list[tuple[str, str]] = []
        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True), RoomStore(Path(tempfile.mkdtemp()) / "rooms.json"), h.paths(),
            RecordingRegistry(), emit=lambda room, text: events.append((room, text)),
        )
        service.notices.emit("Telegram", "раз")
        service.notices.throttled("k", "Telegram", "два")
        service.notices.throttled("k", "Telegram", "два")
        self.assertEqual(events, [("Telegram", "раз"), ("Telegram", "два")])

    def test_the_titles_of_the_tango_topics_are_synced_once_when_telegram_is_connected(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        paths = h.paths(base)
        store = RoomStore(base / "rooms.json")
        old = Room("tango-DemoAccount01XXXXXXXXX", "Storm Tiger", site="tango", handle="stormtiger")
        store.add(old)
        store.add(Room("demo03", "Bravo"))
        journal = UploadJournal(paths.journal_file)
        journal.set_topic(old.key, CHAT, 31)
        journal.set_topic("demo03", CHAT, 32)
        journal.close()
        made: list[h.FakeUserbot] = []

        def factory(user_settings, chat_id, parallel_parts):
            bot = h.FakeUserbot(user_settings, chat_id, parallel_parts)
            bot.topics.update({old.folder_name.casefold(): 31, "bravo demo03": 32})
            bot.titles.update({31: old.folder_name, 32: "Bravo demo03"})
            made.append(bot)
            return bot

        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True), store, paths, RecordingRegistry(), userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            userbot_factory=factory,
        )
        service.start()
        try:
            self.assertTrue(h.wait_until(lambda: bool(made) and bool(made[0].renamed), 10))
            time.sleep(1.5)  # the pump, the reconciler and the scanner keep running: nothing renames again
            self.assertEqual(made[0].renamed, [(31, "stormtiger tango")])
            self.assertEqual(made[0].list_calls, 1)
            self.assertEqual(made[0].titles[32], "Bravo demo03")
        finally:
            self.assertTrue(service.stop(0, 10))
            tmp.cleanup()

    def test_the_titles_are_not_synced_while_telegram_is_not_connected_but_the_service_stops(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        store = RoomStore(base / "rooms.json")
        room = Room("tango-DemoAccount01XXXXXXXXX", "Storm Tiger", site="tango", handle="stormtiger")
        store.add(room)
        paths = h.paths(base)
        journal = UploadJournal(paths.journal_file)
        journal.set_topic(room.key, CHAT, 31)
        journal.close()
        made: list[h.FakeUserbot] = []

        def factory(user_settings, chat_id, parallel_parts):
            bot = h.FakeUserbot(user_settings, chat_id, parallel_parts)
            bot.state = "offline"
            bot.topics[room.folder_name.casefold()] = 31
            made.append(bot)
            return bot

        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True), store, paths, RecordingRegistry(), userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            timing=UploadTiming(title_sync_ready_seconds=0.1), userbot_factory=factory,
        )
        service.start()
        try:
            self.assertTrue(h.wait_until(lambda: bool(made) and made[0].started, 10))
            time.sleep(0.5)
            self.assertEqual((made[0].renamed, made[0].list_calls), ([], 0))
        finally:
            self.assertTrue(service.stop(0, 10))
            tmp.cleanup()

    def test_stop_right_after_start_is_not_lost(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        paths = h.paths(base)
        store = RoomStore(base / "rooms.json")
        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True), store, paths, RecordingRegistry(), userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            userbot_factory=h.FakeUserbot,
        )
        service.start()
        started = time.monotonic()
        self.assertTrue(service.stop(0, 10))
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(service.view().state, "stopped")
        tmp.cleanup()

    def test_threaded_service_deletes_delivered_files_and_leftovers(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        paths = h.paths(base)
        import shutil

        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        store = RoomStore(base / "rooms.json")
        store.add(Room("demo03", "Bravo"))
        # a file delivered earlier (journal says so) that is still on disk
        left = h.RECORDINGS / "Bravo demo03" / "Old" / "Old-part001.mp4"
        left.parent.mkdir(parents=True)
        left.write_bytes(VIDEO.read_bytes())
        h.age(left, 400)
        journal = UploadJournal(paths.journal_file)
        journal.set_meta("since", str(time.time() - 3600))
        journal.add_file(left, "demo03", "Bravo demo03", left.stat().st_size, left.stat().st_mtime, states.PENDING, "bg:old")
        journal.begin_upload(left)
        journal.mark_uploaded(left, CHAT, 5, 42)
        journal.close()
        fresh = h.RECORDINGS / "Bravo demo03" / "New" / "New-part001.mp4"
        fresh.parent.mkdir(parents=True)
        fresh.write_bytes(VIDEO.read_bytes())
        h.age(fresh, 300)
        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000, delete_after_upload=True),
            store, paths, RecordingRegistry(), userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            timing=UploadTiming(scan_interval_seconds=0.3, clean_start_delay_seconds=0.2), userbot_factory=h.FakeUserbot,
        )
        service.start()
        try:
            self.assertTrue(h.wait_until(lambda: not left.exists() and not fresh.exists(), 25), (left.exists(), fresh.exists()))
            self.assertTrue(h.wait_until(lambda: service.view().deleted == 2, 10), service.view())
            view = service.view()
            self.assertTrue(view.delete_mode)
            self.assertEqual(view.uploaded, 2)
        finally:
            self.assertTrue(service.stop(0, 10))
        self.assertTrue((h.RECORDINGS / "Bravo demo03").exists())
        tmp.cleanup()

    def test_failure_during_start_up_is_visible_not_a_forever_starting(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        paths = h.paths(base)
        paths.journal_file.mkdir(parents=True)  # a directory, not a database file
        store = RoomStore(base / "rooms.json")
        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True), store, paths, RecordingRegistry(), userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            userbot_factory=h.FakeUserbot,
        )
        service.start()
        self.assertTrue(h.wait_until(lambda: service.view().state == "error", 10), service.view())
        self.assertIn("отправка остановлена", service.view().note)
        self.assertTrue(service.stop(0, 5))
        tmp.cleanup()

    def test_threaded_service_uploads_and_stops_cleanly(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        paths = h.paths(base)
        import shutil

        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        store = RoomStore(base / "rooms.json")
        store.add(Room("demo03", "Bravo"))
        events: list = []
        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000), store, paths, RecordingRegistry(),
            emit=lambda room, text: events.append((room, text)), userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            timing=UploadTiming(scan_interval_seconds=0.3), userbot_factory=h.FakeUserbot,
        )
        self.assertEqual(service.view().state, "starting")
        path = h.RECORDINGS / "Bravo demo03" / "S" / "S-part001.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(VIDEO.read_bytes())
        h.age(path, 300)
        service.start()
        try:
            self.assertTrue(h.wait_until(lambda: service.view().uploaded == 1, 20), service.view())
            view = service.view()
            self.assertEqual((view.state, view.account, view.group), ("ready", "Test User (@tester)", "Recordings"))
            self.assertEqual(view.pending + view.uploading, 0)
        finally:
            started = time.monotonic()
            self.assertTrue(service.stop(0, 10))
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(service.view().state, "stopped")
        self.assertTrue(service._journal is not None)
        tmp.cleanup()

    def test_an_interrupted_delivery_is_recovered_when_the_service_starts(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        paths = h.paths(base)
        import shutil

        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        store = RoomStore(base / "rooms.json")
        store.add(Room("demo03", "Bravo"))
        path = h.RECORDINGS / "Bravo demo03" / "R" / "R-part001.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(VIDEO.read_bytes())
        h.age(path, 300)
        journal = UploadJournal(paths.journal_file)  # the previous run died while this file was going up
        journal.set_meta("since", str(time.time() - 3600))
        journal.add_file(path, "demo03", "Bravo demo03", path.stat().st_size, path.stat().st_mtime, states.PENDING, "bg:r")
        journal.begin_upload(path)
        journal.close()
        service = up.UploadService(
            UploadSettings(chat_id=CHAT, enabled=True, min_duration_seconds=1, min_file_bytes=1000), store, paths, RecordingRegistry(),
            userbot_access=UserbotAccess(object()),  # type: ignore[arg-type]
            timing=UploadTiming(scan_interval_seconds=0.3), userbot_factory=h.FakeUserbot,
        )
        service.start()
        try:
            self.assertTrue(h.wait_until(lambda: service.view().uploaded == 1, 20), service.view())
        finally:
            self.assertTrue(service.stop(0, 10))
        tmp.cleanup()

    def test_disabled_and_unconfigured_never_start_a_thread(self) -> None:
        store = RoomStore(Path(tempfile.mkdtemp()) / "rooms.json")
        off = up.UploadService(UploadSettings(enabled=False, note="выключено"), store, h.paths(), RecordingRegistry())
        off.start()
        self.assertEqual((off.view().state, off._thread), ("disabled", None))
        nocreds = up.UploadService(UploadSettings(chat_id=CHAT, enabled=True), store, h.paths(), RecordingRegistry(), userbot_access=UserbotAccess(None, "нет api_id"))
        nocreds.start()
        self.assertEqual((nocreds.view().state, nocreds.view().note), ("not_configured", "нет api_id"))
        self.assertTrue(off.stop() and nocreds.stop())

    def test_settings_file_parsing(self) -> None:
        base = Path(tempfile.mkdtemp())
        self.assertFalse(AppSettings.load(base / "none.json").uploads.enabled)
        (base / "c.json").write_text('{"telegram": {"chat_id": -100123, "workers": 2, "min_file_mb": 1}}', encoding="utf-8")
        loaded = AppSettings.load(base / "c.json").uploads
        self.assertEqual((loaded.enabled, loaded.chat_id, loaded.workers, loaded.min_file_bytes), (True, -100123, 2, 1024 * 1024))
        (base / "bad.json").write_text('{"telegram": {"chat_id": -1001, "workers": 99}}', encoding="utf-8")
        bad = AppSettings.load(base / "bad.json").uploads
        self.assertFalse(bad.enabled)
        self.assertIn("workers", bad.note)
        (base / "broken.json").write_text("{nope", encoding="utf-8")
        self.assertFalse(AppSettings.load(base / "broken.json").uploads.enabled)


if __name__ == "__main__":
    unittest.main(verbosity=2)
