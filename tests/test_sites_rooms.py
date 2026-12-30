"""The sites (bigo.tv, tango.me) at the level of a room: `sites.py`, what a typed link or id means (`parse_input`), the fields a
room has for Tango, how rooms.json keeps them, the import of existing folders, and the Windows limit of 260 characters for the
path of a recording of a Tango room. No network."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h

h.build_sandbox()

from live_recorder.core.paths import AppPaths  # noqa: E402
from live_recorder.rooms import Candidate, Room, RoomStore, import_existing_folders, parse_input  # noqa: E402
from live_recorder.sites import (  # noqa: E402
    SITE_BIGO, SITE_TANGO, TANGO_NAME_LIMIT, TANGO_PREFIX, SiteInfo, clean_display_name, link_for, site_info, site_of_id,
)
from live_recorder.streaming.recorder import SESSION_STAMP_FORMAT, session_paths  # noqa: E402

ACCOUNT = "DemoAccount01XXXXXXXXX"  # 22 characters of base64url, as a real account id
STREAM = "DemoStream01XXXXXXXXXX"
TANGO_ID = TANGO_PREFIX + ACCOUNT


class SitesTests(unittest.TestCase):
    def test_the_site_of_an_id_comes_from_its_shape(self) -> None:
        self.assertEqual(site_of_id(TANGO_ID), SITE_TANGO)
        self.assertEqual(site_of_id("TANGO-" + ACCOUNT), SITE_TANGO)
        for bigo in ("demo03", "demo02", "tango-short", TANGO_PREFIX + ACCOUNT + "x", TANGO_PREFIX + ACCOUNT[:-1], "tango-" + "a" * 21 + "."):
            with self.subTest(bigo):
                self.assertEqual(site_of_id(bigo), SITE_BIGO)

    def test_every_site_has_its_label_and_referer(self) -> None:
        self.assertEqual(site_info(SITE_BIGO), SiteInfo("bigo", "Bigo", "https://www.bigo.tv/"))
        self.assertEqual(site_info(SITE_TANGO), SiteInfo("tango", "Tango", "https://www.tango.me/"))
        self.assertEqual(site_info("unknown"), site_info(SITE_BIGO), "an unknown name is treated as the default site")

    def test_the_link_to_a_room(self) -> None:
        self.assertEqual(link_for("demo03"), "https://www.bigo.tv/demo03")
        self.assertEqual(link_for(TANGO_ID, "demostreamer01"), "https://www.tango.me/demostreamer01")
        self.assertEqual(link_for(TANGO_ID), "https://www.tango.me/", "no handle yet: the front page, not a made-up address")
        self.assertEqual(link_for(TANGO_ID, "a/b?c"), "https://www.tango.me/a%2Fb%3Fc", "a handle cannot change the shape of the address")
        self.assertEqual(link_for(TANGO_ID, "x", SITE_BIGO), f"https://www.bigo.tv/{TANGO_ID}", "a site given with the room wins over the shape")

    def test_clean_display_name(self) -> None:
        cases = {
            "Storm Tiger \U0001F42F": "Storm Tiger",  # emoji
            "\U0001F1FA\U0001F1E6 Анна \u2764\ufe0f": "Анна",  # flag, heart + variation selector
            "\U0001F469\u200d\U0001F469\u200d\U0001F467": "",  # a family of emoji joined with ZWJ: nothing is left
            "  a   b\t c\n": "a b c",  # white space collapsed
            "\uff21\uff4e\uff4e\uff41": "Anna",  # full-width letters: NFKC
            "\U0001D400\U0001D427\U0001D427\U0001D41A": "Anna",  # mathematical bold letters (outside the basic plane): NFKC
            "Anna\u200bK": "AnnaK",  # zero-width space (a format character)
            "$$$ Cash + more": "Cash more",  # currency and math signs are symbols
            "Dr. Who - 1 (live) _x_": "Dr. Who - 1 (live) _x_",  # punctuation stays
            "\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35": "\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35",  # Thai: combining marks are part of the letters
            "A\u0301": "\u00c1",  # composed by NFKC
            "\U00020000x": "x",  # a letter outside the basic plane has no place in a path
            "": "",
            "   ": "",
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(clean_display_name(text, 30), expected)

    def test_clean_display_name_cuts_to_the_limit_and_leaves_no_trailing_space(self) -> None:
        self.assertEqual(clean_display_name("x" * 50, 30), "x" * 30)
        self.assertEqual(clean_display_name("a" * 29 + " bbb", 30), "a" * 29)
        self.assertEqual(clean_display_name("abc", 0), "")
        self.assertEqual(clean_display_name("\U0001F42F" * 50 + "ab", 30), "ab", "the limit counts what is left, not what was typed")


class ParseInputTests(unittest.TestCase):
    def test_bigo_input_is_as_it_always_was(self) -> None:
        cases = {
            "demo03": "demo03",
            "  demo03 \n": "demo03",
            "https://www.bigo.tv/demo03/": "demo03",
            "http://bigo.tv/demo02": "demo02",
            "tango-short": "tango-short",  # not the shape of a Tango id: a Bigo id
            TANGO_PREFIX + ACCOUNT + "x": TANGO_PREFIX + ACCOUNT + "x",
            "tango.me.example": "tango.me.example",  # no slash: it is a plain id
        }
        for text, room_id in cases.items():
            with self.subTest(text):
                self.assertEqual(parse_input(text), Candidate(SITE_BIGO, "room", room_id, text.strip()))
        for text, message in {
            "": "Некорректный BIGO ID",
            "bigo.tv/demo03": "Некорректный BIGO ID",
            "ab": "Некорректный BIGO ID",
            "https://example.com/demo03": "Нужна ссылка на bigo.tv",
            "https://tango.me.evil.example/x": "Нужна ссылка на bigo.tv",  # not a tango.me host
            "https://eviltango.me/x": "Нужна ссылка на bigo.tv",
        }.items():
            with self.subTest(text), self.assertRaises(ValueError) as caught:
                parse_input(text)
            self.assertIn(message, str(caught.exception))

    def test_tango_input_is_told_from_the_text_alone(self) -> None:
        cases = {
            f"https://www.tango.me/stream/{STREAM}": ("stream", STREAM),
            f"https://tango.me/stream/{STREAM}?utm=1#x": ("stream", STREAM),
            f"http://m.tango.me/stream/{STREAM}/": ("stream", STREAM),
            f"www.tango.me/stream/{STREAM}": ("stream", STREAM),  # typed without https://
            f"TANGO.ME/STREAM/{STREAM}": ("stream", STREAM),
            "https://www.tango.me/demostreamer01": ("handle", "demostreamer01"),
            "https://www.tango.me/demostreamer01/": ("handle", "demostreamer01"),
            "tango.me/@Storm.Tiger_1": ("handle", "Storm.Tiger_1"),  # the case of a handle is kept as typed
            "https://m.tango.me/Storm?ref=share": ("handle", "Storm"),
            "tango:demostreamer01": ("handle", "demostreamer01"),
            "TANGO:@Storm": ("handle", "Storm"),
            "tango:  storm  ": ("handle", "storm"),
            "tango:tango.me/storm": ("handle", "storm"),
            f"tango:https://www.tango.me/stream/{STREAM}": ("stream", STREAM),
            TANGO_ID: ("account", ACCOUNT),
            "TANGO-" + ACCOUNT: ("account", ACCOUNT),  # the prefix in any case; the account id keeps its case
            f"tango:{TANGO_ID}": ("account", ACCOUNT),
            f"tango:@{TANGO_ID}": ("account", ACCOUNT),
        }
        for text, (kind, value) in cases.items():
            with self.subTest(text):
                self.assertEqual(parse_input(text), Candidate(SITE_TANGO, kind, value, text.strip()))

    def test_every_tango_me_address_that_is_not_understood_is_a_tango_error(self) -> None:
        for text in (
            "https://www.tango.me/", "https://www.tango.me", "tango.me", "m.tango.me/", "https://tango.me/?x=1",
            "https://www.tango.me/stream/", "https://www.tango.me/stream/short", f"https://www.tango.me/stream/{STREAM}/extra",
            "https://www.tango.me/live", "https://www.tango.me/Download", "https://www.tango.me/download/app",
            "https://m.tango.me/a/b", "https://www.tango.me/bad name", "https://www.tango.me/@",
            "https://sub.domain.tango.me/x/y/z",
        ):
            with self.subTest(text), self.assertRaises(ValueError) as caught:
                parse_input(text)
            self.assertIn("Tango", str(caught.exception))
            self.assertNotIn("bigo", str(caught.exception).lower(), "a tango.me address never gets the answer about bigo.tv")

    def test_a_malformed_tango_prefix_is_a_tango_error(self) -> None:
        for text in ("tango:", "tango:   ", "tango:a/b", "tango:bad name", "tango:@", "tango:https://example.com/x", "tango:" + "x" * 65):
            with self.subTest(text), self.assertRaises(ValueError) as caught:
                parse_input(text)
            self.assertIn("Tango", str(caught.exception))

    def test_what_a_candidate_needs(self) -> None:
        self.assertEqual((parse_input("demo03").needs_network, parse_input("demo03").room_id), (False, "demo03"))
        account = parse_input(TANGO_ID)
        self.assertEqual((account.needs_network, account.room_id), (False, TANGO_ID))
        for text in (f"https://www.tango.me/stream/{STREAM}", "tango:storm", "https://www.tango.me/storm"):
            with self.subTest(text):
                self.assertEqual((parse_input(text).needs_network, parse_input(text).room_id), (True, None))


class RoomTests(unittest.TestCase):
    def test_a_bigo_room_is_as_it_was(self) -> None:
        room = Room("demo03", "Bravo")
        self.assertEqual((room.site, room.site_name, room.site_label, room.handle), ("", SITE_BIGO, "Bigo", ""))
        self.assertEqual((room.key, room.remote_id, room.display_id, room.url), ("demo03", "demo03", "demo03", "https://www.bigo.tv/demo03"))
        self.assertEqual(room.folder_name, "Bravo demo03")
        self.assertEqual(room.to_dict(), {"id": "demo03", "name": "Bravo"})
        self.assertEqual(Room("demo03", "x", False, True).to_dict(), {"id": "demo03", "name": "x", "enabled": False, "favorite": True})

    def test_a_tango_room(self) -> None:
        room = Room(TANGO_ID, "Storm Tiger", handle="demostreamer01")
        self.assertEqual((room.site, room.site_name, room.site_label), (SITE_TANGO, SITE_TANGO, "Tango"))
        self.assertEqual(room.key, TANGO_ID.lower())
        self.assertEqual(room.remote_id, ACCOUNT)
        self.assertEqual(room.display_id, "@demostreamer01")
        self.assertEqual(room.url, "https://www.tango.me/demostreamer01")
        self.assertEqual(room.folder_name, f"Storm Tiger {TANGO_ID}", "the stable id ends the folder name: the scanner finds the room by it")
        self.assertEqual(room.to_dict(), {"id": TANGO_ID, "name": "Storm Tiger", "site": "tango", "handle": "demostreamer01"})

    def test_a_tango_room_without_a_handle_yet(self) -> None:
        room = Room(TANGO_ID, "")
        self.assertEqual((room.display_id, room.url, room.folder_name), (ACCOUNT, "https://www.tango.me/", TANGO_ID))
        self.assertEqual(room.to_dict(), {"id": TANGO_ID, "name": "", "site": "tango"}, "no handle key until there is a handle")

    def test_the_topic_title_of_a_bigo_room_is_its_folder_name(self) -> None:
        self.assertEqual(Room("demo03", "Bravo").topic_title, "Bravo demo03")
        self.assertEqual(Room("demo02", "").topic_title, "demo02")
        self.assertEqual(Room("Alpha", "Alpha").topic_title, Room("Alpha", "Alpha").folder_name)

    def test_the_topic_title_of_a_tango_room_is_its_nick_and_the_mark(self) -> None:
        room = Room(TANGO_ID, "Storm Tiger", handle="demostreamer01")
        self.assertEqual(room.topic_title, "demostreamer01 tango")
        self.assertNotIn(ACCOUNT, room.topic_title)
        self.assertIn(ACCOUNT, room.folder_name, "the folder keeps the id")

    def test_without_a_nick_the_topic_title_is_the_cleaned_name_then_the_start_of_the_id(self) -> None:
        self.assertEqual(Room(TANGO_ID, "Storm 🔥 Tiger").topic_title, "Storm Tiger tango")
        self.assertEqual(Room(TANGO_ID, "").topic_title, f"{ACCOUNT[:8]} tango")
        self.assertEqual(Room(TANGO_ID, "🔥🔥").topic_title, f"{ACCOUNT[:8]} tango", "a name of nothing but emoji is no name")
        self.assertNotIn(ACCOUNT, Room(TANGO_ID, "").topic_title)
        self.assertEqual(len(Room(TANGO_ID, "n" * 200).topic_title), 30 + len(" tango"), "a name is cut like the name of the folder")

    def test_a_topic_title_is_never_longer_than_telegram_allows_and_keeps_the_mark(self) -> None:
        title = Room(TANGO_ID, "x", handle="h" * 300).topic_title
        self.assertEqual(len(title), 128)
        self.assertTrue(title.endswith(" tango"))

    def test_a_nick_with_characters_telegram_refuses_in_a_title_is_cleaned(self) -> None:
        room = Room(TANGO_ID, "Storm Tiger", handle="storm\ntiger\x00x\u200dy\u202e z\t")
        self.assertEqual(room.topic_title, "storm tigerxy z tango")
        self.assertEqual(Room(TANGO_ID, "Storm Tiger", handle="\n\u200b\x00").topic_title, "Storm Tiger tango", "nothing left of the nick: the name")

    def test_the_limit_of_a_topic_title_is_counted_in_utf16_units(self) -> None:
        title = Room(TANGO_ID, "x", handle="\U0001F600" * 100).topic_title
        self.assertLessEqual(len(title.encode("utf-16-le")) // 2, 128)
        self.assertEqual(title, "\U0001F600" * 61 + " tango", "61 emoji of two units + 6 = 128")

    def test_a_tango_id_with_no_site_is_the_same_room_as_one_with_it(self) -> None:
        self.assertEqual(Room(TANGO_ID, "n"), Room(TANGO_ID, "n", site=SITE_TANGO))
        self.assertEqual(Room(TANGO_ID, "n").site, SITE_TANGO)
        self.assertEqual(Room(TANGO_ID, "n").to_dict(), Room(TANGO_ID, "n", site=SITE_TANGO).to_dict())

    def test_a_stored_site_wins_over_the_shape_of_the_id(self) -> None:
        room = Room(TANGO_ID, "n", site=SITE_BIGO)
        self.assertEqual((room.site_name, room.remote_id, room.display_id, room.url), (SITE_BIGO, TANGO_ID, TANGO_ID, f"https://www.bigo.tv/{TANGO_ID}"))
        self.assertEqual(room.to_dict(), {"id": TANGO_ID, "name": "n", "site": "bigo"})

    def test_a_site_that_does_not_fit_the_room_is_refused(self) -> None:
        for args, kwargs in ((("demo03", "n"), {"site": "tango"}), (("tango-short", "n"), {"site": "tango"}), (("demo03", "n"), {"site": "mars"})):
            with self.subTest(args, **kwargs), self.assertRaises(ValueError):
                Room(*args, **kwargs)

    def test_the_new_fields_come_last(self) -> None:
        self.assertEqual(Room("demo03", "n", False, True, "", "h").handle, "h")
        self.assertEqual(Room(TANGO_ID, "n", True, False, "tango", "h").site, "tango")


class RoomStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "rooms.json"

    def test_a_file_with_bigo_rooms_only_is_written_back_byte_for_byte(self) -> None:
        text = json.dumps(
            [{"id": "demo03", "name": "Анастасия"}, {"id": "demo02", "name": "", "enabled": False}, {"id": "Room_7", "name": "x", "favorite": True}],
            ensure_ascii=False, indent=2,
        ) + "\n"
        self.path.write_text(text, encoding="utf-8")  # (the same line endings as the program writes)
        before = self.path.read_bytes()
        store = RoomStore(self.path)
        store.save()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertTrue(all(room.site == "" and room.handle == "" for room in store.snapshot()))

    def test_a_tango_room_is_saved_with_its_site_and_handle_and_loaded_the_same(self) -> None:
        store = RoomStore(self.path)
        rooms = [Room("demo03", "A"), Room(TANGO_ID, "Storm", handle="storm-1"), Room(TANGO_PREFIX + "A" * 22, "", False, True)]
        for room in rooms:
            store.add(room)
        written = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(written[0], {"id": "demo03", "name": "A"})
        self.assertEqual(written[1], {"id": TANGO_ID, "name": "Storm", "site": "tango", "handle": "storm-1"})
        self.assertEqual(written[2], {"id": TANGO_PREFIX + "A" * 22, "name": "", "enabled": False, "favorite": True, "site": "tango"})
        self.assertEqual(RoomStore(self.path).snapshot(), rooms)

    def test_a_row_with_a_tango_id_and_no_site_is_a_tango_room(self) -> None:
        self.path.write_text(json.dumps([{"id": TANGO_ID, "name": "Old"}]), encoding="utf-8")
        room = RoomStore(self.path).snapshot()[0]
        self.assertEqual((room.site_name, room.handle, room.remote_id), (SITE_TANGO, "", ACCOUNT))

    def test_an_explicit_bigo_site_keeps_a_tango_looking_id_a_bigo_room(self) -> None:
        self.path.write_text(json.dumps([{"id": TANGO_ID, "name": "", "site": "bigo"}]), encoding="utf-8")
        store = RoomStore(self.path)
        self.assertEqual(store.snapshot()[0].site_name, SITE_BIGO)
        store.save()
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [{"id": TANGO_ID, "name": "", "site": "bigo"}])

    def test_the_new_keys_are_checked_like_the_others(self) -> None:
        for row in (
            {"id": "demo03", "handle": 5}, {"id": "demo03", "site": 1}, {"id": "demo03", "handle": None}, {"id": TANGO_ID, "site": ["tango"]},
            {"id": "demo03", "site": "mars"}, {"id": "demo03", "site": "tango"}, {"id": "tango-short", "site": "tango"},
        ):
            with self.subTest(row):
                self.path.write_text(json.dumps([row]), encoding="utf-8")
                with self.assertRaises(RuntimeError) as caught:
                    RoomStore(self.path)
                self.assertIn("rooms.json", str(caught.exception))

    def test_the_site_is_read_in_any_case_and_the_handle_is_stripped(self) -> None:
        self.path.write_text(json.dumps([{"id": TANGO_ID, "name": "n", "site": " Tango ", "handle": " storm "}]), encoding="utf-8")
        room = RoomStore(self.path).snapshot()[0]
        self.assertEqual((room.site, room.handle), ("tango", "storm"))

    def test_set_handle(self) -> None:
        store = RoomStore(self.path)
        store.add(Room("demo03", "A"))
        store.add(Room(TANGO_ID, "Storm"))
        self.assertTrue(store.set_handle(TANGO_ID.lower(), " storm-1 "))
        self.assertEqual(RoomStore(self.path).snapshot()[1].handle, "storm-1", "saved at once")
        self.assertEqual(store.snapshot()[1].name, "Storm", "nothing else changes")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))[1]["handle"], "storm-1")
        self.assertFalse(store.set_handle(TANGO_ID.lower(), "storm-1"), "the same handle is not a change")
        self.assertTrue(store.set_handle(TANGO_ID.lower(), "storm-2"))
        self.assertEqual(store.snapshot()[1].url, "https://www.tango.me/storm-2")
        self.assertFalse(store.set_handle(TANGO_ID.lower(), "  "), "an empty handle never erases the known one")
        self.assertEqual(store.snapshot()[1].handle, "storm-2")
        self.assertFalse(store.set_handle("demo03", "x"), "a Bigo room has no handle")
        self.assertFalse(store.set_handle("nobody", "x"))
        self.assertEqual(store.snapshot()[0], Room("demo03", "A"))

    def test_the_example_file_is_read_by_the_store_and_is_what_the_program_would_write(self) -> None:
        example = h.PROJECT / "rooms.example.json"
        self.path.write_bytes(example.read_bytes())  # a copy: the store must not touch the file of the project
        store = RoomStore(self.path)
        rooms = store.snapshot()
        self.assertEqual([(room.key, room.site_name) for room in rooms], [("demo01", SITE_BIGO), ("demo02", SITE_BIGO), (TANGO_ID.lower(), SITE_TANGO)])
        self.assertEqual(rooms[2].handle, "demostreamer01")
        self.assertTrue(all(room.enabled for room in rooms))
        store.save()
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), json.loads(example.read_text(encoding="utf-8")), "nothing is lost or added")

    def test_a_failed_save_leaves_the_handle_as_it_was(self) -> None:
        store = RoomStore(self.path)
        store.add(Room(TANGO_ID, "Storm"))
        self.path.with_suffix(".json.tmp").mkdir()  # the temporary file cannot be written
        with self.assertRaises(OSError):
            store.set_handle(TANGO_ID.lower(), "storm-1")
        self.assertEqual(store.snapshot()[0].handle, "")


class ImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "recordings"
        self.store = RoomStore(Path(self.tmp.name) / "rooms.json")

    def make(self, *names: str) -> None:
        for name in names:
            (self.root / name).mkdir(parents=True, exist_ok=True)

    def test_a_folder_of_a_tango_room_becomes_a_tango_room_offline(self) -> None:
        other = TANGO_PREFIX + "B" * 22
        shouting = "TANGO-" + "C" * 22
        self.make(f"Storm Tiger {TANGO_ID}", other, "Bravo demo03", f"Loud {shouting}")
        added = import_existing_folders(self.store, self.root)
        by_id = {room.room_id: room for room in added}
        self.assertEqual(set(by_id), {TANGO_ID, other, "demo03", TANGO_PREFIX + "C" * 22}, "the prefix is written the one way")
        self.assertEqual((by_id[TANGO_ID].site, by_id[TANGO_ID].name, by_id[TANGO_ID].handle), (SITE_TANGO, "Storm Tiger", ""))
        self.assertEqual((by_id[other].site, by_id[other].name), (SITE_TANGO, ""))
        self.assertEqual(by_id["demo03"].site, "")
        self.assertEqual(by_id[TANGO_ID].folder_name, f"Storm Tiger {TANGO_ID}", "the room finds its own folder again")
        saved = {row["id"]: row for row in json.loads(self.store.path.read_text(encoding="utf-8"))}
        self.assertEqual(saved[TANGO_ID].get("site"), "tango")
        self.assertEqual(import_existing_folders(self.store, self.root), [], "a second import finds nothing new")

    def test_a_tango_room_that_is_listed_is_kept_as_it_is(self) -> None:
        self.store.add(Room(TANGO_ID, "Own", handle="own-1"))
        self.make(f"Storm {TANGO_ID}")
        self.assertEqual(import_existing_folders(self.store, self.root), [])
        self.assertEqual(self.store.snapshot(), [Room(TANGO_ID, "Own", handle="own-1")])

    def test_a_folder_that_only_looks_like_it_is_a_bigo_room_as_before(self) -> None:
        self.make("Name tango-short", "tango.me", "x tango-" + "a" * 23)
        added = import_existing_folders(self.store, self.root)
        self.assertEqual(sorted(room.room_id for room in added), ["tango-" + "a" * 23, "tango-short", "tango.me"])
        self.assertTrue(all(room.site_name == SITE_BIGO for room in added))


class PathLengthTests(unittest.TestCase):
    """The name of a room is in the path of a recording three times (the room's folder, the session's folder and the part file),
    and Windows stops at 260 characters (without long paths). The name of a Tango room is capped for this reason."""

    LIMIT = 255  # a few characters below 260: the number of the part, a temporary suffix of ffmpeg, a longer recordings folder

    def longest_path(self, room: Room) -> Path:
        paths = AppPaths(Path("C:/live"))  # the recordings folder is the default one, `recordings` next to main.py
        self.assertEqual(paths.output_root, Path("C:/live/recordings"))
        stamp = datetime(2026, 12, 31, 23, 59, 59).strftime(SESSION_STAMP_FORMAT)
        session_dir, pattern = session_paths(room, paths.room_dir(room), stamp)
        return session_dir / (pattern.name % 999)  # the real names: the folder of the room, of the session, the part file

    def test_a_tango_room_with_the_longest_name_fits(self) -> None:
        self.assertEqual(TANGO_NAME_LIMIT, 30)
        for name in ("W" * TANGO_NAME_LIMIT, "Ж" * TANGO_NAME_LIMIT, "ab cd " * 5, clean_display_name("\U0001F42F" + "Я" * 40, TANGO_NAME_LIMIT)):
            self.assertLessEqual(len(name), TANGO_NAME_LIMIT)
            with self.subTest(name):
                path = self.longest_path(Room(TANGO_ID, name, handle="h" * 40))
                self.assertLessEqual(len(str(path)), self.LIMIT, f"{len(str(path))}: {path}")

    def test_the_limit_is_what_keeps_the_path_short(self) -> None:
        # Not a goal in itself: a longer name would break the limit, so the cap must not be raised without looking at the path.
        path = self.longest_path(Room(TANGO_ID, "W" * (TANGO_NAME_LIMIT + 10)))
        self.assertGreater(len(str(path)), self.LIMIT)

    def test_the_names_of_a_session_are_what_the_recorder_always_made(self) -> None:
        room = Room("demo03", "Bravo")
        folder = Path("rec") / "Bravo demo03"
        session_dir, pattern = session_paths(room, folder, "2026.01.02-03.04.05")
        self.assertEqual(session_dir, folder / "Bravo demo03-2026.01.02-03.04.05")
        self.assertEqual(pattern, session_dir / "Bravo demo03-2026.01.02-03.04.05-part%03d.mp4")
        device = Room("nul", "")
        self.assertEqual(session_paths(device, Path("rec"), "s")[0].name, "_nul-s", "a device name is made safe, as before")


if __name__ == "__main__":
    unittest.main(verbosity=1)
