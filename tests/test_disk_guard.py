"""The disk guard (hysteresis, a thread of its own, the hold on the monitor), its settings, and the pause mode that shares its hold."""
from __future__ import annotations

import dataclasses
import json
import logging
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder.activity import Activity  # noqa: E402
from live_recorder.bot.notifications import NotificationFeed  # noqa: E402
from live_recorder.bot.timing import BotTiming  # noqa: E402
from live_recorder.core.logging_setup import LOG  # noqa: E402
from live_recorder.core.settings import AppSettings, DiskSettings  # noqa: E402
from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.streaming.disk_guard import DiskGuard, DiskGuardTiming, DiskReading, drive_to_measure  # noqa: E402
from live_recorder.backend import ActionError  # noqa: E402
from live_recorder.core.vocabulary import KIND_HELD, KIND_OFF, KINDS_ONLINE  # noqa: E402
from live_recorder.state import classify  # noqa: E402
from live_recorder.streaming.monitor import Monitor  # noqa: E402
from live_recorder.streaming.pause import PauseMode  # noqa: E402
from live_recorder.streaming.probe import ProbeResult  # noqa: E402

GB = 10**9


class TempFolder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)


# ---- the settings ----------------------------------------------------------------------------------------------------


class DiskSettingsTests(TempFolder):
    def load(self, document) -> AppSettings:
        path = self.base / "config.json"
        path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        return AppSettings.load(path)

    def test_the_defaults_are_a_20_gb_reserve_and_a_10_gb_margin_and_the_guard_is_on(self) -> None:
        disk = DiskSettings()
        self.assertEqual((disk.min_free_gb, disk.resume_margin_gb, disk.enabled), (20.0, 10.0, True))
        self.assertEqual((disk.reserve_bytes, disk.resume_bytes), (20 * GB, 30 * GB), "decimal gigabytes, like every size the program shows")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            disk.min_free_gb = 1  # type: ignore[misc]

    def test_no_file_no_section_and_an_unreadable_file_mean_the_defaults_without_a_note(self) -> None:
        self.assertEqual(AppSettings.load(self.base / "nothing.json").disk, DiskSettings())
        self.assertEqual(self.load({"web": {}}).disk, DiskSettings())
        broken = self.load("{not json")
        self.assertEqual(broken.disk, DiskSettings())
        self.assertEqual(broken.disk.note, "", "the unreadable file is told by the other sections, once")

    def test_values_are_taken_and_zero_switches_the_guard_off(self) -> None:
        settings = self.load({"disk": {"min_free_gb": 50, "resume_margin_gb": 2.5}})
        self.assertEqual((settings.disk.min_free_gb, settings.disk.resume_margin_gb, settings.disk.note), (50.0, 2.5, ""))
        self.assertEqual((settings.disk.reserve_bytes, settings.disk.resume_bytes), (50 * GB, int(52.5 * GB)))
        off = self.load({"disk": {"min_free_gb": 0}}).disk
        self.assertFalse(off.enabled)
        self.assertEqual((off.resume_margin_gb, off.note), (10.0, ""))
        self.assertEqual(self.load({"disk": {"min_free_gb": 12.5}}).disk.min_free_gb, 12.5)

    def test_a_bad_value_takes_the_default_for_that_key_only_and_says_so(self) -> None:
        for bad in ("30", True, False, None, -1, float("nan"), float("inf"), [5], {"a": 1}):
            settings = self.load(json.dumps({"disk": {"min_free_gb": bad, "resume_margin_gb": 4}}))
            self.assertEqual(settings.disk.min_free_gb, 20.0, f"{bad!r}: a typo must not remove the protection")
            self.assertEqual(settings.disk.resume_margin_gb, 4.0, "the other key is honoured")
            self.assertIn("disk.min_free_gb", settings.disk.note, bad)
            self.assertIn(settings.disk.note, settings.notes())
        for bad in ("5", True, None, 0, -3, float("nan")):
            settings = self.load(json.dumps({"disk": {"min_free_gb": 40, "resume_margin_gb": bad}}))
            self.assertEqual((settings.disk.min_free_gb, settings.disk.resume_margin_gb), (40.0, 10.0), bad)
            self.assertIn("disk.resume_margin_gb", settings.disk.note, bad)

    def test_both_keys_wrong_are_both_named(self) -> None:
        note = self.load({"disk": {"min_free_gb": "x", "resume_margin_gb": -1}}).disk.note
        self.assertIn("disk.min_free_gb", note)
        self.assertIn("disk.resume_margin_gb", note)

    def test_a_section_that_is_not_an_object_takes_the_defaults_and_says_so(self) -> None:
        for bad in ("off", 5, [1], True):
            settings = self.load({"disk": bad})
            self.assertEqual((settings.disk.min_free_gb, settings.disk.resume_margin_gb), (20.0, 10.0))
            self.assertIn("disk", settings.disk.note)
            self.assertTrue(settings.disk.enabled, "the guard stays on")

    def test_the_early_stage_is_off_by_default_and_its_levels_use_the_same_margin(self) -> None:
        disk = DiskSettings()
        self.assertEqual((disk.favorites_only_free_gb, disk.favorites_only_enabled), (0.0, False))
        self.assertEqual(self.load({"disk": {"min_free_gb": 20}}).disk.favorites_only_enabled, False)
        on = self.load({"disk": {"min_free_gb": 20, "resume_margin_gb": 5, "favorites_only_free_gb": 60}}).disk
        self.assertEqual((on.favorites_only_enabled, on.note), (True, ""))
        self.assertEqual((on.favorites_only_bytes, on.favorites_only_resume_bytes), (60 * GB, 65 * GB))
        self.assertEqual((on.reserve_bytes, on.resume_bytes), (20 * GB, 25 * GB), "the reserve is not touched")
        self.assertFalse(self.load({"disk": {"favorites_only_free_gb": 0}}).disk.favorites_only_enabled)
        self.assertEqual(self.load({"disk": {"favorites_only_free_gb": 20.5}}).disk.favorites_only_free_gb, 20.5, "above the default reserve of 20")

    def test_a_wrong_early_level_switches_only_that_stage_off_and_says_why(self) -> None:
        wrong = {"at the reserve": 20, "below it": 5, "negative": -1, "a string": "50", "true": True, "null": None, "NaN": float("nan"),
                 "infinite": float("inf"), "a list": [50]}
        for label, bad in wrong.items():
            settings = self.load(json.dumps({"disk": {"min_free_gb": 20, "resume_margin_gb": 4, "favorites_only_free_gb": bad}}))
            disk = settings.disk
            self.assertFalse(disk.favorites_only_enabled, label)
            self.assertEqual(disk.favorites_only_free_gb, 0.0, label)
            self.assertEqual((disk.min_free_gb, disk.resume_margin_gb, disk.enabled), (20.0, 4.0, True), f"{label}: the main protection works")
            self.assertIn("disk.favorites_only_free_gb", disk.note, label)
            self.assertIn("этап «только избранные» выключен", disk.note, label)
            self.assertIn(disk.note, settings.notes())

    def test_the_early_stage_needs_the_reserve_to_be_on(self) -> None:
        disk = self.load({"disk": {"min_free_gb": 0, "favorites_only_free_gb": 50}}).disk
        self.assertEqual((disk.enabled, disk.favorites_only_enabled), (False, False))
        self.assertIn("disk.min_free_gb", disk.note)
        self.assertIn("этап «только избранные» выключен", disk.note)
        again = DiskSettings(min_free_gb=30, favorites_only_free_gb=10)  # (built by hand: the property is a guard of its own)
        self.assertFalse(again.favorites_only_enabled)

    def test_a_bad_reserve_makes_the_early_level_be_compared_with_the_reserve_that_is_taken(self) -> None:
        disk = self.load({"disk": {"min_free_gb": "x", "favorites_only_free_gb": 15}}).disk  # the reserve falls back to 20
        self.assertEqual((disk.min_free_gb, disk.favorites_only_enabled), (20.0, False))
        self.assertIn("disk.min_free_gb", disk.note)
        self.assertIn("disk.favorites_only_free_gb (15)", disk.note)


# ---- the guard -------------------------------------------------------------------------------------------------------


class FakeMonitor:
    """What the guard asks of the monitor: set_hold / clear_hold / add_event / has_favorites."""

    def __init__(self, closes: int = 1) -> None:
        self.calls: list[tuple] = []
        self.closes = closes
        self.favorites = True  # whether the list has a starred room

    def set_hold(self, name: str, text: str, *, spare_favorites: bool = False) -> int:
        self.calls.append(("set", name, text, "spare") if spare_favorites else ("set", name, text))
        return self.closes

    def has_favorites(self) -> bool:
        return self.favorites

    def clear_hold(self, name: str) -> None:
        self.calls.append(("clear", name))

    def add_event(self, room: str, text: str) -> None:
        self.calls.append(("event", room, text))


class FakeUsage:
    """shutil.disk_usage for a test: `free` is what it says, `error` is what it raises instead."""

    def __init__(self, free: float = 100 * GB, total: float = 500 * GB) -> None:
        self.free, self.total = int(free), int(total)
        self.error: BaseException | None = None
        self.asked: list[Path] = []

    def __call__(self, path):
        self.asked.append(path)
        if self.error is not None:
            raise self.error
        return types.SimpleNamespace(free=self.free, total=self.total, used=self.total - self.free)


class DiskGuardTests(unittest.TestCase):
    def make(self, free: float = 100 * GB, closes: int = 1, settings: DiskSettings = DiskSettings(), **timing):
        usage, monitor = FakeUsage(free), FakeMonitor(closes)
        guard = DiskGuard(settings, monitor, lambda: Path("D:/rec"), usage=usage, clock=lambda: 1234.5, timing=DiskGuardTiming(**timing))  # type: ignore[arg-type]
        return guard, usage, monitor

    def at(self, guard, usage, free: float) -> None:
        usage.free = int(free)
        guard.tick()

    def test_plenty_of_room_holds_nothing_and_keeps_the_reading(self) -> None:
        guard, usage, monitor = self.make(100 * GB)
        guard.tick()
        self.assertFalse(guard.low)
        self.assertEqual(monitor.calls, [])
        self.assertEqual(guard.reading, DiskReading(100 * GB, 500 * GB, 1234.5))
        self.assertEqual(usage.asked, [Path("D:/rec")], "the drive of the recordings is measured")

    def test_the_reserve_edge_is_strict_exactly_the_reserve_is_still_fine(self) -> None:
        guard, usage, monitor = self.make()
        self.at(guard, usage, 20 * GB)
        self.assertFalse(guard.low)
        self.at(guard, usage, 20 * GB - 1)
        self.assertTrue(guard.low)
        self.assertEqual(monitor.calls[0], ("set", "disk", "мало места"))

    def test_low_stays_low_until_the_reserve_plus_the_margin_is_back(self) -> None:
        guard, usage, monitor = self.make(15 * GB)
        guard.tick()
        self.assertTrue(guard.low)
        for free in (15 * GB, 20 * GB, 25 * GB, 30 * GB - 1):
            self.at(guard, usage, free)
            self.assertTrue(guard.low, free)
        self.assertEqual([call[0] for call in monitor.calls], ["set", "event"], "one hold, however many looks: it is not asked again")
        self.at(guard, usage, 30 * GB)
        self.assertFalse(guard.low)
        self.assertEqual([call[0] for call in monitor.calls], ["set", "event", "clear", "event"])
        self.assertEqual(monitor.calls[2], ("clear", "disk"))

    def test_after_the_release_only_a_new_fall_below_the_reserve_holds_again(self) -> None:
        guard, usage, monitor = self.make(10 * GB)
        guard.tick()
        self.at(guard, usage, 31 * GB)
        self.at(guard, usage, 25 * GB)  # between the two levels, but not low before: nothing
        self.assertFalse(guard.low)
        self.assertEqual([call[0] for call in monitor.calls].count("set"), 1)
        self.at(guard, usage, 19 * GB)
        self.assertTrue(guard.low)
        self.assertEqual([call[0] for call in monitor.calls].count("set"), 2)

    def test_the_levels_come_from_the_settings_read_at_the_time(self) -> None:
        guard, usage, monitor = self.make(45 * GB)
        guard.tick()
        self.assertFalse(guard.low)
        guard.settings = DiskSettings(min_free_gb=50, resume_margin_gb=5)
        guard.tick()
        self.assertTrue(guard.low)
        self.at(guard, usage, 54 * GB)
        self.assertTrue(guard.low)
        self.at(guard, usage, 55 * GB)
        self.assertFalse(guard.low)

    def test_the_events_say_what_happened_in_the_feeds_words(self) -> None:
        guard, usage, monitor = self.make(12.34 * GB, closes=3)
        guard.tick()
        self.at(guard, usage, 31 * GB)
        events = [call for call in monitor.calls if call[0] == "event"]
        self.assertEqual(events[0], ("event", "Диск", "мало места на диске: свободно 12.3 ГБ, записи приостановлены (закрыто: 3)"))
        self.assertEqual(events[1], ("event", "Диск", "место освободилось: свободно 31.0 ГБ, записи возобновляются"))

    def test_the_start_warning_goes_to_the_log(self) -> None:
        guard, usage, monitor = self.make(5 * GB)
        with self.assertLogs("live_recorder", "WARNING") as logged:
            guard.tick()
        self.assertTrue(any("disk space is low" in line for line in logged.output), logged.output)

    def test_a_failed_measurement_keeps_the_last_decision_and_is_marked_stale(self) -> None:
        guard, usage, monitor = self.make(10 * GB)
        guard.tick()
        self.assertTrue(guard.low)
        usage.error = OSError("network drive gone")
        guard.tick()
        self.assertTrue(guard.low, "sticky: no release on a guess")
        self.assertTrue(guard.stale)
        self.assertEqual(guard.view().get("stale"), True)
        usage.error = None
        usage.free = 40 * GB
        guard.tick()
        self.assertFalse(guard.stale)
        self.assertFalse(guard.low)
        self.assertNotIn("stale", guard.view())

    def test_one_warning_after_three_failures_in_a_row_and_no_more(self) -> None:
        guard, usage, monitor = self.make(100 * GB)
        usage.error = OSError("gone")
        with self.assertLogs("live_recorder", "WARNING") as logged:
            for _ in range(7):
                guard.tick()
        self.assertEqual(len(logged.output), 1, logged.output)
        usage.error = None
        guard.tick()
        usage.error = OSError("again")
        with self.assertLogs("live_recorder", "WARNING") as logged:
            for _ in range(3):
                guard.tick()
        self.assertEqual(len(logged.output), 1, "a success starts the count again")

    def test_a_guard_that_never_measured_holds_nothing(self) -> None:
        guard, usage, monitor = self.make()
        usage.error = OSError("gone")
        for _ in range(5):
            guard.tick()
        self.assertEqual((guard.low, guard.stale, guard.reading, monitor.calls), (False, True, None, []))

    def test_an_off_guard_measures_nothing_and_adds_nothing_to_the_state(self) -> None:
        guard, usage, monitor = self.make(1 * GB, settings=DiskSettings(min_free_gb=0))
        before = {thread for thread in threading.enumerate() if thread.name == "disk-guard"}  # (one of an earlier test may be ending)
        guard.tick()
        guard.start()
        self.assertEqual((usage.asked, monitor.calls, guard.low, guard.reading), ([], [], False, None))
        self.assertIsNone(guard._thread, "no thread")
        self.assertEqual(guard.view(), {})
        self.assertEqual({thread for thread in threading.enumerate() if thread.name == "disk-guard"}, before, "no thread was made")

    def test_the_view_carries_the_levels_in_bytes(self) -> None:
        guard, usage, monitor = self.make()
        self.assertEqual(guard.view(), {"reserve": 20 * GB, "resume": 30 * GB})

    # --- the early stage: favorites only ---
    EARLY = DiskSettings(min_free_gb=20, resume_margin_gb=10, favorites_only_free_gb=50)  # begins below 50, ends at 60; reserve 20 / 30

    def kinds(self, monitor) -> list[str]:
        return [call[0] for call in monitor.calls]

    def events(self, monitor) -> list[str]:
        return [call[2] for call in monitor.calls if call[0] == "event"]

    def test_the_early_stage_is_off_unless_asked_for_and_the_state_then_has_nothing_of_it(self) -> None:
        guard, usage, monitor = self.make(40 * GB)
        guard.tick()
        self.assertEqual((guard.favorites_only, monitor.calls), (False, []))
        self.assertEqual(guard.view(), {"reserve": 20 * GB, "resume": 30 * GB})

    def test_below_the_early_level_only_the_others_are_held_and_the_favorites_are_spared(self) -> None:
        guard, usage, monitor = self.make(60 * GB, closes=3, settings=self.EARLY)
        guard.tick()
        self.assertEqual((guard.favorites_only, guard.low, monitor.calls), (False, False, []))
        self.at(guard, usage, 50 * GB)
        self.assertFalse(guard.favorites_only, "the edge is strict: exactly the level is still fine")
        self.at(guard, usage, 50 * GB - 1)
        self.assertEqual((guard.favorites_only, guard.low), (True, False))
        self.assertEqual(monitor.calls[0], ("set", "disk_favorites", "только избранные", "spare"))
        self.assertEqual(self.events(monitor), ["мало места, пишутся только избранные: свободно 50.0 ГБ, остальные комнаты ждут (закрыто: 3)"])
        self.assertEqual(guard.view(), {"reserve": 20 * GB, "resume": 30 * GB, "favorites_only": True, "favorites_only_below": 50 * GB,
                                         "favorites_only_resume": 60 * GB})

    def test_the_early_stage_has_a_hysteresis_of_its_own(self) -> None:
        guard, usage, monitor = self.make(45 * GB, settings=self.EARLY)
        guard.tick()
        for free in (49.9, 50.1, 49.9, 59.9, 52, 59.999999, 40):
            self.at(guard, usage, free * GB)
            self.assertTrue(guard.favorites_only, free)
        self.assertEqual(self.kinds(monitor), ["set", "event"], "however the space trembles around the level: one hold, no switching")
        self.at(guard, usage, 60 * GB)
        self.assertFalse(guard.favorites_only)
        self.assertEqual(self.kinds(monitor), ["set", "event", "clear", "event"])
        self.assertEqual(monitor.calls[2], ("clear", "disk_favorites"))
        self.at(guard, usage, 55 * GB)
        self.assertFalse(guard.favorites_only, "between the levels but not on before: nothing")
        self.assertEqual(self.events(monitor)[1], "место освободилось: свободно 60.0 ГБ, записи возобновляются")

    def test_the_reserve_stops_everything_and_when_it_ends_the_early_stage_goes_on(self) -> None:
        guard, usage, monitor = self.make(45 * GB, settings=self.EARLY)
        guard.tick()
        self.at(guard, usage, 15 * GB)
        self.assertEqual((guard.favorites_only, guard.low), (True, True))
        self.assertEqual([call[1] for call in monitor.calls if call[0] == "set"], ["disk_favorites", "disk"])
        self.at(guard, usage, 35 * GB)  # over the reserve and its margin, under the early level
        self.assertEqual((guard.favorites_only, guard.low), (True, False))
        self.assertEqual(monitor.calls[-2:], [("clear", "disk"), ("event", "Диск", "место освободилось: свободно 35.0 ГБ, записи возобновляются, но пока только у избранных")])
        self.at(guard, usage, 61 * GB)
        self.assertEqual((guard.favorites_only, guard.low), (False, False))
        self.assertEqual(monitor.calls[-2], ("clear", "disk_favorites"))
        self.assertEqual(self.events(monitor)[-1], "место освободилось: свободно 61.0 ГБ, записи возобновляются")

    def test_one_measurement_that_crosses_both_levels_makes_one_event(self) -> None:
        guard, usage, monitor = self.make(100 * GB, closes=4, settings=self.EARLY)
        guard.tick()
        self.at(guard, usage, 10 * GB)
        self.assertEqual((guard.favorites_only, guard.low), (True, True))
        self.assertEqual(self.events(monitor), ["мало места на диске: свободно 10.0 ГБ, записи приостановлены (закрыто: 8)"], "one line, the reserve's")
        self.at(guard, usage, 70 * GB)
        self.assertEqual((guard.favorites_only, guard.low), (False, False))
        self.assertEqual(self.events(monitor)[1:], ["место освободилось: свободно 70.0 ГБ, записи возобновляются"], "and one line on the way back")
        self.assertEqual(self.kinds(monitor).count("event"), 2)

    def test_a_rise_from_the_reserve_to_between_the_levels_holds_the_others_before_it_lets_go(self) -> None:
        guard, usage, monitor = self.make(100 * GB, settings=self.EARLY)
        monitor.favorites = False  # (no stage while nobody is starred: only the reserve began)
        guard.tick()
        self.at(guard, usage, 10 * GB)
        self.assertEqual((guard.favorites_only, guard.low), (False, True))
        monitor.favorites = True
        monitor.calls.clear()
        self.at(guard, usage, 40 * GB)
        self.assertEqual(self.kinds(monitor), ["set", "clear", "event"], "the early hold goes on before the reserve's is lifted")
        self.assertEqual((monitor.calls[0][1], monitor.calls[1][1]), ("disk_favorites", "disk"))
        self.assertEqual(len(self.events(monitor)), 1)

    def test_with_nobody_starred_the_early_stage_does_not_begin_and_the_feed_is_told_once(self) -> None:
        guard, usage, monitor = self.make(100 * GB, settings=self.EARLY)
        monitor.favorites = False
        guard.tick()
        for free in (45, 44, 30, 49):
            self.at(guard, usage, free * GB)
        self.assertEqual(guard.favorites_only, False)
        self.assertEqual(self.kinds(monitor), ["event"], "no hold, one line for the whole fall")
        self.assertEqual(self.events(monitor), ["мало места, но избранных комнат нет: свободно 45.0 ГБ, этап «только избранные» не включён"])
        self.at(guard, usage, 60 * GB)
        self.at(guard, usage, 48 * GB)
        self.assertEqual(len(self.events(monitor)), 2, "a new fall is told again")
        monitor.favorites = True
        self.at(guard, usage, 47 * GB)
        self.assertTrue(guard.favorites_only, "a star appeared: the stage begins by itself at the next look")

    def test_a_fall_below_the_reserve_with_nobody_starred_says_only_the_reserves_line(self) -> None:
        guard, usage, monitor = self.make(100 * GB, settings=self.EARLY)
        monitor.favorites = False
        guard.tick()
        self.at(guard, usage, 10 * GB)
        self.assertEqual(self.events(monitor), ["мало места на диске: свободно 10.0 ГБ, записи приостановлены (закрыто: 1)"])
        self.assertEqual([call[1] for call in monitor.calls if call[0] == "set"], ["disk"])

    def test_a_wrong_early_level_in_the_config_leaves_the_reserve_working(self) -> None:
        for bad in (20, 5, -3, "60", True):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.json"
                path.write_text(json.dumps({"disk": {"favorites_only_free_gb": bad}}), encoding="utf-8")
                settings = AppSettings.load(path)
            guard, usage, monitor = self.make(100 * GB, settings=settings.disk)
            guard.tick()
            self.at(guard, usage, 25 * GB)
            self.assertEqual((guard.favorites_only, guard.low, monitor.calls), (False, False, []), bad)
            self.at(guard, usage, 15 * GB)
            self.assertTrue(guard.low, f"{bad!r}: the reserve works")
            self.assertEqual([call[1] for call in monitor.calls if call[0] == "set"], ["disk"])
            self.assertNotIn("favorites_only", guard.view())
            self.assertIn("этап «только избранные» выключен", settings.disk.note)

    def test_an_early_stage_switched_off_in_the_settings_while_it_is_on_ends(self) -> None:
        guard, usage, monitor = self.make(45 * GB, settings=self.EARLY)
        guard.tick()
        self.assertTrue(guard.favorites_only)
        guard.settings = DiskSettings()
        guard.tick()
        self.assertFalse(guard.favorites_only)
        self.assertEqual(monitor.calls[-2:-1], [("clear", "disk_favorites")])

    def test_a_failed_measurement_keeps_the_early_stage_too(self) -> None:
        guard, usage, monitor = self.make(45 * GB, settings=self.EARLY)
        guard.tick()
        usage.error = OSError("gone")
        guard.tick()
        self.assertTrue(guard.favorites_only)
        self.assertEqual(guard.view().get("stale"), True)

    def test_the_drive_measured_is_the_recordings_folder_or_its_root_while_it_is_not_made(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(drive_to_measure(Path(tmp)), Path(tmp))
            missing = Path(tmp) / "not" / "made"
            self.assertEqual(drive_to_measure(missing), Path(missing.anchor))

    # --- the thread ---
    def test_the_thread_measures_at_once_then_every_interval_and_is_a_daemon_with_a_name(self) -> None:
        # "At once": with an interval of 30 s the first measurement is still seen (the wait is for the observable fact, not a
        # fixed time), and no second one follows while the thread waits out the interval.
        slow, slow_usage, _slow_monitor = self.make(100 * GB, interval_seconds=30)
        slow.start()
        try:
            self.assertTrue(h.wait_until(lambda: len(slow_usage.asked) >= 1, 10), "measured before any interval passed")
            self.assertEqual(len(slow_usage.asked), 1)
            self.assertTrue(slow._thread.is_alive())
        finally:
            slow.stop()
        self.assertTrue(h.wait_until(lambda: not slow._thread.is_alive(), 10), "stop() cuts the long wait short")
        # "Every interval": with a short one the measurements keep coming.
        guard, usage, monitor = self.make(100 * GB, interval_seconds=0.05)
        guard.start()
        try:
            self.assertTrue(h.wait_until(lambda: len(usage.asked) >= 4, 10), usage.asked)
            thread = guard._thread
            self.assertEqual((thread.name, thread.daemon), ("disk-guard", True))
            usage.free = 5 * GB
            self.assertTrue(h.wait_until(lambda: guard.low, 10))
            self.assertEqual(monitor.calls[0], ("set", "disk", "мало места"))
        finally:
            guard.stop()
        self.assertTrue(h.wait_until(lambda: not guard._thread.is_alive(), 10), "stop() ends the loop")

    def test_the_interval_is_read_each_time(self) -> None:
        guard, usage, monitor = self.make(100 * GB, interval_seconds=0.05)
        guard.start()
        try:
            self.assertTrue(h.wait_until(lambda: len(usage.asked) >= 3, 3))
            guard.timing = dataclasses.replace(guard.timing, interval_seconds=60)  # (swapped after the construction)
            time.sleep(0.3)  # (the wait that was running ends; the next one is a minute long)
            looked = len(usage.asked)
            time.sleep(0.4)
            self.assertEqual(len(usage.asked), looked, "the new interval is used")
        finally:
            guard.stop()

    def test_a_measurement_stuck_on_a_dead_drive_blocks_nothing(self) -> None:
        release = threading.Event()
        entered = threading.Event()

        def hung(path):
            entered.set()
            release.wait(10)
            raise OSError("gone")

        guard = DiskGuard(DiskSettings(), FakeMonitor(), lambda: Path("Z:/"), usage=hung)  # type: ignore[arg-type]
        guard.start()
        try:
            self.assertTrue(entered.wait(3))
            began = time.monotonic()
            guard.stop()
            self.assertLess(time.monotonic() - began, 0.2, "stop() only sets an event")
            self.assertTrue(guard._thread.daemon, "and a daemon thread cannot hold the exit")
        finally:
            release.set()

    def test_a_slip_inside_a_look_does_not_kill_the_thread(self) -> None:
        calls = []

        def odd(path):
            calls.append(path)
            if len(calls) == 1:
                raise RuntimeError("not an OSError")
            return types.SimpleNamespace(free=100 * GB, total=500 * GB)

        guard = DiskGuard(DiskSettings(), FakeMonitor(), lambda: Path("D:/"), usage=odd, timing=DiskGuardTiming(interval_seconds=0.05))  # type: ignore[arg-type]
        with self.assertLogs("live_recorder", "ERROR"):
            guard.start()
            try:
                self.assertTrue(h.wait_until(lambda: len(calls) >= 3, 3), calls)
            finally:
                guard.stop()


class DiskGuardWithMonitorTests(TempFolder):
    """The guard and the real monitor: a recording is closed when the space falls and comes back when it returns."""

    def setUp(self) -> None:
        super().setUp()
        self.paths = h.paths(self.base)
        self.store = RoomStore(self.base / "rooms.json")
        self.room = Room("dg1", "Guarded")
        self.store.add(self.room)
        self.starts: list[float] = []

        def record(room, stream, stop, room_dir) -> int:
            self.starts.append(time.monotonic())
            stop.wait(30)
            return 1

        timing = h.quiet_monitor_timing(poll_seconds=0.2, recheck_after_recording_seconds=0.2, release_stagger_seconds=0.05)
        self.monitor = Monitor(self.store, self.paths, h.StubProbe(ProbeResult(True, object())), h.StubRecorder(record), Activity(self.paths), timing=timing)
        self.addCleanup(h.stop_monitor, self.monitor)
        self.usage = FakeUsage(100 * GB)
        self.guard = DiskGuard(DiskSettings(), self.monitor, lambda: self.paths.output_root, usage=self.usage)  # type: ignore[arg-type]

    def events(self) -> list[tuple[str, str]]:
        return [(room, text) for _stamp, room, text in self.monitor.recent_events(50)]

    def test_a_fall_closes_the_recording_a_rise_resumes_it(self) -> None:
        self.monitor.start()
        self.assertTrue(h.wait_until(lambda: self.monitor.stream_for(self.room) is not None, 5))
        self.usage.free = 10 * GB
        self.guard.tick()
        self.assertTrue(h.wait_until(lambda: self.monitor.status_for(self.room) == "пауза: мало места", 3), self.monitor.status_for(self.room))
        self.assertIsNone(self.monitor.stream_for(self.room))
        self.assertIn(("Диск", "мало места на диске: свободно 10.0 ГБ, записи приостановлены (закрыто: 1)"), self.events())
        self.usage.free = 25 * GB
        self.guard.tick()
        time.sleep(0.6)
        self.assertEqual(len(self.starts), 1, "25 GB is between the levels: still held")
        self.usage.free = 31 * GB
        self.guard.tick()
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2 and self.monitor.status_for(self.room) == "ЗАПИСЬ", 3), self.starts)
        self.assertIn(("Диск", "место освободилось: свободно 31.0 ГБ, записи возобновляются"), self.events())

    def test_low_space_at_the_start_holds_the_rooms_before_they_record(self) -> None:
        self.usage.free = 5 * GB
        self.guard.tick()  # (what the guard's first look does, before the monitor starts)
        self.monitor.start()
        self.assertTrue(h.wait_until(lambda: self.monitor.status_for(self.room) == "пауза: мало места", 3), self.monitor.status_for(self.room))
        time.sleep(0.4)
        self.assertEqual(self.starts, [])
        self.assertIn(("Диск", "мало места на диске: свободно 5.0 ГБ, записи приостановлены (закрыто: 0)"), self.events())


# ---- the pause-recording mode ---------------------------------------------------------------------------------------------


class HoldingMonitor(FakeMonitor):
    """A FakeMonitor that remembers which holds are on, and is slow enough for two threads to get in each other's way."""

    def __init__(self, delay: float = 0.0) -> None:
        super().__init__()
        self.holds: set[str] = set()
        self.delay = delay  # only a hold is slow: a release that comes after it can overtake it

    def set_hold(self, name: str, text: str, *, spare_favorites: bool = False) -> int:
        time.sleep(self.delay)
        self.holds.add(name)
        return super().set_hold(name, text, spare_favorites=spare_favorites)

    def clear_hold(self, name: str) -> None:
        self.holds.discard(name)
        super().clear_hold(name)


class PauseModeTests(TempFolder):
    def setUp(self) -> None:
        super().setUp()
        self.file = self.base / "data" / "recording_pause.json"
        self.monitor = HoldingMonitor()

    def mode(self) -> PauseMode:
        return PauseMode(self.file, self.monitor)  # type: ignore[arg-type]

    def test_no_file_is_the_normal_case_silent_and_not_paused(self) -> None:
        mode = self.mode()
        with self.assertNoLogs("live_recorder", "DEBUG"):
            self.assertFalse(mode.restore())
        self.assertEqual((mode.paused, self.monitor.calls), (False, []))

    def test_pausing_holds_writes_the_file_and_tells_the_feed(self) -> None:
        mode = self.mode()
        self.assertTrue(mode.set(True))
        self.assertTrue(mode.paused)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), {"paused": True})
        self.assertEqual(self.monitor.calls, [("set", "pause", "вручную"), ("event", "Запись", "запись приостановлена вручную")])
        self.assertEqual(sorted(path.name for path in self.file.parent.iterdir()), ["recording_pause.json"], "no half-written file is left")

    def test_the_same_switch_again_changes_nothing(self) -> None:
        mode = self.mode()
        mode.set(True)
        self.monitor.calls.clear()
        self.assertFalse(mode.set(True))
        self.assertEqual(self.monitor.calls, [])
        self.assertFalse(self.mode().set(False), "not paused: nothing to resume")

    def test_resuming_releases_the_hold_and_writes_false(self) -> None:
        mode = self.mode()
        mode.set(True)
        self.monitor.calls.clear()
        self.assertTrue(mode.set(False))
        self.assertFalse(mode.paused)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), {"paused": False})
        self.assertEqual(self.monitor.calls, [("clear", "pause"), ("event", "Запись", "запись возобновлена")])

    def test_a_pause_survives_a_restart_and_is_announced_at_the_start(self) -> None:
        self.mode().set(True)
        monitor = HoldingMonitor()
        again = PauseMode(self.file, monitor)  # type: ignore[arg-type]
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.assertTrue(again.restore())
        self.assertTrue(again.paused)
        self.assertEqual(monitor.holds, {"pause"})
        self.assertTrue(any("since the last run" in line for line in logged.output), logged.output)
        self.assertEqual(monitor.calls[-1], ("event", "Запись", "запись приостановлена вручную (с прошлого запуска)"))

    def test_a_resumed_pause_is_not_restored(self) -> None:
        mode = self.mode()
        mode.set(True)
        mode.set(False)
        monitor = HoldingMonitor()
        with self.assertNoLogs("live_recorder", "WARNING"):
            self.assertFalse(PauseMode(self.file, monitor).restore())  # type: ignore[arg-type]
        self.assertEqual(monitor.calls, [])

    def test_only_a_real_true_counts_and_a_damaged_file_is_not_a_pause_but_a_warning(self) -> None:
        self.file.parent.mkdir(parents=True)
        for text in ("{not json", "[]", "null", '{"paused": "true"}', '{"paused": 1}', '{"paused": null}', "{}", ""):
            self.file.write_text(text, encoding="utf-8")
            monitor = HoldingMonitor()
            with self.assertLogs("live_recorder", "WARNING") as logged:
                self.assertFalse(PauseMode(self.file, monitor).restore(), text)  # type: ignore[arg-type]
            self.assertEqual((monitor.calls, len(logged.output)), ([], 1), text)

    def test_a_file_that_cannot_be_written_still_pauses_and_says_so(self) -> None:
        blocker = self.base / "blocker"
        blocker.write_text("a file where the folder should be", encoding="utf-8")
        mode = PauseMode(blocker / "recording_pause.json", self.monitor)  # type: ignore[arg-type]
        with self.assertLogs("live_recorder", "WARNING") as logged:
            self.assertTrue(mode.set(True))
        self.assertTrue(mode.paused)
        self.assertEqual(self.monitor.holds, {"pause"})
        self.assertTrue(any("will not survive a restart" in line for line in logged.output), logged.output)

    def test_two_threads_pressing_at_once_leave_the_monitor_as_the_switch_says(self) -> None:
        self.monitor = HoldingMonitor(delay=0.01)
        mode = self.mode()

        def press(values) -> None:
            for value in values:
                mode.set(value)

        # On Windows an antivirus can make one of the 180 file replacements fail. PauseMode then warns ("cannot be written") and still
        # switches (that is its contract, see the test above), so the file is compared with the switch only in a round
        # where no write failed; the monitor and the switch must agree in every round, and they do not without the lock.
        failed_writes: list[str] = []

        class Watch(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if "cannot be written" in record.getMessage():
                    failed_writes.append(record.getMessage())

        watch = Watch(logging.WARNING)
        LOG.addHandler(watch)
        self.addCleanup(LOG.removeHandler, watch)
        for _round in range(6):
            failed_writes.clear()
            threads = [threading.Thread(target=press, args=([True, False] * 15,)), threading.Thread(target=press, args=([False, True] * 15,))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertFalse(any(thread.is_alive() for thread in threads), "both threads finished (no deadlock)")
            self.assertEqual(self.monitor.holds == {"pause"}, mode.paused, "the monitor and the switch agree")
            if not failed_writes:
                self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["paused"], mode.paused, "and so does the file")


class BackendPauseTests(TempFolder):
    def setUp(self) -> None:
        super().setUp()
        self.paths = h.paths(self.base)
        self.store = RoomStore(self.base / "rooms.json")
        for room in (Room("pz1", "Pause one"), Room("pz2", "Pause two"), Room("pzoff", "Parked", enabled=False)):
            self.store.add(room)
        self.starts: list[str] = []

        def record(room, stream, stop, room_dir) -> int:
            self.starts.append(room.key)
            stop.wait(30)
            return 1

        self.app = h.application(self.store, self.paths, probe=h.StubProbe(ProbeResult(True, object())), recorder=h.StubRecorder(record))
        self.app.monitor.timing = h.quiet_monitor_timing(poll_seconds=0.2, recheck_after_recording_seconds=0.2, release_stagger_seconds=0.05)
        self.backend = self.app.backend
        self.addCleanup(h.stop_monitor, self.app.monitor)

    def kinds(self) -> dict[str, str]:
        return {row["key"]: row["kind"] for row in self.backend.state()["rooms"]}

    def test_the_pause_closes_the_recordings_holds_the_rooms_and_shows_in_the_state(self) -> None:
        self.app.monitor.start()
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2, 5))
        self.assertEqual(self.backend.state()["hold"], {"paused": False, "disk_low": False, "reasons": []})
        message = self.backend.set_recording_paused(True)
        self.assertIn("приостановлена", message)
        self.assertTrue(h.wait_until(lambda: self.kinds().get("pz1") == "held" and self.kinds().get("pz2") == "held", 3), self.kinds())
        state = self.backend.state()
        self.assertEqual(state["hold"], {"paused": True, "disk_low": False, "reasons": ["вручную"]})
        self.assertEqual(state["summary"]["recording"], 0)
        self.assertEqual(self.kinds()["pzoff"], KIND_OFF)
        self.assertEqual({row["status"] for row in state["rooms"] if row["kind"] == "held"}, {"пауза: вручную"})

    def test_resuming_records_again_and_a_second_press_says_nothing_changed(self) -> None:
        self.app.monitor.start()
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2, 5))
        self.backend.set_recording_paused(True)
        self.assertEqual(self.backend.set_recording_paused(True), "Запись уже приостановлена")
        self.assertTrue(h.wait_until(lambda: self.kinds().get("pz1") == "held", 3))
        self.assertIn("возобновляется", self.backend.set_recording_paused(False))
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 4, 5), self.starts)
        self.assertEqual(self.backend.state()["hold"]["paused"], False)
        self.assertEqual(self.backend.set_recording_paused(False), "Запись и не была приостановлена")

    def test_only_a_real_boolean_is_accepted(self) -> None:
        for bad in ("true", "false", 1, 0, None, [], {"paused": True}):
            with self.assertRaises(ActionError) as caught:
                self.backend.set_recording_paused(bad)
            self.assertEqual(caught.exception.status, 400, bad)
        self.assertFalse(self.app.pause.paused)

    def test_once_the_exit_has_begun_the_switch_is_refused(self) -> None:
        self.backend.begin_shutdown()
        with self.assertRaises(ActionError) as caught:
            self.backend.set_recording_paused(True)
        self.assertEqual(caught.exception.status, 503)
        self.assertFalse(self.app.pause.paused)

    def test_a_backend_without_the_switch_says_so(self) -> None:
        bare = self.app.make_backend(pause=None, disk_guard=None)
        with self.assertRaises(ActionError) as caught:
            bare.set_recording_paused(True)
        self.assertEqual(caught.exception.status, 501)
        self.assertEqual(bare.state()["hold"], {"paused": False, "disk_low": False, "reasons": []})

    def test_a_room_started_during_the_pause_is_held_and_starts_when_it_ends(self) -> None:
        self.backend.set_recording_paused(True)
        self.app.monitor.start()
        self.backend.start_room("pzoff")  # the start button of a parked room
        self.assertTrue(h.wait_until(lambda: all(kind == "held" for key, kind in self.kinds().items()), 3), self.kinds())
        time.sleep(0.4)
        self.assertEqual(self.starts, [])
        self.backend.set_recording_paused(False)
        self.assertTrue(h.wait_until(lambda: sorted(self.starts) == ["pz1", "pz2", "pzoff"], 5), self.starts)

    def test_stop_all_and_start_all_during_a_pause_are_plain_switches_and_the_pause_stays(self) -> None:
        self.app.monitor.start()
        self.assertTrue(h.wait_until(lambda: len(self.starts) == 2, 5))
        self.backend.set_recording_paused(True)
        self.assertTrue(h.wait_until(lambda: self.kinds().get("pz1") == "held", 3))
        self.backend.bulk("stop")
        self.assertTrue(h.wait_until(lambda: all(kind == KIND_OFF for kind in self.kinds().values()), 3), self.kinds())
        self.assertTrue(self.backend.state()["hold"]["paused"], "stop-all does not touch the pause")
        self.backend.bulk("start")
        self.assertTrue(h.wait_until(lambda: all(kind == "held" for kind in self.kinds().values()), 3), self.kinds())
        self.assertEqual(len(self.starts), 2, "nothing records while paused")


class EarlyStageInTheProgramTests(TempFolder):
    """The early stage (favorites only) in the whole program: the guard, the monitor, the backend and the state together.
    Levels: the early stage begins below 50 GB and ends at 60; the reserve is 20 and ends at 30."""

    def setUp(self) -> None:
        super().setUp()
        self.paths = h.paths(self.base)
        self.store = RoomStore(self.base / "rooms.json")
        for room in (Room("esfav", "Star", favorite=True), Room("es1", "Plain one"), Room("es2", "Plain two"), Room("esoff", "Parked", enabled=False)):
            self.store.add(room)
        self.starts: list[str] = []

        def record(room, stream, stop, room_dir) -> int:
            self.starts.append(room.key)
            stop.wait(30)
            return 1

        self.usage = FakeUsage(100 * GB)
        settings = DiskSettings(min_free_gb=20, resume_margin_gb=10, favorites_only_free_gb=50)
        self.app = h.application(
            self.store, self.paths, probe=h.StubProbe(ProbeResult(True, object())), recorder=h.StubRecorder(record), disk=settings, disk_usage=self.usage,
        )
        self.app.monitor.timing = h.quiet_monitor_timing(poll_seconds=0.2, recheck_after_recording_seconds=0.2, release_stagger_seconds=0.05)
        self.backend, self.monitor, self.guard = self.app.backend, self.app.monitor, self.app.disk_guard
        self.addCleanup(h.stop_monitor, self.monitor)

    def tick(self, free: float) -> None:
        self.usage.free = int(free)
        self.guard.tick()
        self.backend.invalidate()

    def kinds(self) -> dict[str, str]:
        return {row["key"]: row["kind"] for row in self.backend.state()["rooms"]}

    def status(self, key: str) -> str:
        return next(row["status"] for row in self.backend.state()["rooms"] if row["key"] == key)

    def count(self, key: str) -> int:
        return self.starts.count(key)

    def start_recording(self) -> None:
        self.monitor.start()
        self.assertTrue(h.wait_until(lambda: sorted(self.starts) == ["es1", "es2", "esfav"], 5), self.starts)

    def events(self) -> list[str]:
        return [text for _stamp, room, text in self.monitor.recent_events(50) if room == "Диск"]

    def test_the_stages_follow_the_space_down_and_up(self) -> None:
        self.start_recording()
        self.tick(40 * GB)  # (a) the early stage: the others are closed, the favorite goes on
        self.assertTrue(h.wait_until(lambda: self.kinds().get("es1") == "held" and self.kinds().get("es2") == "held", 3), self.kinds())
        self.assertEqual((self.kinds()["esfav"], self.status("esfav")), ("recording", "ЗАПИСЬ"))
        self.assertEqual(self.status("es1"), "пауза: только избранные")
        self.assertEqual(self.events(), ["мало места, пишутся только избранные: свободно 40.0 ГБ, остальные комнаты ждут (закрыто: 2)"])
        state = self.backend.state()
        self.assertEqual(state["summary"]["recording"], 1)
        self.assertEqual((state["disk"]["favorites_only"], state["disk"]["favorites_only_below"], state["disk"]["favorites_only_resume"]), (True, 50 * GB, 60 * GB))
        self.assertEqual(state["hold"], {"paused": False, "disk_low": False, "reasons": ["только избранные"]}, "the early stage is not «записи приостановлены»")
        self.tick(55 * GB)  # (d) between the levels: no switching
        self.assertEqual(self.backend.state()["disk"]["favorites_only"], True)
        self.tick(10 * GB)  # (b) the reserve stops the favorite too
        self.assertTrue(h.wait_until(lambda: self.kinds().get("esfav") == "held", 3), self.kinds())
        self.assertEqual(self.status("esfav"), "пауза: мало места")
        self.assertTrue(self.backend.state()["hold"]["disk_low"])
        self.tick(35 * GB)  # (c) over the reserve and its margin, still under the early level
        self.assertTrue(h.wait_until(lambda: self.count("esfav") == 2, 3), self.starts)
        time.sleep(0.6)
        self.assertEqual((self.count("es1"), self.count("es2")), (1, 1), "the others wait for the early stage to end")
        self.assertEqual(self.status("es1"), "пауза: только избранные")
        self.tick(61 * GB)  # (g) everybody is back
        self.assertTrue(h.wait_until(lambda: self.count("es1") == 2 and self.count("es2") == 2, 3), self.starts)
        self.assertEqual(self.count("esfav"), 2, "the favorite was not closed again")
        self.assertEqual(self.monitor.hold_snapshot(), {})
        self.assertFalse(self.backend.state()["disk"]["favorites_only"])

    def test_a_star_taken_off_closes_the_recording_and_a_star_given_wakes_the_room(self) -> None:
        self.start_recording()
        self.tick(40 * GB)
        self.assertTrue(h.wait_until(lambda: self.kinds().get("es1") == "held", 3))
        self.backend.set_favorite(["esfav"], False)  # (e) through the one place where a star changes
        self.assertTrue(h.wait_until(lambda: self.kinds().get("esfav") == "held", 3), self.kinds())
        self.assertEqual(self.status("esfav"), "пауза: только избранные")
        self.backend.set_favorite(["es1"], True)
        self.assertTrue(h.wait_until(lambda: self.count("es1") == 2, 3), self.starts)
        self.assertEqual(self.kinds()["es1"], "recording")
        self.assertEqual((self.kinds()["es2"], self.count("es2")), ("held", 1))
        self.assertEqual(self.count("esfav"), 1, "and the room that lost its star is not recorded again")

    def test_start_all_during_the_stage_leaves_the_others_held(self) -> None:
        self.start_recording()
        self.tick(40 * GB)
        self.assertTrue(h.wait_until(lambda: self.kinds().get("es1") == "held", 3))
        self.backend.bulk("stop")
        self.assertTrue(h.wait_until(lambda: all(kind == KIND_OFF for kind in self.kinds().values()), 3), self.kinds())
        self.backend.bulk("start")
        self.assertTrue(h.wait_until(lambda: self.kinds().get("esfav") == "recording", 5), self.kinds())
        self.assertTrue(h.wait_until(lambda: all(self.kinds()[key] == "held" for key in ("es1", "es2", "esoff")), 3), self.kinds())
        time.sleep(0.4)
        self.assertEqual((self.count("es1"), self.count("es2"), self.count("esoff")), (1, 1, 0), "no start under the stage")
        self.assertEqual(self.count("esfav"), 2)

    def test_with_nobody_starred_nothing_is_held_and_the_feed_has_one_line(self) -> None:
        self.start_recording()
        self.backend.set_favorite(["esfav"], False)
        for free in (45, 44, 43):
            self.tick(free * GB)
        time.sleep(0.5)
        self.assertEqual(self.monitor.hold_snapshot(), {})
        self.assertEqual(sorted(self.starts), ["es1", "es2", "esfav"], "nobody was closed")
        self.assertEqual(self.events(), ["мало места, но избранных комнат нет: свободно 45.0 ГБ, этап «только избранные» не включён"])

    def test_the_state_of_a_guard_without_the_early_stage_has_no_trace_of_it(self) -> None:
        self.guard.settings = DiskSettings()
        self.backend.invalidate()
        disk = self.backend.state()["disk"]
        self.assertNotIn("favorites_only", disk)
        self.assertNotIn("favorites_only_below", disk)


class StateWithTheGuardTests(TempFolder):
    def test_the_disk_part_carries_the_levels_only_when_the_guard_is_on_and_the_hold_follows_the_guard(self) -> None:
        store = RoomStore(self.base / "rooms.json")
        store.add(Room("st1", "State one"))
        usage = FakeUsage(100 * GB)
        app = h.application(store, h.paths(self.base), probe=h.StubProbe(ProbeResult(True, object())), disk=DiskSettings(), disk_usage=usage)
        self.addCleanup(h.stop_monitor, app.monitor)
        disk = app.backend.state()["disk"]
        self.assertEqual((disk["reserve"], disk["resume"]), (20 * GB, 30 * GB))
        self.assertEqual(disk["warn_below"], 20 * GB, "with the guard on the page warns at its own reserve")
        self.assertIn("free", disk)
        self.assertNotIn("stale", disk)
        usage.free = 5 * GB
        app.disk_guard.tick()
        app.backend.invalidate()
        state = app.backend.state()
        self.assertEqual(state["hold"], {"paused": False, "disk_low": True, "reasons": ["мало места"]})
        usage.error = OSError("gone")
        app.disk_guard.tick()
        app.backend.invalidate()
        self.assertTrue(app.backend.state()["disk"]["stale"])
        off = h.application(store, h.paths(self.base))
        self.assertNotIn("reserve", off.backend.state()["disk"])
        self.assertEqual(off.backend.state()["disk"]["warn_below"], 20 * GB, "without the guard: the default reserve")
        self.addCleanup(h.stop_monitor, off.monitor)

    def test_a_room_on_air_that_is_held_is_a_held_room_not_a_recording_not_online_and_not_an_error(self) -> None:
        from live_recorder.streaming.monitor import STATUS_HELD, status_msg

        room = Room("cl1", "Classified")
        self.assertEqual(classify(room, status_msg(STATUS_HELD, reasons="мало места")), KIND_HELD)
        self.assertEqual(classify(room, status_msg(STATUS_HELD, reasons="мало места, вручную")), KIND_HELD)
        self.assertNotIn(KIND_HELD, KINDS_ONLINE)
        self.assertEqual(classify(Room("cl2", "Off", enabled=False), status_msg(STATUS_HELD, reasons="вручную")), KIND_OFF, "a room switched off stays off")


# ---- what the bot's feed makes of the guard's lines -----------------------------------------------------------------------


class DiskNoticeFeedTests(unittest.TestCase):
    def feed(self):
        events: list[tuple[datetime, str, str]] = []
        feed = NotificationFeed(types.SimpleNamespace(events_since=lambda moment: list(events)))  # type: ignore[arg-type]
        return feed, events

    def say(self, feed, events, *texts: str, throttle: float = 1800):
        events.clear()
        events.extend((datetime.now(), "Диск", text) for text in texts)
        return feed.next_message(True, BotTiming(notify_throttle_seconds=throttle))

    def test_the_first_low_space_line_after_the_start_always_reaches_the_owner(self) -> None:
        feed, events = self.feed()
        message = self.say(feed, events, "мало места на диске: свободно 9.0 ГБ, записи приостановлены (закрыто: 2)")
        self.assertEqual(message, "⚠️ <b>Диск</b>: мало места на диске: свободно 9.0 ГБ, записи приостановлены (закрыто: 2)")

    def test_a_second_one_inside_the_throttle_is_dropped_but_the_good_news_never_is(self) -> None:
        feed, events = self.feed()
        self.say(feed, events, "мало места на диске: свободно 9.0 ГБ, записи приостановлены (закрыто: 2)")
        self.assertIsNone(self.say(feed, events, "мало места на диске: свободно 8.0 ГБ, записи приостановлены (закрыто: 0)"))
        restored = self.say(feed, events, "место освободилось: свободно 31.0 ГБ, записи возобновляются")
        self.assertEqual(restored, "✅ <b>Диск</b>: место освободилось: свободно 31.0 ГБ, записи возобновляются")
        again = self.say(feed, events, "место освободилось: свободно 32.0 ГБ, записи возобновляются")
        self.assertIsNotNone(again, "never throttled")

    def test_the_early_stage_lines_are_trouble_with_a_throttle_of_their_own_and_the_return_is_good_news(self) -> None:
        feed, events = self.feed()
        first = self.say(feed, events, "мало места, пишутся только избранные: свободно 40.0 ГБ, остальные комнаты ждут (закрыто: 2)")
        self.assertEqual(first, "⚠️ <b>Диск</b>: мало места, пишутся только избранные: свободно 40.0 ГБ, остальные комнаты ждут (закрыто: 2)")
        self.assertIsNone(self.say(feed, events, "мало места, пишутся только избранные: свободно 39.0 ГБ, остальные комнаты ждут (закрыто: 0)"))
        reserve = self.say(feed, events, "мало места на диске: свободно 10.0 ГБ, записи приостановлены (закрыто: 1)")
        self.assertIsNotNone(reserve, "the reserve's line is not swallowed by the early stage's throttle")
        lonely = self.say(feed, events, "мало места, но избранных комнат нет: свободно 45.0 ГБ, этап «только избранные» не включён")
        self.assertIsNotNone(lonely)
        back = self.say(feed, events, "место освободилось: свободно 35.0 ГБ, записи возобновляются, но пока только у избранных")
        self.assertTrue(back.startswith("✅"))

    def test_the_other_lines_of_the_guard_and_the_pause_stay_quiet(self) -> None:
        feed, events = self.feed()
        self.assertIsNone(self.say(feed, events, "запись приостановлена вручную", "запись возобновлена"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
