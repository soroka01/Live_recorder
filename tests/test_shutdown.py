"""The exit path: fast closing of recordings, phases and progress for stop.bat, parallel waits, no changes while exiting."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

OLD = Path(__file__).resolve().parent
sys.path.insert(0, str(OLD))
import harness as h
from batrun import PY
from harness import wait_until

SANDBOX = h.build_sandbox()
PATHS = h.paths()

from live_recorder import backend as backend_module  # noqa: E402
from live_recorder.control import ControlChannel, ControlCommands, ControlTiming, InstanceLock  # noqa: E402
from live_recorder.control.commands import NOT_RUNNING_EXIT_CODE  # noqa: E402
from live_recorder.control.instance import Instance, creation_time  # noqa: E402
from live_recorder.bot import bot as bot_module, screens as bot_screens  # noqa: E402
from live_recorder.core.settings import BotSettings, UploadSettings, WebSettings  # noqa: E402
from live_recorder.delivery.media import MediaInspector  # noqa: E402
from live_recorder.delivery.timing import UploadTiming  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.tui.screens import ShutdownStep, shutdown_step  # noqa: E402
from live_recorder.streaming.probe import ProbeResult  # noqa: E402
from live_recorder.core.registry import RecordingRegistry  # noqa: E402
from live_recorder.streaming.recorder import StreamRecorder  # noqa: E402
from live_recorder.streaming.tails import StreamTails  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402
from live_recorder.web.console import WebConsole  # noqa: E402


class LiveViewRaceTests(unittest.TestCase):
    """The live views at the moment the program exits (the manager and a view, with ffmpeg and the stream faked)."""

    ROOM = Room("race1", "Race")

    class Source:
        def read(self, size: int) -> bytes:
            return b""

        def close(self) -> None:
            pass

    class Stream:
        def open(self):
            return LiveViewRaceTests.Source()

    class Process:
        def __init__(self) -> None:
            self.kills = 0
            self.stdin = mock.Mock()
            self.stdout = mock.Mock()

        def kill(self) -> None:
            self.kills += 1

        def wait(self, timeout=None) -> int:
            return 0

    def test_a_view_that_was_being_opened_when_the_exit_began_is_closed_and_refused(self) -> None:
        from live_recorder import live_view as lv

        closed: list[str] = []

        class FakeView:
            def __init__(self, key, source, mode, manager) -> None:
                self.key = key

            def close(self) -> None:
                closed.append(self.key)

        def open_stream(room):
            manager.close_all()  # the exit begins while this view is being set up
            return self.Stream()

        manager = lv.LiveViewManager(open_stream)
        with mock.patch.object(lv, "LiveView", FakeView), self.assertRaises(lv.LiveViewError) as caught:
            manager.open(self.ROOM)
        self.assertIn("завершает работу", str(caught.exception))
        self.assertEqual(closed, ["race1"], "nobody else would have closed it")
        self.assertEqual((manager.active, manager._pending), (0, 0))

    def test_nothing_is_opened_after_close_all(self) -> None:
        from live_recorder import live_view as lv

        manager = lv.LiveViewManager(lambda room: self.fail("the stream must not even be requested"))
        manager.close_all()
        with self.assertRaises(lv.LiveViewError) as caught:
            manager.open(self.ROOM)
        self.assertIn("завершает работу", str(caught.exception))
        self.assertEqual(manager._pending, 0)
        self.assertEqual(manager.last_error("race1"), "", "a refusal at the exit is not a failure of the room")

    def test_a_view_that_two_threads_close_is_closed_once(self) -> None:
        from live_recorder import live_view as lv

        process = self.Process()
        lv.preview_command("copy")  # finds ffmpeg now: the fake Popen below must not see that

        class Meeting(threading.Event):
            """Both closers look at the flag before either sets it (what the unlocked check-then-set allowed)."""

            def __init__(self) -> None:
                super().__init__()
                self.barrier = threading.Barrier(2)

            def is_set(self) -> bool:
                value = super().is_set()
                if not value and threading.current_thread().name.startswith("closer"):
                    try:
                        self.barrier.wait(0.5)
                    except threading.BrokenBarrierError:
                        pass
                return value

        manager = lv.LiveViewManager(lambda room: self.Stream(), lv.LiveViewTiming(watch_interval_seconds=0.05))
        with mock.patch.object(lv.subprocess, "Popen", lambda *args, **kwargs: process):
            view = lv.LiveView("race1", self.Source(), "copy", manager)
        time.sleep(0.2)  # the pump and the watcher of the view settle
        view._closed = Meeting()
        with self.assertLogs("live_recorder", "INFO") as logged:
            closers = [threading.Thread(target=view.close, name=f"closer-{n}") for n in (1, 2)]
            for closer in closers:
                closer.start()
            for closer in closers:
                closer.join(10)
        self.assertEqual(process.kills, 1)
        self.assertEqual(len([line for line in logged.output if "ended" in line]), 1, logged.output)

    def test_a_view_that_ends_leaves_the_manager_through_the_public_forget(self) -> None:
        from live_recorder import live_view as lv

        manager = lv.LiveViewManager(lambda room: self.Stream())
        lv.preview_command("copy")
        with mock.patch.object(lv.subprocess, "Popen", lambda *args, **kwargs: self.Process()):
            view = manager.open(self.ROOM)
        self.assertEqual(manager.active, 1)
        view.close()
        self.assertEqual(manager.active, 0)
        manager.forget(view)  # idempotent
        self.assertFalse(hasattr(manager, "_forget"))


class SlowCloseReader:
    """A live TS source in real time. close() wakes a waiting read at once but keeps its caller busy, like streamlink's."""

    def __init__(self, close_takes: float) -> None:
        self.closed = threading.Event()
        self.close_takes = close_takes
        self.close_done = None
        self.close_calls = 0
        self.process = subprocess.Popen(
            [h.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
             "-f", "lavfi", "-i", "sine=frequency=440", "-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)

    def read(self, size: int) -> bytes:
        if self.closed.is_set():
            return b""
        return self.process.stdout.read1(size)

    def close(self) -> None:
        self.close_calls += 1
        self.closed.set()
        time.sleep(self.close_takes)
        self.process.kill()
        self.close_done = time.monotonic()


class FiniteReader:
    def __init__(self, data: bytes) -> None:
        self.data, self.pos, self.closed = data, 0, False

    def read(self, size: int) -> bytes:
        chunk = self.data[self.pos:self.pos + size]
        self.pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class OpenWith:
    def __init__(self, reader=None, error: Exception | None = None) -> None:
        self.reader, self.error = reader, error

    def open(self):
        if self.error:
            raise self.error
        return self.reader


class RecorderCloseTests(unittest.TestCase):
    def setUp(self) -> None:
        import shutil

        for child in list(h.RECORDINGS.iterdir()):
            shutil.rmtree(child, ignore_errors=True)
        self.room = Room("demo03", "Bravo")
        self.registry = RecordingRegistry()
        self.recorder = StreamRecorder(self.registry, StreamTails())

    def run_recording(self, stream, stop_after: float):
        stop = threading.Event()
        box: dict = {}

        def run() -> None:
            try:
                box["count"] = self.recorder.record(self.room, stream, stop, h.paths().room_dir(self.room))
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc
            box["end"] = time.monotonic()

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(stop_after)
        t0 = time.monotonic()
        stop.set()
        thread.join(60)
        return box, box.get("end", time.monotonic()) - t0

    def test_a_slow_reader_does_not_hold_up_finishing_the_mp4(self) -> None:
        reader = SlowCloseReader(close_takes=6.0)
        box, took = self.run_recording(OpenWith(reader), 6)
        self.assertLess(took, 4.0, "the recording is finished in seconds, not after the reader's own slow closing")
        self.assertEqual(box.get("count"), 1)
        parts = list(h.RECORDINGS.rglob("*.mp4"))
        self.assertTrue(parts and all(MediaInspector().is_finalized(p) for p in parts), "the MP4 is complete")
        self.assertIsNone(reader.close_done, "the reader is still being closed in the background")
        self.assertTrue(wait_until(lambda: reader.close_done is not None, 15), "and it does get closed")
        self.assertEqual(reader.close_calls, 1, "exactly once, although two threads wanted to")
        self.assertEqual(self.registry.snapshot(), set())

    def test_the_end_of_the_stream_is_handled_too(self) -> None:
        ts = Path(tempfile.mkdtemp()) / "c.ts"
        subprocess.run([h.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", "-f", "mpegts", str(ts)], check=True)
        reader = FiniteReader(ts.read_bytes())
        box, took = self.run_recording(OpenWith(reader), 1)
        self.assertEqual(box.get("count"), 1)
        self.assertTrue(wait_until(lambda: reader.closed, 10), "closed in the background once the stream is over")
        self.assertTrue(all(MediaInspector().is_finalized(p) for p in h.RECORDINGS.rglob("*.mp4")))

    def test_a_stream_that_cannot_be_opened_leaves_nothing_behind(self) -> None:
        box, _ = self.run_recording(OpenWith(error=RuntimeError("no stream")), 0.2)
        self.assertIsInstance(box.get("error"), RuntimeError)
        self.assertEqual(self.registry.snapshot(), set())

    def test_a_reader_closed_under_our_feet_is_not_an_error(self) -> None:
        class Closing(SlowCloseReader):
            def read(self, size: int) -> bytes:
                data = super().read(size)
                if self.closed.is_set():
                    raise ValueError("I/O operation on closed file")
                return data

        reader = Closing(close_takes=0.5)
        box, took = self.run_recording(OpenWith(reader), 4)
        self.assertNotIn("error", box)
        self.assertEqual(box.get("count"), 1)


class PhaseAndStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        import shutil

        shutil.rmtree(PATHS.data_dir, ignore_errors=True)
        self.children: list[subprocess.Popen] = []
        self.instance = InstanceLock(PATHS)
        self.channel = ControlChannel(PATHS)
        self.commands = ControlCommands(self.instance, self.channel)

    def timed(self, **changes) -> ControlCommands:
        self.commands.timing = dataclasses.replace(self.commands.timing, **changes)
        return self.commands

    def tearDown(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
        self.instance.unregister()
        import shutil

        shutil.rmtree(PATHS.data_dir, ignore_errors=True)

    def test_the_graceful_limit_follows_the_exit_limits(self) -> None:
        from live_recorder.core import exit_protocol

        self.assertEqual(
            ControlTiming().graceful_timeout, max(exit_protocol.SHUTDOWN_TIMEOUT, exit_protocol.UPLOAD_SHUTDOWN_WAIT_SECONDS) + 40
        )
        self.assertEqual(ControlTiming().graceful_timeout, 160.0)

    def test_phases(self) -> None:
        self.assertEqual(self.instance.read_phase(), "", "no pid file, no phase")
        self.instance.register()
        self.assertEqual(self.instance.read_phase(), "starting")
        self.instance.set_phase("running")
        self.assertEqual(self.instance.read_phase(), "running")
        self.instance.set_phase("stopping")
        self.assertEqual(self.instance.read_phase(), "stopping")
        self.assertIsNotNone(self.instance.read(), "the pid is kept when the phase changes")

    def test_a_busy_pid_file_does_not_lose_the_phase(self) -> None:
        self.instance.register()
        real = self.instance._write_pid_file
        calls = []

        def flaky(pid, created, phase):
            calls.append(phase)
            if len(calls) < 3:
                raise PermissionError("the file is open in another process")  # what Windows says to a replace
            real(pid, created, phase)

        self.instance._write_pid_file = flaky
        try:
            self.instance.set_phase("running")
        finally:
            self.instance._write_pid_file = real
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.instance.read_phase(), "running")

    def test_a_phase_that_cannot_be_written_never_raises(self) -> None:
        self.instance.register()
        real = self.instance._write_pid_file

        def broken(pid, created, phase):
            raise PermissionError("locked")

        self.instance._write_pid_file = broken
        try:
            self.instance.set_phase("running")  # gives up quietly after its attempts
        finally:
            self.instance._write_pid_file = real
        self.assertEqual(self.instance.read_phase(), "starting")

    def test_a_healthy_program_with_a_lost_phase_is_not_killed(self) -> None:
        # It took the request (so the dashboard is up) but its "running" never reached the file.
        body = (
            "while True:\n"
            "    if control.take_request():\n"
            "        time.sleep(3)\n"
            "        control.unregister_instance()\n"
            "        sys.exit(0)\n"
            "    time.sleep(0.2)\n"
        )
        recorder = self.spawn(self.recorder_code(body))
        self.assertTrue(wait_until(lambda: self.instance.read() is not None, 20))
        self.assertEqual(self.instance.read_phase(), "starting")
        lines: list[str] = []
        self.assertEqual(self.timed(graceful_timeout=60, starting_grace=1.0).stop(lines.append), 0, lines)
        self.assertEqual(recorder.wait(10), 0, "it left by itself")
        self.assertNotIn("принудительно", "\n".join(lines))

    def test_a_new_program_keeps_its_files_when_the_old_one_is_ended(self) -> None:
        import os

        old = self.spawn("import time; time.sleep(60)")
        time.sleep(0.5)
        instance = Instance(old.pid, creation_time(old.pid))
        real = self.commands._gone_within

        def successor_arrives(inst, seconds):
            ok = real(inst, seconds)
            # start.bat has already started the next program
            self.instance._write_pid_file(os.getpid(), creation_time(os.getpid()), "starting")
            return ok

        self.commands._gone_within = successor_arrives
        try:
            self.assertTrue(self.commands._kill(instance, lambda text: None, "test"))
        finally:
            self.commands._gone_within = real
        current = self.instance.read()
        self.assertIsNotNone(current, "the successor's pid file is not removed")
        self.assertEqual(current.pid, os.getpid())

    def test_the_files_of_a_killed_program_are_removed(self) -> None:
        self.spawn(self.recorder_code("while True:\n    time.sleep(0.2)\n"))
        self.assertTrue(wait_until(lambda: self.instance.read() is not None, 20))
        instance = self.instance.read()
        self.channel.write_status({"phase": "rooms", "rooms_left": 1})
        self.assertTrue(self.commands._kill(instance, lambda text: None, "test"))
        self.assertFalse(PATHS.pid_file.exists())
        self.assertEqual(self.channel.read_status(), {})

    def test_only_the_registered_process_changes_the_phase(self) -> None:
        other = subprocess.Popen([str(PY), "-c", "import time; time.sleep(60)"], creationflags=subprocess.CREATE_NO_WINDOW)
        self.children.append(other)
        PATHS.pid_file.parent.mkdir(parents=True, exist_ok=True)
        PATHS.pid_file.write_text(json.dumps({"pid": other.pid, "created": creation_time(other.pid), "phase": "starting"}), encoding="utf-8")
        self.instance.set_phase("running")
        self.assertEqual(self.instance.read_phase(), "starting")

    def test_status_file(self) -> None:
        self.instance.register()
        self.assertEqual(self.channel.read_status(), {})
        self.channel.write_status({"phase": "rooms", "rooms_left": 2, "rooms_total": 3, "transfers": 1, "name": "a.mp4", "fraction": 0.4})
        text = ControlChannel.describe_status(self.channel.read_status())
        self.assertIn("Закрываю записи: осталось 2 из 3", text)
        self.assertIn("дожидаюсь отправки: 1 файл(ов), a.mp4 40%", text)
        self.assertEqual(ControlChannel.describe_status({"phase": "closing"}), "Закрываю соединение с Telegram")
        self.assertEqual(ControlChannel.describe_status({}), "")
        self.instance.unregister()
        self.assertEqual(self.channel.read_status(), {}, "gone with the program")
        self.channel.write_status({"phase": "rooms", "rooms_left": 1})
        self.instance.register()
        self.assertEqual(self.channel.read_status(), {}, "and a leftover of an earlier run is cleared at start")
        PATHS.pid_file.unlink()
        PATHS.shutdown_status_file.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.channel.read_status(), {})

    def spawn(self, code: str) -> subprocess.Popen:
        process = subprocess.Popen([str(PY), "-c", code], creationflags=subprocess.CREATE_NO_WINDOW)
        self.children.append(process)
        return process

    def recorder_code(self, body: str) -> str:
        return (f"import sys, time\nsys.path.insert(0, r'{SANDBOX}')\nfrom live_recorder import control\nassert control.register_instance()\n"
                "print('up', flush=True)\n" + body)

    def test_a_program_that_never_got_going_is_ended_quickly(self) -> None:
        self.spawn(self.recorder_code("while True:\n    time.sleep(0.2)\n"))   # registered, still 'starting', reads no requests
        self.assertTrue(wait_until(lambda: self.instance.read() is not None, 20))
        lines: list[str] = []
        started = time.monotonic()
        self.assertEqual(self.timed(graceful_timeout=100, starting_grace=1.5).stop(lines.append), 0)
        self.assertLess(time.monotonic() - started, 15, "not the whole graceful limit")
        self.assertTrue(any("ещё запускается" in line for line in lines), lines)
        self.assertIsNone(self.instance.read())

    def test_a_running_program_gets_its_time_and_is_not_killed_early(self) -> None:
        body = (
            "control.set_phase('running')\n"
            "while True:\n"
            "    r = control.take_request()\n"
            "    if r:\n"
            "        control.set_phase('stopping')\n"
            "        for left in (2, 1):\n"
            "            control.write_status({'phase': 'rooms', 'rooms_left': left, 'rooms_total': 2, 'transfers': 0})\n"
            "            time.sleep(2.6)\n"
            "        control.write_status({'phase': 'uploads', 'rooms_left': 0, 'transfers': 1, 'name': 'part003.mp4', 'fraction': 0.5})\n"
            "        time.sleep(2.6)\n"
            "        control.write_status({'phase': 'closing'})\n"
            "        time.sleep(1.0)\n"
            "        control.unregister_instance()\n"
            "        sys.exit(0)\n"
            "    time.sleep(0.2)\n"
        )
        recorder = self.spawn(self.recorder_code(body))
        self.assertTrue(wait_until(lambda: self.instance.read() is not None and self.instance.read_phase() == "running", 20))
        lines: list[str] = []
        self.assertEqual(self.timed(graceful_timeout=60, starting_grace=1.0).stop(lines.append), 0, lines)
        self.assertEqual(recorder.wait(10), 0, "it left by itself: nobody killed it")
        text = "\n".join(lines)
        self.assertIn("Закрываю записи: осталось 2 из 2", text)
        self.assertIn("осталось 1 из 2", text)
        self.assertIn("Дожидаюсь отправки: 1 файл(ов), part003.mp4 50%", text)
        self.assertNotIn("принудительно", text)

    def test_restart_waits_through_the_same_phases(self) -> None:
        body = (
            "control.set_phase('running')\n"
            "while True:\n"
            "    if control.take_request():\n"
            "        control.write_status({'phase': 'rooms', 'rooms_left': 1, 'rooms_total': 1})\n"
            "        time.sleep(2.4)\n"
            "        control.unregister_instance()\n"
            "        sys.exit(75)\n"
            "    time.sleep(0.2)\n"
        )
        self.spawn(self.recorder_code(body))
        self.assertTrue(wait_until(lambda: self.instance.read() is not None and self.instance.read_phase() == "running", 20))
        lines: list[str] = []
        self.assertEqual(self.timed(graceful_timeout=60, new_instance_wait=1.0).restart(lines.append), NOT_RUNNING_EXIT_CODE)
        self.assertTrue(any("Закрываю записи" in line for line in lines), lines)


class StepTests(unittest.TestCase):
    def test_rooms_and_uploads_are_waited_for_at_once(self) -> None:
        self.assertEqual(shutdown_step(3, 1, 10, False), ShutdownStep(False, True, False))
        self.assertEqual(shutdown_step(0, 1, 50, False), ShutdownStep(True, True, False), "the upload clock did not start only now")
        self.assertEqual(shutdown_step(2, 0, 46, False), ShutdownStep(True, False, False), "room limit over")
        self.assertEqual(shutdown_step(0, 0, 1, False), ShutdownStep(True, False, False), "nothing to wait for")
        self.assertEqual(shutdown_step(0, 1, 121, False), ShutdownStep(True, False, True), "upload limit over: abandon")
        self.assertEqual(shutdown_step(0, 1, 121, True), ShutdownStep(True, False, False), "already abandoned")
        self.assertEqual(shutdown_step(0, 2, 5, True), ShutdownStep(True, False, False), "the button was pressed")

    def test_the_whole_exit_takes_the_longer_wait_not_the_sum(self) -> None:
        abandoned = False
        for second in range(0, 400):
            step = shutdown_step(2, 1, float(second), abandoned)  # a room and an upload that never finish by themselves
            if step.abandon_uploads:
                abandoned = True
            if step.rooms_done and not step.uploads_busy:
                break
        self.assertEqual(second, 120, "45 s for rooms and 120 s for uploads, running together")


class ShutdownGuardTests(unittest.TestCase):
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
        self.monitor.start()
        self.exits: list[str] = []
        self.backend = self.app.make_backend(request_exit=self.exits.append)

    def tearDown(self) -> None:
        self.backend.close_live_views()
        h.stop_monitor(self.monitor)
        for path in list(self.app.registry.snapshot()):
            self.app.registry.remove(path)
        self.tmp.cleanup()

    def test_nothing_changes_while_exiting(self) -> None:
        self.backend.begin_shutdown()
        calls = [
            lambda: self.backend.add_room("NewRoom77", ""), lambda: self.backend.start_room("demo03"),
            lambda: self.backend.stop_room("demo03"), lambda: self.backend.check_room("demo03"),
            lambda: self.backend.remove_room("demo03"), lambda: self.backend.bulk("stop"),
            self.backend.import_folders, self.backend.send_backlog,
        ]
        for call in calls:
            with self.assertRaises(backend_module.ActionError) as caught:
                call()
            self.assertEqual(caught.exception.status, 503)
            self.assertIn("завершает работу", str(caught.exception))
        self.assertEqual([r.key for r in self.store.snapshot()], ["demo03", "demo02"])
        self.assertTrue(all(r.enabled for r in self.store.snapshot()))
        self.assertTrue(self.backend.state()["shutting_down"])
        self.assertEqual(self.backend.exit_program("stop"), "Программа уже завершает работу")
        self.assertEqual(self.exits, [], "a second request for exit is not sent")

    def call_while_busy(self, call, meanwhile):
        """Runs `call` in a thread that has to wait for the lock of the room list, does `meanwhile`, and returns what `call` gave or raised."""
        outcome: list = []

        def run() -> None:
            try:
                outcome.append(call())
            except BaseException as exc:
                outcome.append(exc)

        with self.backend._ops:
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            time.sleep(0.3)  # it is waiting for the lock now
            meanwhile()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        return outcome[0]

    def test_an_action_that_waited_for_the_lock_does_not_start_a_room_that_was_removed_meanwhile(self) -> None:
        started: list[str] = []
        self.monitor.start_room = lambda room: started.append(room.key) or "started"  # type: ignore[method-assign]
        stopped: list[str] = []
        self.monitor.stop_room = lambda room: stopped.append(room.key)  # type: ignore[method-assign]
        checked: list[str] = []
        self.monitor.check_now = lambda room: checked.append(room.key)  # type: ignore[method-assign]
        actions = {
            "start": lambda: self.backend.start_room("demo02"), "stop": lambda: self.backend.stop_room("demo02"),
            "check": lambda: self.backend.check_room("demo02"), "remove": lambda: self.backend.remove_room("demo02"),
        }
        for name, action in actions.items():
            with self.subTest(name):
                if not any(room.key == "demo02" for room in self.store.snapshot()):
                    self.store.add(Room("demo02", "Alpha"))
                outcome = self.call_while_busy(action, lambda: self.store.remove(Room("demo02", "")))
                self.assertIsInstance(outcome, backend_module.ActionError, outcome)
                self.assertEqual((outcome.status, str(outcome)), (404, "Такой комнаты нет в списке"))
        self.assertEqual((started, stopped, checked), ([], [], []), "nothing was done for a room that is not in the list")
        self.assertEqual([room.key for room in self.store.snapshot()], ["demo03"])

    def test_the_lists_of_the_bulk_actions_are_taken_under_the_lock(self) -> None:
        self.store.set_favorite([Room("demo03", "")], True)
        stopped: list[str] = []
        self.monitor.stop_room = lambda room: stopped.append(room.key)  # type: ignore[method-assign]
        outcome = self.call_while_busy(lambda: self.backend.favorites_monitor("others_off"), lambda: self.store.remove(Room("demo02", "")))
        self.assertEqual(outcome, "Ничего менять не пришлось", "the room that is gone is not switched off")
        self.assertEqual(stopped, [])

    def test_an_action_that_waited_for_the_lock_sees_that_the_exit_has_begun(self) -> None:
        self.store.set_favorite([Room("demo03", "")], True)
        actions = {
            "add": lambda: self.backend.add_room("NewRoom77", ""), "start": lambda: self.backend.start_room("demo03"),
            "stop": lambda: self.backend.stop_room("demo03"), "remove": lambda: self.backend.remove_room("demo03"),
            "bulk": lambda: self.backend.bulk("stop"), "import": self.backend.import_folders,
            "favorite": lambda: self.backend.set_favorite(["demo03"], False), "monitor": lambda: self.backend.favorites_monitor("only"),
            "check": lambda: self.backend.check_room("demo03"),
        }
        for name, action in actions.items():
            with self.subTest(name):
                self.backend.shutting_down = False

                def begin() -> None:
                    self.backend.shutting_down = True  # the exit begins while the action waits for its turn

                outcome = self.call_while_busy(action, begin)
                self.assertIsInstance(outcome, backend_module.ActionError, outcome)
                self.assertEqual(outcome.status, 503)
                self.assertIn("завершает работу", str(outcome))
        self.assertEqual([r.key for r in self.store.snapshot()], ["demo03", "demo02"])
        self.assertTrue(all(r.enabled for r in self.store.snapshot()))
        self.assertTrue(self.store.snapshot()[0].favorite)

    def test_live_views_end_and_cannot_start(self) -> None:
        class Reader:
            closed = False

            def read(self, size):
                time.sleep(0.2)
                return b"\x00" * 100

            def close(self):
                self.closed = True

        reader = Reader()
        self.backend.probe = h.StubProbe(ProbeResult(True, OpenWith(reader)))
        preview = self.backend.live_views.open(self.store.snapshot()[0], "copy")
        self.assertEqual(self.backend.live_views.active, 1)
        self.backend.begin_shutdown()
        self.assertTrue(wait_until(lambda: self.backend.live_views.active == 0, 10))
        self.assertTrue(wait_until(lambda: reader.closed, 10))
        with self.assertRaises(Exception) as caught:
            self.backend.live_views.open(self.store.snapshot()[0], "copy")
        self.assertIn("завершает работу", str(caught.exception))
        preview.close()

    def test_a_slow_reader_does_not_hold_up_closing_the_views(self) -> None:
        class SlowReader:
            closed = False

            def read(self, size):
                time.sleep(0.2)
                return b"\x00" * 100

            def close(self):
                time.sleep(3.0)  # what streamlink does when its threads are slow to end
                self.closed = True

        reader = SlowReader()
        self.backend.probe = h.StubProbe(ProbeResult(True, OpenWith(reader)))
        self.backend.live_views.open(self.store.snapshot()[0], "copy")
        started = time.monotonic()
        self.backend.begin_shutdown()
        self.assertLess(time.monotonic() - started, 1.5, "the dashboard thread must not wait for the reader")
        self.assertEqual(self.backend.live_views.active, 0)
        self.assertTrue(wait_until(lambda: reader.closed, 10), "and it is still closed, in the background")

    def test_the_site_reports_it_and_refuses_changes(self) -> None:
        import http.client

        console = WebConsole(WebSettings(port=free_port()), self.backend)
        self.assertIsNotNone(console.start())
        try:
            def call(method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", console.port, timeout=10)
                headers = {"Host": f"127.0.0.1:{console.port}", "X-Live-Token": console.token}
                if body is not None:
                    headers["Content-Type"] = "application/json"
                conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
                response = conn.getresponse()
                data = json.loads(response.read().decode("utf-8"))
                conn.close()
                return response.status, data

            self.assertFalse(call("GET", "/api/state")[1]["shutting_down"])
            self.backend.begin_shutdown()
            status, state = call("GET", "/api/state")
            self.assertTrue(state["shutting_down"])
            status, data = call("POST", "/api/rooms/demo03/stop")
            self.assertEqual(status, 503)
            self.assertIn("завершает работу", data["error"])
            self.assertEqual(call("POST", "/api/app/stop")[0], 200)
            self.assertEqual(self.exits, [])
        finally:
            console.stop()

    def test_the_bot_says_so(self) -> None:
        state = self.backend.state()
        text, _ = bot_screens.render_home({**state, "shutting_down": True}, True)
        self.assertIn("завершает работу", text)
        text, _ = bot_screens.render_home(state, True)
        self.assertNotIn("завершает работу", text)
        sent: list[str] = []
        settings = BotSettings(enabled=True, token="123456789:AAFakeTokenForTestsOnly_abcdefghijklmnop", owner_id=1, notify=True)
        bot = bot_module.TelegramBot(settings, self.backend, lambda t, l: None, Path(self.tmp.name) / "bot.json")
        bot.status = "работает: @x"
        bot._send = lambda chat, text, keyboard=None: sent.append(text)  # type: ignore[method-assign]
        bot.announce_stopping(False)
        bot.announce_stopping(True)
        self.assertTrue(wait_until(lambda: len(sent) == 2, 5))
        self.assertIn("останавливается", sent[0])
        self.assertIn("перезапускается", sent[1])
        bot.notify = False
        bot.announce_stopping(False)
        time.sleep(0.3)
        self.assertEqual(len(sent), 2, "muted: no message")
        bot.notify = True
        bot.status = "starting"
        bot.announce_stopping(False)
        time.sleep(0.3)
        self.assertEqual(len(sent), 2, "not started yet: nothing to say")


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def slow_userbot(*args, **kwargs) -> h.FakeUserbot:
    """A Telegram stand-in whose uploads last 30 s, from the very start: set after the service is up (as this test once did), the
    delay raced with the scan, and on some machines the file was already sent when it took effect."""
    userbot = h.FakeUserbot(*args, **kwargs)
    userbot.send_delay = 30.0
    return userbot


class DashboardExitTests(unittest.IsolatedAsyncioTestCase):
    async def second_key_hurries_the_uploads(self, key: str) -> None:
        tmp = Path(tempfile.mkdtemp())
        paths = h.paths(tmp)
        store = RoomStore(tmp / "rooms.json")
        store.add(Room("demo03", "Bravo"))
        video = h.SANDBOX / "t.mp4"
        h.make_video(video, 3)
        path = h.RECORDINGS / "Bravo demo03" / "S-2026.10.20-01.00.00" / "S-2026.10.20-01.00.00-part001.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(video.read_bytes())
        h.age(path, 400)
        application = h.application(
            store, paths, uploads=UploadSettings(enabled=True, min_duration_seconds=1, min_file_bytes=1000), user_settings=object(),
            upload_timing=UploadTiming(scan_interval_seconds=0.4), userbot_factory=slow_userbot,
        )
        service = application.uploads
        app = LiveRecorderApp(application)
        application.instance.register()
        try:
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause()
                await asyncio.sleep(0.5)
                for _ in range(150):
                    await asyncio.sleep(0.1)
                    if len(service.view().transfers):
                        break
                self.assertEqual(len(service.view().transfers), 1, service.view())
                self.assertEqual(application.instance.read_phase(), "running", "the dashboard is up")
                await pilot.press("q")
                await asyncio.sleep(0.4)
                await pilot.click("#confirm")
                for _ in range(100):
                    await asyncio.sleep(0.1)
                    if app.shutting_down:
                        break
                self.assertTrue(app.shutting_down)
                self.assertEqual(application.instance.read_phase(), "stopping")
                self.assertTrue(app.application.backend.shutting_down)
                for _ in range(60):
                    await asyncio.sleep(0.1)
                    status = application.channel.read_status()
                    if status.get("transfers") and status.get("phase") == "uploads":   # the room has closed, the upload goes on
                        break
                self.assertEqual(status.get("transfers"), 1, status)
                self.assertEqual(status.get("phase"), "uploads")
                self.assertIn("Дожидаюсь отправки", ControlChannel.describe_status(status))
                self.assertFalse(service.abandoned, "still waiting for the upload")
                started = time.monotonic()
                await pilot.press(key)                 # a second Q / Ctrl+C: do not wait for uploads any more
                for _ in range(200):
                    await asyncio.sleep(0.1)
                    if app._exit:
                        break
                self.assertTrue(app._exit)
                self.assertTrue(service.abandoned)
                self.assertLess(time.monotonic() - started, 15)
            self.assertTrue(application.shutdown_done)
            self.assertEqual(application.channel.read_status().get("phase"), "closing")
        finally:
            application.instance.unregister()

    async def test_second_q_hurries_the_uploads_and_progress_is_published(self) -> None:
        await self.second_key_hurries_the_uploads("q")

    async def test_second_ctrl_c_does_the_same(self) -> None:
        await self.second_key_hurries_the_uploads("ctrl+c")

    async def test_second_russian_q_does_the_same(self) -> None:
        await self.second_key_hurries_the_uploads("й")


if __name__ == "__main__":
    unittest.main(verbosity=2)
