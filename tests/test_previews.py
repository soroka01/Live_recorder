"""Previews of the rooms and the order of the list: the tail of a stream, the activity record, the clips and pictures cut
from a stream, the routes that serve them, and the order the backend gives the rooms in."""
from __future__ import annotations

import dataclasses
import http.client
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

OLD = Path(__file__).resolve().parent
sys.path.insert(0, str(OLD))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder.core.settings import AppSettings, WebSettings  # noqa: E402

from live_recorder import activity as activity_module, snapshots as snapshots_module  # noqa: E402
from live_recorder.activity import Activity, display_key  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.snapshots import GALLERY_SIZE, SnapshotService  # noqa: E402
from live_recorder.streaming.monitor import (  # noqa: E402
    STATUS_CHECKING, STATUS_FINISHED, STATUS_NO_STREAM, STATUS_OFFLINE, STATUS_RECORDING, Monitor, status_msg,
)
from live_recorder.core.registry import RecordingRegistry  # noqa: E402
from live_recorder.delivery.journal import UploadJournal  # noqa: E402
from live_recorder.streaming.recorder import StreamRecorder  # noqa: E402
from live_recorder.streaming.tails import PACKET, TAIL_BYTES, StreamTails, Tail  # noqa: E402
from live_recorder.web.console import WebConsole  # noqa: E402
from live_recorder.web.security import byte_range  # noqa: E402

logging.getLogger("live_recorder").addHandler(logging.NullHandler())  # warnings of the cases below are not for the console
STREAM = h.WORK / "portrait.ts"


def make_stream(seconds: int = 24) -> bytes:
    """A stream like BIGO's: 540x960, 24 fps, about 1 Mbit/s, a key frame every two seconds, AAC sound."""
    if not STREAM.exists() or STREAM.stat().st_size < 1_000_000:
        subprocess.run(
            [
                h.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"testsrc2=size=540x960:rate=24:duration={seconds}",
                "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                "-c:v", "libx264", "-preset", "veryfast", "-b:v", "1000k", "-g", "48", "-keyint_min", "48", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "96k", "-f", "mpegts", str(STREAM),
            ],
            check=True,
        )
    return STREAM.read_bytes()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def probe(path: Path) -> str:
    return subprocess.run([h.ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace").stderr


class TailTests(unittest.TestCase):
    def test_keeps_the_end_and_cuts_at_a_packet(self) -> None:
        tail = Tail(limit=10 * PACKET)
        packet = b"\x47" + bytes(range(1, PACKET))
        for _ in range(30):
            tail.feed(packet)
        self.assertLessEqual(tail.size, 10 * PACKET + PACKET)
        self.assertGreaterEqual(tail.size, 10 * PACKET)
        snapshot = tail.snapshot()
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot.data) % PACKET, 0)
        self.assertTrue(snapshot.data.startswith(b"\x47"))

    def test_a_tail_that_starts_in_the_middle_of_a_packet_is_realigned(self) -> None:
        data = (b"\x47" + b"a" * (PACKET - 1)) * 12
        tail = Tail(limit=10**6)
        tail.feed(data[77:])
        snapshot = tail.snapshot()
        self.assertEqual(snapshot.data, data[PACKET:], "the cut packet is dropped, the rest starts at a packet")

    def test_garbage_gives_no_snapshot_and_empty_gives_none(self) -> None:
        tail = Tail(limit=10**6)
        self.assertIsNone(tail.snapshot())
        tail.feed(b"x" * 2000)
        self.assertIsNone(tail.snapshot())

    def test_a_new_session_replaces_the_old_one_and_the_old_writer_is_harmless(self) -> None:
        registry = StreamTails(limit=10**6)
        first = registry.begin("room")
        first.feed(b"\x47" + b"1" * (PACKET - 1))
        second = registry.begin("room")
        first.feed(b"\x47" + b"late" * 47)  # the closing session of the same room writes after the next one began
        self.assertIs(registry.get("room"), second)
        self.assertEqual(second.size, 0, "nothing of the old session got into the new tail")
        registry.end("room", first)  # the old one ending must not remove the new one
        self.assertIs(registry.get("room"), second)
        registry.end("room", second)
        self.assertIsNone(registry.get("room"))
        self.assertEqual(registry.keys(), [])

    def test_the_pump_is_never_held_up_by_a_reader(self) -> None:
        tail = Tail(limit=4_000_000)
        chunk = (b"\x47" + b"z" * (PACKET - 1)) * 1000
        stop = threading.Event()
        counts = {"snaps": 0}

        def reader() -> None:
            while not stop.is_set():
                tail.snapshot()
                counts["snaps"] += 1

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        started = time.monotonic()
        for _ in range(400):  # 75 MB through a 4 MB tail
            tail.feed(chunk)
        elapsed = time.monotonic() - started
        stop.set()
        thread.join(5)
        self.assertLess(elapsed, 5.0)
        self.assertLessEqual(tail.size, 4_000_000 + len(chunk))


class TailSwitchTests(unittest.TestCase):
    def test_a_limit_of_zero_keeps_nothing_and_it_can_be_switched_on_again(self) -> None:
        registry = StreamTails(limit=0)
        tail = registry.begin("room")
        tail.feed(b"\x47" + b"1" * (PACKET - 1))
        self.assertEqual(tail.size, 0)
        self.assertIsNone(tail.snapshot())
        registry.limit = 10**6
        later = registry.begin("room")
        for _ in range(4):
            later.feed(b"\x47" + b"1" * (PACKET - 1))
        self.assertEqual(later.size, 4 * PACKET)

    def test_without_the_site_the_streams_are_not_kept_and_with_it_they_are(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            store = RoomStore(Path(tmp.name) / "rooms.json")
            paths = h.paths(Path(tmp.name))
            without = h.application(store, paths, web=WebSettings(enabled=False))
            self.assertIsNone(without.snapshots)
            self.assertEqual(without.tails.limit, 0)
            with_site = h.application(store, paths, web=WebSettings(preview_clip_seconds=5, preview_refresh_minutes=2))
            service = with_site.snapshots
            self.assertEqual(with_site.tails.limit, TAIL_BYTES)
            self.assertEqual((service.clip_seconds, service.refresh_seconds), (5, 120))
        finally:
            tmp.cleanup()


class OrderTests(unittest.TestCase):
    def test_display_key_groups(self) -> None:
        rows = [
            ("offline", None, 1000.0, "Old"),
            ("recording", 500.0, 9000.0, "Short"),
            ("offline", None, 8000.0, "Recent"),
            ("recording", 100.0, 9000.0, "Long"),
            ("nostream", 400.0, 9000.0, "Hidden"),
            ("off", None, None, "Never"),
            ("closing", 300.0, 9000.0, "Closing"),
            ("error", None, 7000.0, "Broken"),
        ]
        ordered = [row[3] for row in sorted(rows, key=lambda row: display_key(*row))]
        self.assertEqual(ordered, ["Long", "Closing", "Short", "Hidden", "Recent", "Broken", "Old", "Never"])

    def test_ties_go_by_name_in_every_group(self) -> None:
        rows = [("recording", 5.0, 5.0, "b"), ("recording", 5.0, 5.0, "A"), ("offline", None, 3.0, "z"), ("offline", None, 3.0, "Y")]
        self.assertEqual([r[3] for r in sorted(rows, key=lambda row: display_key(*row))], ["A", "b", "Y", "z"])

    def test_a_dropped_stream_keeps_the_place_but_a_room_that_ended_does_not(self) -> None:
        rows = [
            ("recording", 100.0, 9000.0, "Long"),
            ("finished", 300.0, 9000.0, "Dropped"),  # on air a moment ago: picked up again within seconds
            ("checking", 200.0, 9000.0, "Rechecked"),
            ("finished", None, 8000.0, "Ended"),  # not on air for a while: live_since is None
            ("recording", 400.0, 9000.0, "Short"),
            ("offline", None, 9500.0, "Gone"),
        ]
        ordered = [row[3] for row in sorted(rows, key=lambda row: display_key(*row))]
        self.assertEqual(ordered, ["Long", "Rechecked", "Dropped", "Short", "Gone", "Ended"])

    def test_a_recording_without_a_known_start_is_last_among_recordings(self) -> None:
        rows = [("recording", None, None, "a"), ("recording", 10.0, 10.0, "b")]
        self.assertEqual([r[3] for r in sorted(rows, key=lambda row: display_key(*row))], ["b", "a"])


class ActivityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = h.paths(Path(self.tmp.name))
        self.paths.data_dir.mkdir()
        self.path = self.paths.activity_file
        self.now = [10_000.0]
        self.activity = Activity(self.paths, clock=lambda: self.now[0])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_break_shorter_than_the_gap_is_the_same_broadcast(self) -> None:
        self.activity.note_live("a")
        self.now[0] += 60
        self.activity.note_live("a")
        self.now[0] += 100  # a drop of the stream, a recheck five seconds later and a new recording
        self.activity.note_live("a")
        self.assertEqual(self.activity.live_since("a"), 10_000.0)
        self.assertEqual(self.activity.last_live("a"), 10_160.0)

    def test_a_longer_break_starts_a_new_broadcast(self) -> None:
        self.activity.note_live("a")
        self.now[0] += activity_module.GAP_SECONDS + 1
        self.assertIsNone(self.activity.live_since("a"), "not on air any more")
        self.activity.note_live("a")
        self.assertEqual(self.activity.live_since("a"), self.now[0])

    def test_an_unknown_room_has_nothing(self) -> None:
        self.assertIsNone(self.activity.last_live("zzz"))
        self.assertIsNone(self.activity.live_since("zzz"))

    def test_the_clock_set_back_does_not_break_the_record(self) -> None:
        self.activity.note_live("a")
        self.now[0] -= 5000
        self.activity.note_live("a")
        self.assertEqual(self.activity.last_live("a"), 10_000.0, "the later moment is kept")
        self.assertEqual(self.activity.live_since("a"), 10_000.0)

    def test_it_survives_a_restart_and_the_broadcast_goes_on(self) -> None:
        self.activity.note_live("a")
        for _ in range(60):  # an hour of recording: the heartbeat of the recording every minute is enough
            self.now[0] += 60
            self.activity.note_live("a")
        self.activity.note_live("b")
        self.activity.flush()
        self.now[0] += 20  # the program was restarted by restart.bat
        again = Activity(self.paths, clock=lambda: self.now[0])
        self.assertEqual(again.last_live("a"), 13_600.0)
        again.note_live("a")
        self.assertEqual(again.live_since("a"), 10_000.0, "an hour on air is still an hour after the restart")
        self.assertEqual(again.live_since("b"), 13_600.0)

    def test_nothing_is_written_when_nothing_changed_and_a_failed_write_is_retried(self) -> None:
        self.activity.flush()
        self.assertFalse(self.path.exists())
        self.activity.note_live("a")
        blocker = self.path.with_suffix(".json.tmp")
        blocker.mkdir()  # the temp file cannot be written
        self.activity.flush()
        self.assertFalse(self.path.exists())
        blocker.rmdir()
        self.activity.flush()
        self.assertTrue(self.path.exists(), "the next flush writes it")

    def test_a_damaged_file_is_ignored(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        again = Activity(self.paths, clock=lambda: self.now[0])
        self.assertIsNone(again.last_live("a"))
        again.note_live("a")
        self.assertEqual(again.last_live("a"), 10_000.0)

    def test_two_flushes_never_leave_the_older_state_in_the_file(self) -> None:
        arrived, gate = threading.Event(), threading.Event()
        inner = self.activity._write_lock

        class Gated:
            """The first flusher (named "old") is held at the write lock until the other one has finished."""

            def __enter__(self):
                if threading.current_thread().name == "old":
                    arrived.set()
                    gate.wait(10)
                return inner.__enter__()

            def __exit__(self, *args):
                return inner.__exit__(*args)

        self.activity._write_lock = Gated()  # type: ignore[assignment]
        self.activity.note_live("a")
        old = threading.Thread(target=self.activity.flush, name="old")
        old.start()
        try:
            self.assertTrue(arrived.wait(5))
            self.now[0] += 500
            self.activity.note_live("b")  # newer state, flushed by someone else while the first flush is on its way
            self.activity.flush()
        finally:
            gate.set()
            old.join(10)
        written = json.loads(self.path.read_text(encoding="utf-8"))["rooms"]
        self.assertEqual(sorted(written), ["a", "b"], "the newest state is the one on disk")

    def test_seed_from_the_journal_and_the_folder_only_for_rooms_without_an_entry(self) -> None:
        journal = self.paths.journal_file
        db = sqlite3.connect(journal)
        db.execute("CREATE TABLE files (path TEXT PRIMARY KEY, room_key TEXT NOT NULL, mtime REAL NOT NULL)")
        db.executemany("INSERT INTO files VALUES (?,?,?)", [("1", "inj", 500.0), ("2", "inj", 900.0), ("3", "other", 100.0)])
        db.commit()
        db.close()
        folder_room = Room("FOLD123", "Folder")
        self.paths.room_dir(folder_room).mkdir(parents=True, exist_ok=True)
        clip = self.paths.room_dir(folder_room) / "x.mp4"
        clip.write_bytes(b"0")
        os.utime(clip, (700.0, 700.0))
        activity = Activity(self.paths, clock=lambda: self.now[0])
        activity.note_live("known")
        rooms = [Room("inj", "A"), Room("FOLD123", "Folder"), Room("known", "K"), Room("nothing", "N")]
        activity.seed(rooms)
        self.assertEqual(activity.last_live("inj"), 900.0)
        self.assertEqual(activity.last_live("fold123"), 700.0)
        self.assertEqual(activity.last_live("known"), 10_000.0, "an entry that exists is not overwritten")
        self.assertIsNone(activity.last_live("nothing"))
        self.assertIsNone(activity.live_since("inj"), "a seeded room is not on air")

    def test_every_room_is_looked_up_once_and_a_room_that_comes_later_is_looked_up_when_it_comes(self) -> None:
        looked: list[int] = []
        original = UploadJournal.last_recorded
        UploadJournal.last_recorded = lambda path: looked.append(1) or {}  # type: ignore[assignment,method-assign]
        try:
            activity = Activity(self.paths, clock=lambda: self.now[0])
            first = Room("first1", "First")
            activity.seed([first])
            activity.seed([first])  # nothing is known about it and asking again would not change that
            self.assertEqual(len(looked), 1)
            later = Room("later1", "Later")
            self.paths.room_dir(later).mkdir(parents=True, exist_ok=True)
            part = self.paths.room_dir(later) / "p.mp4"
            part.write_bytes(b"0")
            os.utime(part, (4242.0, 4242.0))
            activity.seed([first, later])
            self.assertEqual(len(looked), 2)
            self.assertEqual(activity.last_live("later1"), 4242.0)
            self.assertIsNone(activity.last_live("first1"))
        finally:
            UploadJournal.last_recorded = original  # type: ignore[method-assign]

    def test_the_live_journal_can_be_read_while_the_uploader_has_it_open(self) -> None:
        path = Path(self.tmp.name) / "live.sqlite3"
        journal = UploadJournal(path)  # WAL mode, kept open the way the uploader keeps it
        try:
            journal.add_file("C:/rec/a.mp4", "inj", "Inj", 10, 777.0, "pending", "m")
            self.assertEqual(UploadJournal.last_recorded(path), {"inj": 777.0})
        finally:
            journal.close()

    def test_a_missing_or_foreign_journal_gives_nothing(self) -> None:
        self.assertEqual(UploadJournal.last_recorded(Path(self.tmp.name) / "none.sqlite3"), {})
        other = Path(self.tmp.name) / "other.sqlite3"
        sqlite3.connect(other).close()
        self.assertEqual(UploadJournal.last_recorded(other), {})


class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stream = make_stream()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "previews"
        self.tails = StreamTails()
        self.keys = ["demo03", "demo02"]
        self.service = SnapshotService(self.dir, self.tails, lambda: list(self.keys), clip_seconds=4, refresh_seconds=60)
        self.tail = self.tails.begin("demo03")
        self.tail.feed(self.stream[7:])  # the tail of a stream starts anywhere

    def tearDown(self) -> None:
        self.service.stop()
        self.tmp.cleanup()

    def test_a_room_on_air_gets_a_clip_a_still_and_gallery_frames(self) -> None:
        self.service._scan()
        self.service.touch()
        self.service._round()
        snap = self.service.view("demo03")
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.still)
        self.assertIsNotNone(snap.clip)
        self.assertGreaterEqual(snap.frames, snapshots_module.GALLERY_START)
        self.assertGreater(snap.frames_ts, 0)
        clip = self.service.clip_path("demo03", snap.clip)
        self.assertTrue(clip.is_file())
        info = probe(clip)
        self.assertIn("270x480", info, "a portrait stream gives a portrait clip")
        self.assertIn("h264", info)
        self.assertNotIn("Audio", info, "the clip is silent")
        for slot in range(snap.frames):
            self.assertGreater(self.service.frame_path("demo03", slot).stat().st_size, snapshots_module.MIN_FRAME_BYTES)
        self.assertGreater(self.service.still_path("demo03").stat().st_size, 1000)
        self.assertIsNone(self.service.view("demo02"), "a room that is not recorded has nothing")
        self.assertFalse((self.dir / "work" / "r_demo03.ts").exists(), "the working copy is removed")

    def test_without_a_page_looking_only_pictures_are_made(self) -> None:
        self.service._scan()
        self.service._round()  # nobody touched the service
        snap = self.service.view("demo03")
        self.assertIsNotNone(snap.still)
        self.assertIsNone(snap.clip)
        self.assertGreaterEqual(snap.frames, 1)

    def test_clips_off_means_pictures_only(self) -> None:
        self.service.clip_seconds = 0
        self.service._scan()
        self.service.touch()
        self.service._round()
        self.assertIsNone(self.service.view("demo03").clip)

    def test_a_short_tail_waits_and_nothing_is_made_before_there_is_enough(self) -> None:
        short = self.tails.begin("demo02")
        short.feed(self.stream[: PACKET * 100])
        self.service._scan()
        self.service._round()
        self.assertIsNone(self.service.view("demo02").still if self.service.view("demo02") else None)

    def test_the_next_round_leaves_a_fresh_room_alone_and_renews_a_stale_one(self) -> None:
        self.service._scan()
        self.service.touch()
        self.service._round()
        first = self.service.view("demo03")
        self.service._round()
        again = self.service.view("demo03")
        self.assertEqual((first.clip, first.frames_ts), (again.clip, again.frames_ts), "not due yet")
        with self.service._lock:
            self.service._index["demo03"].clip_at -= 120
            self.service._index["demo03"].still_at -= 120
        time.sleep(0.01)
        self.service._round()
        renewed = self.service.view("demo03")
        self.assertGreater(renewed.clip, first.clip)
        self.assertLessEqual(len([n for n in os.listdir(self.dir / "r_demo03") if n.startswith("clip-")]), snapshots_module.KEPT_CLIPS)

    def test_the_gallery_fills_up_and_then_replaces_a_random_slot(self) -> None:
        self.service._scan()
        for _ in range(GALLERY_SIZE + 3):
            self.service._round()
            with self.service._lock:
                self.service._index["demo03"].still_at -= 600
        snap = self.service.view("demo03")
        self.assertEqual(snap.frames, GALLERY_SIZE)
        self.assertEqual(sorted(int(n[:-4]) for n in os.listdir(self.dir / "r_demo03") if n[:-4].isdigit()), list(range(GALLERY_SIZE)))

    def test_what_a_previous_run_left_is_found_again_and_clutter_is_removed(self) -> None:
        self.service._scan()
        self.service.touch()
        self.service._round()
        before = self.service.view("demo03")
        (self.dir / "r_demo03" / "clip-1.tmp.mp4").write_bytes(b"x")
        (self.dir / "r_demo03.tmp.jpg").write_bytes(b"x")
        (self.dir / "work").mkdir(exist_ok=True)
        (self.dir / "work" / "stale.ts").write_bytes(b"x")
        fresh = SnapshotService(self.dir, StreamTails(), lambda: list(self.keys), clip_seconds=4, refresh_seconds=60)
        fresh._scan()
        after = fresh.view("demo03")
        self.assertEqual((after.clip, after.frames), (before.clip, before.frames))
        self.assertAlmostEqual(after.frames_ts, before.frames_ts, delta=2000)
        self.assertAlmostEqual(after.still, before.still, places=2)
        self.assertFalse((self.dir / "r_demo03" / "clip-1.tmp.mp4").exists())
        self.assertFalse((self.dir / "r_demo03.tmp.jpg").exists())
        self.assertFalse((self.dir / "work").exists())

    def test_the_clip_of_a_room_that_went_off_air_is_removed_after_a_while_the_pictures_stay(self) -> None:
        self.service._scan()
        self.service.touch()
        self.service._round()
        self.tails.end("demo03", self.tail)
        self.service._round()
        self.assertIsNotNone(self.service.view("demo03").clip, "a short break is not the end")
        with self.service._lock:
            self.service._index["demo03"].clip = int((time.time() - snapshots_module.KEEP_CLIP_AFTER_RECORDING_SECONDS - 5) * 1000)
        self.service._round()
        snap = self.service.view("demo03")
        self.assertIsNone(snap.clip)
        self.assertEqual([n for n in os.listdir(self.dir / "r_demo03") if n.startswith("clip-")], [])
        self.assertTrue(self.service.still_path("demo03").exists())
        self.assertGreaterEqual(snap.frames, 1)

    def test_forget_removes_everything_of_a_room(self) -> None:
        self.service._scan()
        self.service._round()
        self.assertTrue(self.service.still_path("demo03").exists())
        self.service.forget("demo03")
        self.assertIsNone(self.service.view("demo03"))
        self.assertFalse(self.service.still_path("demo03").exists())
        self.assertFalse((self.dir / "r_demo03").exists())

    def test_a_room_removed_while_its_job_runs_leaves_no_files(self) -> None:
        self.service._scan()
        real = self.service._ffmpeg_ok

        def removing(command: list[str]) -> bool:
            self.service.forget("demo03")  # the user removes the room in the middle of the job
            return real(command)

        self.service._ffmpeg_ok = removing  # type: ignore[method-assign]
        self.service._round()
        self.assertIsNone(self.service.view("demo03"))
        self.assertFalse(self.service.still_path("demo03").exists())
        self.assertFalse((self.dir / "r_demo03").exists())

    def test_pictures_of_rooms_that_are_not_in_the_list_are_removed_when_the_previous_run_is_scanned(self) -> None:
        self.service._scan()
        self.service._round()
        self.assertTrue(self.service.still_path("demo03").exists())
        (self.dir / "r_ghost").mkdir()
        (self.dir / "r_ghost" / "0.jpg").write_bytes(b"x")
        (self.dir / "r_ghost.jpg").write_bytes(b"x")
        (self.dir / "r_odd_name-0a1b2c3d").mkdir()
        (self.dir / "notes.txt").write_bytes(b"not ours")
        fresh = SnapshotService(self.dir, StreamTails(), lambda: list(self.keys), clip_seconds=4, refresh_seconds=60)
        fresh._scan()
        self.assertFalse((self.dir / "r_ghost").exists())
        self.assertFalse((self.dir / "r_ghost.jpg").exists())
        self.assertFalse((self.dir / "r_odd_name-0a1b2c3d").exists())
        self.assertTrue((self.dir / "notes.txt").exists(), "only the pictures of rooms are touched")
        self.assertTrue(fresh.still_path("demo03").exists() and (self.dir / "r_demo03").is_dir(), "the listed room keeps its pictures")
        self.assertIsNotNone(fresh.view("demo03"))

    def test_a_room_removed_between_the_listing_and_the_job_leaves_no_files(self) -> None:
        self.service._scan()
        real = self.service._make

        def removing(key: str, with_clip: bool) -> None:
            self.keys.remove(key)  # the user removed the room (and its pictures were forgotten) after the round had listed it
            real(key, with_clip)

        self.service._make = removing  # type: ignore[method-assign]
        self.service._round()
        self.assertIsNone(self.service.view("demo03"))
        self.assertFalse(self.service.still_path("demo03").exists())
        self.assertFalse((self.dir / "r_demo03").exists())

    def test_a_room_removed_while_the_folder_is_read_is_not_shown(self) -> None:
        self.service._scan()
        self.service._round()
        self.assertIsNotNone(self.service.view("demo03"))
        asked: list[int] = []

        def known() -> list[str]:  # the room is in the list when the scan starts and gone when it has read the room's folder
            asked.append(1)
            return ["demo03"] if len(asked) == 1 else []

        fresh = SnapshotService(self.dir, StreamTails(), known, clip_seconds=4, refresh_seconds=60)
        fresh._scan()
        self.assertIsNone(fresh.view("demo03"))

    def test_a_failed_job_is_not_retried_at_once(self) -> None:
        self.service._scan()
        self.service._ffmpeg_ok = lambda command: False  # type: ignore[method-assign]
        self.service._round()
        with self.service._lock:
            failed = self.service._index["demo03"].failed_at
        self.assertGreater(failed, 0)
        calls: list[int] = []
        self.service._ffmpeg_ok = lambda command: calls.append(1) or False  # type: ignore[method-assign]
        self.service._round()
        self.assertEqual(calls, [])

    def test_stop_kills_a_running_ffmpeg_within_seconds(self) -> None:
        self.service._scan()
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        original = subprocess.Popen

        def fake_popen(command, *args, **kwargs):
            return sleeper

        snapshots_module.subprocess.Popen = fake_popen  # type: ignore[assignment]
        try:
            thread = threading.Thread(target=self.service._round, daemon=True)
            thread.start()
            time.sleep(0.6)
            self.assertIsNone(sleeper.poll(), "the job is running")
            started = time.monotonic()
            self.service.stop()
            thread.join(10)
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertFalse(thread.is_alive())
            self.assertIsNotNone(sleeper.poll(), "the child process was killed")
        finally:
            snapshots_module.subprocess.Popen = original  # type: ignore[assignment]
            if sleeper.poll() is None:
                sleeper.kill()

    def test_a_service_that_was_stopped_starts_no_new_jobs(self) -> None:
        self.service._scan()
        self.service.stop()
        self.service._round()
        self.assertIsNone(self.service.view("demo03").still if self.service.view("demo03") else None)

    def test_names_never_collide_or_escape(self) -> None:
        self.assertEqual(snapshots_module._safe("con"), "r_con")
        a, b = snapshots_module._safe("abc."), snapshots_module._safe("abc")
        self.assertNotEqual(a, b)
        self.assertNotIn("/", snapshots_module._safe("../x"))
        self.assertNotIn("..", snapshots_module._safe("../x"))


class ShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stream = make_stream()

    def test_beginning_the_exit_does_not_wait_for_a_picture_that_is_being_cut(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        original = subprocess.Popen
        try:
            base = Path(tmp.name)
            paths = h.paths(base)
            store = RoomStore(base / "rooms.json")
            store.add(Room("demo03", "Bravo"))
            tails = StreamTails()
            tails.begin("demo03").feed(self.stream)
            service = SnapshotService(base / "previews", tails, lambda: ["demo03"], clip_seconds=4, refresh_seconds=60)
            service._scan()
            backend = h.application(store, paths).make_backend(request_exit=lambda kind: None, snapshots=service)
            snapshots_module.subprocess.Popen = lambda command, *args, **kwargs: sleeper  # type: ignore[assignment]
            job = threading.Thread(target=service._round, daemon=True)
            job.start()
            time.sleep(0.8)
            self.assertIsNone(sleeper.poll(), "a job is running")
            started = time.monotonic()
            backend.begin_shutdown()
            self.assertLess(time.monotonic() - started, 0.5, "the dashboard is not held up by it")
            job.join(10)
            self.assertFalse(job.is_alive())
            self.assertIsNotNone(sleeper.poll(), "the ffmpeg of the job was killed")
        finally:
            snapshots_module.subprocess.Popen = original  # type: ignore[assignment]
            if sleeper.poll() is None:
                sleeper.kill()
            tmp.cleanup()


class ByteRangeTests(unittest.TestCase):
    def test_forms(self) -> None:
        self.assertEqual(byte_range("bytes=0-9", 100), (0, 9))
        self.assertEqual(byte_range("bytes=90-", 100), (90, 99))
        self.assertEqual(byte_range("bytes=-10", 100), (90, 99))
        self.assertEqual(byte_range("bytes=50-5000", 100), (50, 99), "the end is clamped")
        self.assertEqual(byte_range("bytes=-500", 100), (0, 99), "a suffix longer than the body is the whole body")

    def test_no_usable_range_means_the_whole_body(self) -> None:
        for header in ("", "bytes=0-1,5-6", "items=0-1", "bytes=-", "bytes=a-b", "bytes=0-9 junk"):
            self.assertIsNone(byte_range(header, 100), header)

    def test_not_satisfiable(self) -> None:
        for header, size in (("bytes=100-", 100), ("bytes=200-300", 100), ("bytes=9-3", 100), ("bytes=-0", 100), ("bytes=-5", 0)):
            with self.assertRaises(ValueError, msg=header):
                byte_range(header, size)


class Client:
    def __init__(self, console: WebConsole) -> None:
        self.console = console

    def request(self, method: str, path: str, headers: dict | None = None, token: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", self.console.port, timeout=10)
        merged = {"Host": f"127.0.0.1:{self.console.port}"}
        if token:
            merged["X-Live-Token"] = self.console.token
        merged.update(headers or {})
        conn.request(method, path, headers=merged)
        response = conn.getresponse()
        data = response.read()
        result = (response.status, dict(response.getheaders()), data)
        conn.close()
        return result


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stream = make_stream()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        self.store = RoomStore(base / "rooms.json")
        for room in (Room("demo03", "Bravo"), Room("demo02", "Alpha")):
            self.store.add(room)
        self.app = h.application(self.store, self.paths)
        self.uploads = self.app.uploads
        self.monitor = self.app.monitor
        self.tails = StreamTails()
        self.snapshots = SnapshotService(base / "previews", self.tails, lambda: [r.key for r in self.store.snapshot()], clip_seconds=4, refresh_seconds=60)
        self.backend = self.app.make_backend(request_exit=lambda kind: None, snapshots=self.snapshots)
        self.console = WebConsole(WebSettings(port=free_port()), self.backend)
        self.assertIsNotNone(self.console.start())
        self.client = Client(self.console)
        self.tails.begin("demo03").feed(self.stream)
        self.snapshots._scan()
        self.snapshots.touch()
        self.snapshots._round()

    def tearDown(self) -> None:
        self.console.stop()
        self.snapshots.stop()
        self.tmp.cleanup()

    def test_pictures_are_served_without_the_token_but_not_across_sites(self) -> None:
        snap = self.snapshots.view("demo03")
        for path in ("/api/snap/demo03/still", "/api/snap/demo03/frame/0", "/api/snap/DEMO03/frame/1"):
            status, headers, body = self.client.request("GET", f"{path}?v=1", token=False)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers["Content-Type"], "image/jpeg")
            self.assertTrue(body.startswith(b"\xff\xd8"))
            self.assertIn("max-age", headers["Cache-Control"])
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.client.request("GET", "/api/snap/demo03/still", {"Sec-Fetch-Site": "cross-site"}, token=False)[0], 403)
        self.assertEqual(self.client.request("GET", "/api/snap/demo03/still", {"Sec-Fetch-Site": "same-origin"}, token=False)[0], 200)
        self.assertEqual(self.client.request("GET", "/api/snap/demo03/still", {"Host": "evil.example"}, token=False)[0], 403)
        self.assertGreater(snap.frames, 0)

    def test_unknown_things_are_not_found(self) -> None:
        snap = self.snapshots.view("demo03")
        for path in (
            "/api/snap/nobody/still", "/api/snap/demo02/still", "/api/snap/demo03/frame/8", "/api/snap/demo03/frame/99",
            "/api/snap/demo03/frame/x", "/api/snap/demo03/clip/1", "/api/snap/demo03/other", "/api/snap/demo03",
            "/api/snap/..%2F..%2Fconfig.json/still", "/api/snap/demo03/clip/../../still", "/api/snap/",
            f"/api/snap/demo03/clip/{snap.clip}/x",
        ):
            self.assertEqual(self.client.request("GET", path, token=False)[0], 404, path)

    def test_a_clip_is_served_whole_and_in_ranges(self) -> None:
        snap = self.snapshots.view("demo03")
        path = f"/api/snap/demo03/clip/{snap.clip}"
        status, headers, whole = self.client.request("GET", path, token=False)
        self.assertEqual((status, headers["Content-Type"], headers["Accept-Ranges"]), (200, "video/mp4", "bytes"))
        self.assertIn("immutable", headers["Cache-Control"])
        self.assertEqual(whole, self.snapshots.clip_path("demo03", snap.clip).read_bytes())
        size = len(whole)
        status, headers, part = self.client.request("GET", path, {"Range": "bytes=0-99"}, token=False)
        self.assertEqual((status, part), (206, whole[:100]))
        self.assertEqual(headers["Content-Range"], f"bytes 0-99/{size}")
        self.assertEqual(headers["Content-Length"], "100")
        status, headers, part = self.client.request("GET", path, {"Range": f"bytes={size - 10}-"}, token=False)
        self.assertEqual((status, part), (206, whole[-10:]))
        status, _, part = self.client.request("GET", path, {"Range": "bytes=-5"}, token=False)
        self.assertEqual((status, part), (206, whole[-5:]))
        status, headers, _ = self.client.request("GET", path, {"Range": f"bytes={size}-"}, token=False)
        self.assertEqual((status, headers["Content-Range"]), (416, f"bytes */{size}"))
        status, _, part = self.client.request("GET", path, {"Range": "bytes=0-1,5-6"}, token=False)
        self.assertEqual((status, len(part)), (200, size), "several ranges: the whole body")
        status, headers, body = self.client.request("HEAD", path, {"Range": "bytes=0-9"}, token=False)
        self.assertEqual((status, body, headers["Content-Length"]), (206, b"", "10"))

    def test_a_picture_can_be_replaced_while_it_is_being_fetched(self) -> None:
        path = self.snapshots.still_path("demo03")
        self.assertEqual(self.client.request("GET", "/api/snap/demo03/still", token=False)[0], 200)
        temp = path.with_name("replacement.jpg")
        temp.write_bytes(b"\xff\xd8new")
        os.replace(temp, path)  # fails on Windows if the handler had kept the file open
        self.assertEqual(self.client.request("GET", "/api/snap/demo03/still", token=False)[2], b"\xff\xd8new")

    def test_the_state_carries_the_snapshots_and_the_clip_flag(self) -> None:
        status, _, body = self.client.request("GET", "/api/state?v=0")
        state = json.loads(body)
        self.assertTrue(state["previews"]["clips"])
        row = next(r for r in state["rooms"] if r["key"] == "demo03")
        snap = self.snapshots.view("demo03")
        self.assertEqual(row["snap"], {"still": snap.still, "clip": snap.clip, "frames": snap.frames, "frames_ts": snap.frames_ts})
        other = next(r for r in state["rooms"] if r["key"] == "demo02")
        self.assertEqual(other["snap"], {"still": None, "clip": None, "frames": 0, "frames_ts": 0})

    def test_only_a_visible_page_makes_clips_worth_while(self) -> None:
        self.snapshots._viewed_at = -10_000.0
        self.assertFalse(self.snapshots._watched())
        self.client.request("GET", "/api/state?v=0")  # a hidden tab
        self.assertFalse(self.snapshots._watched())
        self.backend.state()  # the bot reads the state this way
        self.assertFalse(self.snapshots._watched())
        self.client.request("GET", "/api/state?v=1")
        self.assertTrue(self.snapshots._watched())
        self.snapshots._viewed_at = -10_000.0
        self.client.request("GET", "/api/state")
        self.assertTrue(self.snapshots._watched(), "an old page that does not say is counted as visible")

    def test_removing_a_room_removes_its_pictures(self) -> None:
        self.assertTrue(self.snapshots.still_path("demo03").exists())
        self.backend.remove_room("demo03")
        self.assertFalse(self.snapshots.still_path("demo03").exists())
        self.assertEqual(self.client.request("GET", "/api/snap/demo03/still", token=False)[0], 404)

    def test_the_settings_are_read_and_bounded(self) -> None:
        path = Path(self.tmp.name) / "config.json"
        path.write_text(json.dumps({"web": {"preview_clip_seconds": 99, "preview_refresh_minutes": 0.1}}), encoding="utf-8")
        settings = AppSettings.load(path).web
        self.assertEqual((settings.preview_clip_seconds, settings.preview_refresh_minutes), (30, 1.0))
        path.write_text(json.dumps({"web": {"preview_clip_seconds": 0}}), encoding="utf-8")
        self.assertEqual(AppSettings.load(path).web.preview_clip_seconds, 0)
        self.assertEqual(AppSettings.load(Path(self.tmp.name) / "none.json").web.preview_clip_seconds, 8)


class OrderInStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.paths = h.paths(base)
        self.now = [100_000.0]
        self.path = self.paths.activity_file
        self.activity = Activity(self.paths, clock=lambda: self.now[0])
        self.store = RoomStore(base / "rooms.json")
        for room_id, name in (("rec1", "Hour"), ("rec2", "Minute"), ("onl1", "Hidden"), ("off1", "Gone"), ("off2", "Recent"), ("nev1", "Never"), ("dis1", "Parked")):
            self.store.add(Room(room_id, name, enabled=room_id != "dis1"))
        self.app = h.application(self.store, self.paths)
        self.monitor = self.app.monitor
        self.monitor.activity = self.activity
        self.statuses: dict[str, str] = {}
        self.monitor.status_for = lambda room: status_msg(self.statuses.get(room.key, STATUS_OFFLINE))  # type: ignore[method-assign]
        self.backend = self.app.make_backend(request_exit=lambda kind: None, activity=self.activity)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def names(self) -> list[str]:
        self.backend.invalidate()
        return [row["name"] for row in self.backend.state()["rooms"]]

    def go_live(self, key: str, started_ago: float, status: str) -> None:
        self.activity._entries[key] = activity_module._Entry(last=self.now[0] - 5, since=self.now[0] - started_ago)
        self.statuses[key] = status

    def test_the_longest_broadcast_first_then_the_rest_by_how_recently_they_were_on_air(self) -> None:
        self.go_live("rec1", 3600, STATUS_RECORDING)
        self.go_live("rec2", 60, STATUS_RECORDING)
        self.go_live("onl1", 600, STATUS_NO_STREAM)
        self.activity._entries["off1"] = activity_module._Entry(last=self.now[0] - 86_400 * 30)
        self.activity._entries["off2"] = activity_module._Entry(last=self.now[0] - 60)
        self.activity._entries["dis1"] = activity_module._Entry(last=self.now[0] - 7200)
        self.assertEqual(self.names(), ["Hour", "Minute", "Hidden", "Recent", "Parked", "Gone", "Never"])

    def test_a_drop_of_the_stream_does_not_move_the_room_and_the_end_of_the_broadcast_does(self) -> None:
        self.go_live("rec1", 3600, STATUS_RECORDING)
        self.go_live("rec2", 60, STATUS_RECORDING)
        self.activity._entries["off2"] = activity_module._Entry(last=self.now[0] - 600)
        self.assertEqual(self.names()[:3], ["Hour", "Minute", "Recent"])
        for status in (STATUS_FINISHED, STATUS_CHECKING):  # the stream drops, the room is looked at again five seconds later
            self.statuses["rec1"] = status
            self.assertEqual(self.names()[:3], ["Hour", "Minute", "Recent"], status)
        self.statuses["rec1"] = STATUS_RECORDING
        self.assertEqual(self.names()[:3], ["Hour", "Minute", "Recent"])
        # the broadcast ends and, a few minutes on, the room is checked and found off air
        self.now[0] += 400
        self.activity._entries["rec2"].last = self.now[0] - 5  # the other room is still on air
        self.statuses["rec1"] = STATUS_OFFLINE
        names = self.names()
        self.assertEqual(names[0], "Minute")
        self.assertLess(names.index("Hour"), names.index("Recent"), "it was on air more recently than Recent")
        self.assertGreater(names.index("Hour"), 0, "a room that went off air is no longer on top")

    def test_a_room_added_or_imported_now_has_its_history_at_once(self) -> None:
        old = Room("Fold555", "Folder")
        self.paths.room_dir(old).mkdir(parents=True, exist_ok=True)
        part = self.paths.room_dir(old) / "p.mp4"
        part.write_bytes(b"0")
        os.utime(part, (self.now[0] - 600, self.now[0] - 600))
        self.backend.add_room("Fold555", "Folder")
        rows = {row["key"]: row for row in self.backend.state()["rooms"]}
        self.assertEqual(rows["fold555"]["last_live"], self.now[0] - 600, "the folder of the room already had a recording")
        self.assertIsNone(rows["nev1"]["last_live"])
        self.assertLess(self.names().index("Folder"), self.names().index("Never"), "above the rooms nobody ever saw on air")

    def test_the_state_says_why(self) -> None:
        self.go_live("rec1", 3600, STATUS_RECORDING)
        self.activity._entries["off2"] = activity_module._Entry(last=self.now[0] - 60)
        self.backend.invalidate()
        rows = {row["key"]: row for row in self.backend.state()["rooms"]}
        self.assertEqual(rows["rec1"]["live_since"], self.now[0] - 3600)
        self.assertIsNone(rows["off2"]["live_since"])
        self.assertEqual(rows["off2"]["last_live"], self.now[0] - 60)
        self.assertIsNone(rows["nev1"]["last_live"])

    def test_the_order_is_the_same_after_a_restart(self) -> None:
        self.go_live("rec1", 3600, STATUS_RECORDING)
        self.go_live("rec2", 60, STATUS_RECORDING)
        self.activity.flush()
        before = self.names()
        self.now[0] += 20
        again = Activity(self.paths, clock=lambda: self.now[0])
        self.backend.projection.activity = again
        for key in ("rec1", "rec2"):  # the first probes after the restart find both rooms on air
            again.note_live(key)
        self.assertEqual(self.names(), before)
        self.assertEqual(self.names()[:2], ["Hour", "Minute"])

    def test_without_an_activity_record_the_recording_start_decides(self) -> None:
        self.backend.projection.activity = Activity(self.paths, clock=lambda: self.now[0])  # a record that knows nothing of these rooms
        self.statuses.update({"rec1": STATUS_RECORDING, "rec2": STATUS_RECORDING})
        started = {"rec1": self.now[0] - 3600, "rec2": self.now[0] - 60}
        rooms = {room.key: room for room in self.store.snapshot()}
        self.backend.projection._recording_info = lambda: {  # type: ignore[method-assign]
            str(self.paths.room_dir(rooms[key])).lower(): {"started": moment, "part_bytes": 0, "parts": 1} for key, moment in started.items()
        }
        self.assertEqual(self.names()[:2], ["Hour", "Minute"])


class MonitorActivityTests(unittest.TestCase):
    def test_the_monitor_keeps_the_record_while_it_records_and_when_it_ends(self) -> None:
        from live_recorder.streaming.probe import ProbeResult

        tmp = tempfile.TemporaryDirectory()
        try:
            store = RoomStore(Path(tmp.name) / "rooms.json")
            room = Room("live1", "Live")
            store.add(room)
            now = [1000.0]
            paths = h.paths(Path(tmp.name))
            activity = Activity(paths, clock=lambda: now[0])
            release = threading.Event()

            def fake_record(room_, stream, stop_event, room_dir) -> int:
                release.wait(10)
                return 1

            monitor = Monitor(store, paths, h.StubProbe(ProbeResult(True, object())), h.StubRecorder(fake_record), activity, timing=h.quiet_monitor_timing())
            monitor.timing = dataclasses.replace(monitor.timing, heartbeat_seconds=0.3)
            try:
                monitor.start_room(room)
                deadline = time.monotonic() + 5
                while activity.last_live("live1") is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertIsNotNone(activity.last_live("live1"), "a live check notes the room")
                activity._entries["live1"].last = 1.0  # as if no check had been made for a long time
                time.sleep(0.9)
                self.assertGreater(activity.last_live("live1"), 1.0, "the recording itself keeps telling that the room is on air")
                activity._entries["live1"].last = 1.0
                release.set()  # the recording ends
                deadline = time.monotonic() + 5
                while activity.last_live("live1") == 1.0 and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertGreater(activity.last_live("live1"), 1.0, "the end of the recording is noted")
            finally:
                release.set()
                monitor.stop(10)
        finally:
            tmp.cleanup()


class RecorderTailTests(unittest.TestCase):
    """The recorder feeds the tail of the stream it writes to ffmpeg, and lets go of it when the session ends."""

    def test_recording_feeds_and_releases_the_tail(self) -> None:
        class Spy(StreamTails):
            def __init__(self) -> None:
                super().__init__()
                self.sizes: list[int] = []

            def end(self, key: str, tail: Tail) -> None:
                self.sizes.append(tail.size)  # what the tail held when the session ended
                super().end(key, tail)

        spy = Spy()
        stream_bytes = make_stream()

        class Source:
            def __init__(self) -> None:
                self.position = 0

            def read(self, size: int) -> bytes:
                chunk = stream_bytes[self.position:self.position + size]
                self.position += len(chunk)
                return chunk

            def close(self) -> None:
                pass

        class Stream:
            def open(self) -> Source:
                return Source()

        room = Room("tailroom", "Tail")
        room_dir = h.paths().room_dir(room)
        count = StreamRecorder(RecordingRegistry(), spy).record(room, Stream(), threading.Event(), room_dir)
        self.assertGreaterEqual(count, 1, "the recording itself is unchanged")
        self.assertEqual(len(spy.sizes), 1)
        self.assertGreater(spy.sizes[0], 1_000_000, "the tail held the end of the stream while it was recorded")
        self.assertEqual(spy.keys(), [], "and was let go when the session ended")
        for part in room_dir.rglob("*.mp4"):
            self.assertIn("Video", probe(part))


if __name__ == "__main__":
    unittest.main(verbosity=1)
