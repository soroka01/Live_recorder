"""The settings window: the whitelist, the checks before a write, the atomic write that keeps the file's own form, the secrets that never
leave config.json. The routes and the page are in test_web.py."""
from __future__ import annotations

import copy
import dataclasses
import json
import logging
import math
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder.core.logging_setup import LOG  # noqa: E402
from live_recorder.core.settings import AppSettings  # noqa: E402
from live_recorder.core.settings_editor import BOM, SettingsEditor, SettingsRefused, SettingsTiming  # noqa: E402
from live_recorder.core.settings_schema import FORBIDDEN_KEYS, SETTING_FIELDS, SETTING_GROUPS  # noqa: E402

TRAP_TOKEN = "TRAP_TOKEN_123"
TRAP_HASH = "TRAP_HASH_456"


def trap_document() -> dict:
    """A config.json with made-up secrets: they must never come out of the editor, in an answer or in the log."""
    return {
        "output_root": "D:/trap/recordings",
        "auth": {"chrome_cookies": False},
        "telegram": {
            "enabled": True, "chat_id": -1001234567890, "api_id": 12345, "api_hash": TRAP_HASH, "session_path": "data/telegram",
            "auto_create_topics": True, "upload_limit_bytes": 2_000_000_000, "min_file_mb": 2.5, "min_duration_seconds": 60,
            "workers": 2, "parallel_parts": 8, "max_attempts": 5, "delete_after_upload": False,
        },
        "web": {"enabled": True, "host": "127.0.0.1", "port": 8765, "open_browser": False, "max_previews": 8, "preview_clip_seconds": 8},
        "bot": {"enabled": True, "token": f"123456789:{TRAP_TOKEN}_{'x' * 20}", "owner_id": 42, "notify": True},
        "disk": {"min_free_gb": 20, "resume_margin_gb": 10},
        "tango": {"enabled": True},
        "my_notes": {"keep": ["Привет", 1, None, 2.5], "empty": {}},
    }


def dumped(document: dict, *, newline: str = "\r\n", final: bool = True, bom: bool = False, indent: int | str = 2) -> bytes:
    text = json.dumps(document, indent=indent, ensure_ascii=False).replace("\n", newline) + (newline if final else "")
    return (BOM if bom else b"") + text.encode("utf-8")


def quiet_timing() -> SettingsTiming:
    return SettingsTiming(replace_attempts=4, replace_pause_seconds=0)


class EditorCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "config.json"
        self.sleeps: list[float] = []
        self.editor = SettingsEditor(self.path, timing=quiet_timing(), sleep=self.sleeps.append)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def put(self, document: dict | None = None, **form) -> bytes:
        data = dumped(document if document is not None else trap_document(), **form)
        self.path.write_bytes(data)
        return data

    def field(self, key: str) -> dict:
        return next(f for g in self.editor.describe()["groups"] for f in g["fields"] if f["key"] == key)

    def save(self, changes: dict) -> dict:
        return self.editor.save(self.editor.describe()["version"], changes)

    def refused(self, changes: object, status: int = 400, version: str | None = None) -> SettingsRefused:
        before = self.path.read_bytes() if self.path.exists() else None
        with self.assertRaises(SettingsRefused) as caught:
            self.editor.save(self.editor.describe()["version"] if version is None else version, changes)
        self.assertEqual(caught.exception.status, status, str(caught.exception))
        self.assertEqual(self.path.read_bytes() if self.path.exists() else None, before, "a refused save writes nothing")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json"] if before is not None else [], "no temporary file is left")
        self.assertNotIn(TRAP_TOKEN, str(caught.exception))
        self.assertNotIn(TRAP_HASH, str(caught.exception))
        return caught.exception


class TableTests(unittest.TestCase):
    def test_the_whitelist_is_the_agreed_set_and_holds_no_forbidden_key(self) -> None:
        keys = {f.key for f in SETTING_FIELDS}
        self.assertEqual(len(keys), len(SETTING_FIELDS), "a key once")
        self.assertEqual(keys, {
            "disk.min_free_gb", "disk.resume_margin_gb", "disk.favorites_only_free_gb",
            "telegram.workers", "telegram.parallel_parts", "telegram.min_duration_seconds", "telegram.min_file_mb", "telegram.max_attempts",
            "telegram.auto_create_topics", "telegram.delete_after_upload",
            "web.max_previews", "web.preview_clip_seconds", "web.preview_refresh_minutes", "web.open_browser",
            "auth.chrome_cookies", "bot.notify", "tango.enabled", "language",
        })
        self.assertEqual(keys & FORBIDDEN_KEYS, set())
        for secret in ("bot.token", "telegram.api_hash", "telegram.api_id", "telegram.chat_id", "output_root", "web.port", "web.host"):
            self.assertIn(secret, FORBIDDEN_KEYS)
        self.assertEqual({f.key for f in SETTING_FIELDS if f.risky}, {"telegram.delete_after_upload", "tango.enabled"})
        self.assertEqual({f.group for f in SETTING_FIELDS}, {group for group, _ in SETTING_GROUPS})

    def test_every_bound_of_the_table_is_what_the_loader_takes(self) -> None:
        """The loader's own answer is the judge: a value inside the table's bounds is taken as it is, one just outside is not."""
        base = trap_document()
        for field in SETTING_FIELDS:
            if field.kind in ("bool", "choice"):  # (a choice has no bounds: its options are tested in test_i18n)
                continue
            inside = [field.minimum + (1 if field.min_exclusive else 0), field.maximum]
            for value in inside:
                document = copy.deepcopy(base)
                if field.key == "disk.favorites_only_free_gb":
                    document["disk"]["min_free_gb"] = 0.5  # (the early stage sits above the reserve)
                    value = max(value, 1)
                document[field.section][field.name] = value
                settings = AppSettings.from_document(document)
                self.assertEqual(field.note(settings), "", f"{field.key}={value}")
                self.assertTrue(math.isclose(field.read(settings), value, abs_tol=1e-4), f"{field.key}={value} -> {field.read(settings)}")
            self.assertEqual(field.check(inside[0]), inside[0])
            self.assertEqual(field.check(inside[1]), inside[1])
            outside = [field.maximum + 1, field.minimum - 1 if not field.min_exclusive else field.minimum]
            for value in outside:
                with self.assertRaises(ValueError, msg=f"{field.key}={value}"):
                    field.check(value)


class DescribeTests(EditorCase):
    def test_the_window_shows_the_effective_values_the_defaults_and_nothing_secret(self) -> None:
        self.put()
        answer = self.editor.describe()
        text = json.dumps(answer, ensure_ascii=False)
        for secret in (TRAP_TOKEN, TRAP_HASH, "D:/trap", "-1001234567890", "my_notes", "Привет"):
            self.assertNotIn(secret, text)
        self.assertEqual([g["id"] for g in answer["groups"]], [g for g, _ in SETTING_GROUPS])
        self.assertEqual({f["key"] for g in answer["groups"] for f in g["fields"]}, {f.key for f in SETTING_FIELDS})
        self.assertTrue(answer["exists"])
        self.assertEqual(answer["problem"], "")
        self.assertFalse(answer["restart_pending"])
        self.assertEqual(self.field("disk.min_free_gb")["value"], 20)
        self.assertEqual(self.field("telegram.workers")["value"], 2)
        self.assertEqual(self.field("telegram.min_file_mb")["value"], 2.5)
        self.assertEqual(self.field("auth.chrome_cookies")["value"], False)
        self.assertEqual(self.field("web.max_previews")["value"], 8)
        absent = self.field("web.preview_refresh_minutes")
        self.assertEqual((absent["value"], absent["default"]), (3, 3), "a key that is not in the file is shown with its default")
        self.assertEqual(self.field("disk.favorites_only_free_gb")["default"], 0)
        self.assertEqual(self.field("telegram.parallel_parts")["default"], 8)
        self.assertEqual(self.field("telegram.min_file_mb")["default"], 2)
        for key in ("telegram.delete_after_upload", "tango.enabled"):
            self.assertTrue(self.field(key)["risky"])
        cookies = self.field("auth.chrome_cookies")
        self.assertEqual((cookies["default"], cookies["risky"]), (False, False), "off unless asked for; the switch is not a dangerous one")
        for fact in ("bigo.tv", "bigolive.tv", "bigo.sg", "needLogin", "в память", "Chrome должен быть закрыт"):
            self.assertIn(fact, cookies["hint"])
        meta = self.field("disk.resume_margin_gb")
        self.assertEqual((meta["min"], meta["min_exclusive"], meta["unit"], meta["type"]), (0, True, "ГБ", "float"))
        self.assertTrue(all(f["editable"] for g in answer["groups"] for f in g["fields"]))

    def test_the_answer_is_what_the_loader_gives(self) -> None:
        document = trap_document()
        document["disk"] = {"min_free_gb": "20"}  # a string: the loader takes the default and complains
        document["web"]["max_previews"] = 99  # the loader clamps it
        self.put(document)
        self.assertEqual(self.field("disk.min_free_gb")["value"], 20)
        self.assertEqual(self.field("web.max_previews")["value"], 10)
        self.assertEqual(self.field("disk.min_free_gb")["value"], AppSettings.load(self.path).disk.min_free_gb)

    def test_no_file_shows_the_defaults_and_blocks_what_needs_a_telegram_section(self) -> None:
        answer = self.editor.describe()
        self.assertEqual((answer["exists"], answer["version"], answer["problem"]), (False, "missing", ""))
        self.assertEqual(self.field("disk.min_free_gb")["value"], 20)
        self.assertTrue(self.field("disk.min_free_gb")["editable"])
        blocked = self.field("telegram.workers")
        self.assertFalse(blocked["editable"])
        self.assertIn("config.json", blocked["blocked"])
        self.assertFalse(self.field("bot.notify")["editable"])

    def test_a_file_that_cannot_be_read_blocks_everything(self) -> None:
        self.path.write_bytes(b'{"disk": ')
        answer = self.editor.describe()
        self.assertIn("config.json", answer["problem"])
        self.assertFalse(any(f["editable"] for g in answer["groups"] for f in g["fields"]))
        self.refused({"disk.min_free_gb": 30}, 409)

    def test_a_bot_that_is_off_cannot_have_its_notifications_changed_here(self) -> None:
        document = trap_document()
        document["bot"]["enabled"] = False
        self.put(document)
        self.assertFalse(self.field("bot.notify")["editable"])
        self.refused({"bot.notify": False})
        document["bot"]["enabled"] = True
        self.put(document)
        self.assertTrue(self.field("bot.notify")["editable"])

    def test_the_telegram_settings_wait_for_a_working_telegram_section(self) -> None:
        document = trap_document()
        del document["telegram"]["chat_id"]  # the loader switches the uploads off: their values are not in the settings
        self.put(document)
        self.assertFalse(self.field("telegram.workers")["editable"])
        self.refused({"telegram.workers": 3})
        document["telegram"]["enabled"] = False
        self.put(document)
        self.assertTrue(self.field("telegram.workers")["editable"], "a switched-off section is still parsed")


class SaveTests(EditorCase):
    def test_the_file_keeps_its_form_when_only_a_value_changes(self) -> None:
        for newline in ("\r\n", "\n"):
            for final in (True, False):
                for bom in (False, True):
                    with self.subTest(newline=newline, final=final, bom=bom):
                        document = trap_document()
                        self.put(document, newline=newline, final=final, bom=bom)
                        result = self.save({"disk.min_free_gb": 30, "web.open_browser": True})
                        document["disk"]["min_free_gb"] = 30
                        document["web"]["open_browser"] = True
                        self.assertEqual(self.path.read_bytes(), dumped(document, newline=newline, final=final, bom=bom))
                        self.assertEqual(result["values"], {"disk.min_free_gb": 30, "web.open_browser": True})
                        self.assertTrue(result["restart_needed"])
                        self.assertEqual(result["version"], self.editor.describe()["version"])

    def test_the_indent_of_the_file_is_kept(self) -> None:
        for indent in (4, "\t"):
            with self.subTest(indent=indent):
                document = trap_document()
                self.put(document, indent=indent)
                self.save({"disk.resume_margin_gb": 15})
                document["disk"]["resume_margin_gb"] = 15
                self.assertEqual(self.path.read_bytes(), dumped(document, indent=indent))

    def test_the_other_keys_secrets_and_unknown_sections_come_through_untouched(self) -> None:
        document = trap_document()
        original = self.put(document)
        self.save({"telegram.workers": 3, "tango.enabled": False})
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        expected = copy.deepcopy(document)
        expected["telegram"]["workers"] = 3
        expected["tango"]["enabled"] = False
        self.assertEqual(saved, expected)
        self.assertEqual(list(saved), list(document), "the order of the sections")
        for section in document:
            self.assertEqual(list(saved[section]) if isinstance(saved[section], dict) else None, list(document[section]) if isinstance(document[section], dict) else None)
        changed = {line for line in self.path.read_bytes().split(b"\r\n")} ^ {line for line in original.split(b"\r\n")}
        self.assertLessEqual(len(changed), 4, "only the two lines changed")
        self.assertIn(TRAP_HASH.encode(), self.path.read_bytes())
        self.assertIn("Привет".encode(), self.path.read_bytes(), "text is not escaped")

    def test_a_missing_key_is_added_at_the_end_of_its_section_and_a_missing_section_at_the_end_of_the_file(self) -> None:
        document = trap_document()
        self.put(document)
        self.save({"web.preview_refresh_minutes": 5, "disk.favorites_only_free_gb": 40})
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(list(saved["web"])[-1], "preview_refresh_minutes")
        self.assertEqual(list(saved["disk"]), ["min_free_gb", "resume_margin_gb", "favorites_only_free_gb"])
        del document["tango"]
        document["a_last_one"] = 1
        self.put(document)
        self.save({"tango.enabled": False})
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(list(saved)[-1], "tango")
        self.assertEqual(saved["tango"], {"enabled": False})

    def test_no_file_means_a_new_one_with_only_what_was_changed(self) -> None:
        result = self.save({"disk.min_free_gb": 30})
        self.assertEqual(self.path.read_bytes(), b'{\r\n  "disk": {\r\n    "min_free_gb": 30\r\n  }\r\n}\r\n')
        self.assertEqual(result["values"], {"disk.min_free_gb": 30})
        self.assertEqual(AppSettings.load(self.path).disk.min_free_gb, 30)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json"])

    def test_a_section_that_is_null_is_made_an_object(self) -> None:
        document = trap_document()
        document["tango"] = None
        self.put(document)
        self.save({"tango.enabled": False})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["tango"], {"enabled": False})

    def test_a_section_that_is_not_an_object_is_refused(self) -> None:
        document = trap_document()
        document["auth"] = "yes"
        self.put(document)
        self.refused({"auth.chrome_cookies": True})

    def test_values_that_are_already_in_the_file_are_not_a_change(self) -> None:
        self.put()
        self.assertIn("Нечего сохранять", str(self.refused({"disk.min_free_gb": 20})))
        self.save({"disk.min_free_gb": 20, "disk.resume_margin_gb": 12})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["disk"], {"min_free_gb": 20, "resume_margin_gb": 12})

    def test_what_is_saved_is_what_the_loader_gives(self) -> None:
        self.put()
        changes = {
            "disk.min_free_gb": 35.5, "disk.resume_margin_gb": 12, "disk.favorites_only_free_gb": 60, "telegram.workers": 4, "telegram.parallel_parts": 16,
            "telegram.min_duration_seconds": 90, "telegram.min_file_mb": 0.5, "telegram.max_attempts": 7, "telegram.auto_create_topics": False,
            "telegram.delete_after_upload": True, "web.max_previews": 3, "web.preview_clip_seconds": 0, "web.preview_refresh_minutes": 2.5,
            "web.open_browser": True, "auth.chrome_cookies": True, "bot.notify": False, "tango.enabled": False, "language": "ru",
        }
        self.assertEqual(set(changes), {f.key for f in SETTING_FIELDS}, "every setting is saved here")
        self.save(changes)
        settings = AppSettings.load(self.path)
        self.assertEqual(settings.notes(), [])
        for field in SETTING_FIELDS:
            self.assertEqual(field.read(settings), changes[field.key], field.key)
            self.assertEqual(self.field(field.key)["value"], changes[field.key])

    def test_the_restart_flag_is_set_by_a_save_and_only_by_a_save(self) -> None:
        self.put()
        self.assertFalse(self.editor.restart_pending)
        self.refused({"bot.token": "x"})
        self.assertFalse(self.editor.restart_pending)
        self.assertFalse(self.editor.describe()["restart_pending"])
        result = self.save({"disk.min_free_gb": 25})
        self.assertTrue(result["restart_pending"])
        self.assertTrue(self.editor.restart_pending)
        self.assertTrue(self.editor.describe()["restart_pending"])
        self.assertFalse(SettingsEditor(self.path).restart_pending, "a flag of this run only")

    def test_the_log_gets_one_line_with_the_keys_and_the_old_and_new_values_and_no_secret(self) -> None:
        self.put()
        records: list[logging.LogRecord] = []

        class Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler, level = Collect(), LOG.level
        LOG.addHandler(handler)
        LOG.setLevel(logging.DEBUG)
        try:
            self.save({"disk.min_free_gb": 30, "tango.enabled": False})
            self.refused({"bot.token": TRAP_TOKEN})
            self.refused({"disk.min_free_gb": "x" + TRAP_HASH})
        finally:
            LOG.removeHandler(handler)
            LOG.setLevel(level)
        lines = [record.getMessage() for record in records]
        self.assertEqual(lines, ["Settings saved: disk.min_free_gb 20 → 30, tango.enabled true → false"])
        self.assertFalse(any(TRAP_TOKEN in line or TRAP_HASH in line for line in lines))


class RefusalTests(EditorCase):
    def test_forbidden_and_unknown_keys_are_refused_and_the_file_is_not_touched(self) -> None:
        self.put()
        for key in sorted(FORBIDDEN_KEYS):
            with self.subTest(key=key):
                refusal = self.refused({key: "x" if key != "web.port" else 9000})
                self.assertIn("нельзя менять", str(refusal))
                self.assertEqual(refusal.key, key)
                self.refused({"disk.min_free_gb": 31, key: 1})  # (next to a good one it spoils the whole save)
        for key in ("nope", "disk.nope", "disk", "", "a.b.c", "DISK.min_free_gb", "disk.min_free_gb ", "__proto__.x", "tango", "my_notes.keep"):
            with self.subTest(key=key):
                self.assertIn("Неизвестный", str(self.refused({key: 1})))

    def test_the_shape_of_the_changes(self) -> None:
        self.put()
        for changes in (None, {}, [], "disk.min_free_gb", [["disk.min_free_gb", 1]], 5):
            with self.subTest(changes=changes):
                self.refused(changes)

    def test_types_and_bounds(self) -> None:
        self.put()
        numbers = [f for f in SETTING_FIELDS if f.kind not in ("bool", "choice")]
        for field in SETTING_FIELDS:
            wrong: list = ["5", None, [], {}, "true"]
            if field.kind == "bool":
                wrong += [0, 1, 1.0, "false"]
            elif field.kind == "choice":
                wrong += [0, 1, True, "de", "RU", " ru", ""]
            else:
                wrong += [True, False, float("nan"), float("inf"), -float("inf"), 10**400]
                wrong += [field.maximum + 1, field.minimum - 1 if not field.min_exclusive else field.minimum]
                if field.kind == "int":
                    wrong += [1.5, 2.0]
            for value in wrong:
                with self.subTest(key=field.key, value=value):
                    self.refused({field.key: value})
        self.assertTrue(numbers)

    def test_a_body_with_nan_and_infinity_as_the_browser_could_send_it(self) -> None:
        self.put()
        body = json.loads('{"changes": {"disk.min_free_gb": NaN, "disk.resume_margin_gb": Infinity}}')
        for key, value in body["changes"].items():
            self.refused({key: value})

    def test_the_rules_between_the_disk_values(self) -> None:
        self.put()  # reserve 20
        self.refused({"disk.favorites_only_free_gb": 20})
        self.refused({"disk.favorites_only_free_gb": 15})
        self.save({"disk.favorites_only_free_gb": 21})
        self.assertEqual(self.field("disk.favorites_only_free_gb")["value"], 21)
        self.refused({"disk.min_free_gb": 21}, 400)  # the early stage would be at the reserve
        self.refused({"disk.min_free_gb": 0}, 400)  # no guard, but an early stage on top of it
        self.refused({"disk.min_free_gb": 50})
        self.save({"disk.min_free_gb": 10, "disk.favorites_only_free_gb": 12})
        self.save({"disk.min_free_gb": 50, "disk.favorites_only_free_gb": 0})
        self.save({"disk.min_free_gb": 0})
        self.refused({"disk.favorites_only_free_gb": 5})  # (reserve is 0 now)
        self.refused({"disk.resume_margin_gb": 0})
        self.refused({"disk.resume_margin_gb": -1})
        self.save({"disk.resume_margin_gb": 0.5})
        self.assertEqual(AppSettings.load(self.path).disk.note, "")

    def test_a_file_changed_after_the_window_read_it_is_not_overwritten(self) -> None:
        original = self.put()
        seen = self.editor.describe()["version"]
        self.put(trap_document() | {"disk": {"min_free_gb": 99}})  # edited by hand meanwhile
        edited = self.path.read_bytes()
        self.assertNotEqual(edited, original)
        refusal = self.refused({"disk.resume_margin_gb": 12}, 409, version=seen)
        self.assertIn("обновите окно", str(refusal))
        self.assertEqual(self.field("disk.min_free_gb")["value"], 99, "a fresh read sees the hand edit")
        self.save({"disk.resume_margin_gb": 12})
        self.refused({"disk.resume_margin_gb": 13}, 409, version=seen)
        for version in ("", "x", "missing", "0-0"):
            self.refused({"disk.resume_margin_gb": 14}, 409, version=version)

    def test_an_edit_with_the_same_time_and_size_is_a_change_too(self) -> None:
        self.put({"disk": {"min_free_gb": 20}})
        before = self.path.stat()
        seen = self.editor.describe()["version"]
        self.put({"disk": {"min_free_gb": 30}})
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = self.path.stat()
        self.assertEqual((after.st_mtime_ns, after.st_size), (before.st_mtime_ns, before.st_size))
        self.refused({"disk.min_free_gb": 40}, 409, version=seen)

    def test_a_file_that_appears_or_disappears_is_a_change_too(self) -> None:
        seen = self.editor.describe()["version"]
        self.assertEqual(seen, "missing")
        self.put()
        self.refused({"disk.min_free_gb": 30}, 409, version=seen)
        seen = self.editor.describe()["version"]
        self.path.unlink()
        self.refused({"disk.min_free_gb": 30}, 409, version=seen)

    def test_a_save_twice_in_a_row_with_the_same_version_saves_once(self) -> None:
        self.put()
        version = self.editor.describe()["version"]
        self.editor.save(version, {"disk.min_free_gb": 30})
        saved = self.path.read_bytes()
        with self.assertRaises(SettingsRefused) as caught:
            self.editor.save(version, {"disk.min_free_gb": 30})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.path.read_bytes(), saved)

    def test_two_saves_at_the_same_moment_one_wins_and_the_other_is_told_so(self) -> None:
        self.put()
        version = self.editor.describe()["version"]
        results: list[object] = []
        gate = threading.Barrier(2)

        def attempt(value: int) -> None:
            gate.wait()
            try:
                results.append(self.editor.save(version, {"disk.min_free_gb": value}))
            except SettingsRefused as exc:
                results.append(exc.status)

        threads = [threading.Thread(target=attempt, args=(value,)) for value in (30, 40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(r if isinstance(r, int) else 200 for r in results), [200, 409])
        self.assertIn(json.loads(self.path.read_text(encoding="utf-8"))["disk"]["min_free_gb"], (30, 40))

    def test_the_loader_has_the_last_word(self) -> None:
        """A table that is wider than the loader (here: 0 previews, which the loader raises to 1) is caught before the write."""
        self.put()
        loose = tuple(dataclasses.replace(f, minimum=0) if f.key == "web.max_previews" else f for f in SETTING_FIELDS)
        editor = SettingsEditor(self.path, fields=loose, timing=quiet_timing(), sleep=self.sleeps.append)
        before = self.path.read_bytes()
        with self.assertRaises(SettingsRefused) as caught:
            editor.save(editor.describe()["version"], {"web.max_previews": 0})
        self.assertIn("Загрузчик", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), before)
        broken = trap_document()
        broken["web"] = "nope"
        self.put(broken)
        self.refused({"web.max_previews": 3})


class WriteTests(EditorCase):
    def test_a_replace_that_is_refused_leaves_the_old_file_and_no_temporary_file(self) -> None:
        original = self.put()
        version = self.editor.describe()["version"]
        with mock.patch("os.replace", side_effect=PermissionError("held by an editor")) as replace:
            with self.assertRaises(SettingsRefused) as caught:
                self.editor.save(version, {"disk.min_free_gb": 30})
        self.assertEqual(replace.call_count, 4)
        self.assertEqual(caught.exception.status, 423)
        self.assertIn("занят другой программой", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json"])
        self.assertFalse(self.editor.restart_pending)

    def test_a_short_refusal_is_tried_again(self) -> None:
        self.put()
        version = self.editor.describe()["version"]
        real = os.replace
        calls: list[int] = []

        def flaky(source, target):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("the editor holds it")
            real(source, target)

        with mock.patch("os.replace", side_effect=flaky):
            self.editor.save(version, {"disk.min_free_gb": 30})
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(self.sleeps), 2)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["disk"]["min_free_gb"], 30)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json"])

    def test_another_error_of_the_disk_is_reported_and_cleaned_up(self) -> None:
        original = self.put()
        version = self.editor.describe()["version"]
        with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(SettingsRefused) as caught:
                self.editor.save(version, {"disk.min_free_gb": 30})
        self.assertEqual(caught.exception.status, 500)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json"])

    def test_the_temporary_file_is_beside_the_config_and_no_backup_is_made(self) -> None:
        self.put()
        seen: list[str] = []
        real = os.replace

        def spy(source, target):
            seen.append(Path(source).parent.samefile(Path(target).parent) and Path(source).name)
            real(source, target)

        with mock.patch("os.replace", side_effect=spy):
            self.save({"disk.min_free_gb": 30})
        self.assertTrue(seen[0].startswith("config.json.") and seen[0].endswith(".tmp"), seen)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json"], "no backup copy of a file that holds secrets")

    def test_a_hand_edit_between_the_check_and_the_replace_is_caught(self) -> None:
        self.put()
        version = self.editor.describe()["version"]
        states = self.editor._state
        calls: list[int] = []

        def late_edit():
            calls.append(1)
            if len(calls) == 2:  # the second look at the file is the one just before the replace (the first is the save's own read)
                self.path.write_bytes(dumped({"disk": {"min_free_gb": 7}}))
            return states()

        with mock.patch.object(self.editor, "_state", side_effect=late_edit):
            with self.assertRaises(SettingsRefused) as caught:
                self.editor.save(version, {"disk.min_free_gb": 30})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"disk": {"min_free_gb": 7}})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json"])


class FromDocumentTests(unittest.TestCase):
    def test_from_document_is_what_load_does_with_the_same_content(self) -> None:
        documents: list[tuple[str, dict | str | None]] = [
            ("missing", None), ("empty", {}), ("full", trap_document()), ("broken", "{nope"), ("list", "[1]"),
            ("quoted", {"web": {"enabled": "false"}, "auth": {"chrome_cookies": 1}, "tango": {"enabled": None}}),
            ("disk", {"disk": {"min_free_gb": "x", "resume_margin_gb": 0, "favorites_only_free_gb": 5}}),
            ("no telegram chat", {"telegram": {"enabled": True}}), ("bot", {"bot": {"enabled": True, "token": "PUT_BOT_TOKEN"}}),
            ("sections", {"disk": 1, "tango": 2, "web": [], "bot": 3, "telegram": 4, "auth": 5}),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for name, content in documents:
                with self.subTest(name):
                    path = Path(folder) / f"{name}.json"
                    if content is not None:
                        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
                    loaded = AppSettings.load(path)
                    if isinstance(content, dict):
                        direct = AppSettings.from_document(content, path.name)
                    elif content is None:
                        direct = AppSettings.from_document({}, path.name, missing=True)
                    else:
                        problem = loaded.uploads.note
                        direct = AppSettings.from_document({}, path.name, problem)
                    self.assertEqual(direct, loaded)
                    self.assertEqual(direct.notes(), loaded.notes())
            self.assertEqual(AppSettings.from_document({}), AppSettings.from_document({}, "config.json", ""))


class ApplicationTests(unittest.TestCase):
    def test_the_application_builds_one_editor_over_the_settings_file_and_hands_it_to_the_site(self) -> None:
        from live_recorder.rooms import RoomStore

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            paths = h.paths(base)
            application = h.application(RoomStore(base / "rooms.json"), paths)
            self.assertEqual(application.settings_editor.path, paths.settings_file)
            self.assertEqual(paths.settings_file, base / "config.json")
            made: dict = {}

            def factory(settings, backend, settings_editor=None):
                made["editor"] = settings_editor
                return mock.Mock(start=lambda: None)

            web = h.application(
                RoomStore(base / "rooms2.json"), paths, web=dataclasses.replace(AppSettings().web, enabled=True), web_factory=factory,
            )
            web.start_web()
            self.assertIs(made["editor"], web.settings_editor)


if __name__ == "__main__":
    unittest.main()
