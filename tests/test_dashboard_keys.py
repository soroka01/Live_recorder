"""Hot keys with Caps Lock / Shift and the Russian layout, selection by row key, markup in room names."""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h
from harness import settle

SANDBOX = h.build_sandbox()

from live_recorder.rooms import Room, RoomStore  # noqa: E402
from live_recorder.tui.screens import AddRoomScreen, ConfirmScreen  # noqa: E402
from live_recorder.tui.app import LiveRecorderApp  # noqa: E402

TMP = Path(tempfile.mkdtemp())
PATHS = h.paths(TMP)


async def main() -> None:
    store = RoomStore(TMP / "rooms.json")
    store.add(Room("aaa111", "Anna [vip]"))     # markup-looking names must be shown as they are
    store.add(Room("bbb222", "Bob [/x] [b]"))   # and `[/x]` would raise in a markup parser
    store.add(Room("ccc333", "Cat"))
    app = LiveRecorderApp(h.application(store, PATHS))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, 0.3)
        table = app.table
        assert table.row_count == 3
        cell = table.get_cell_at((1, 1))
        assert str(cell) == "Bob [/x] [b]", cell

        # Latin capitals (Caps Lock) and the Russian layout, both cases
        for key in ("A", "ф", "Ф"):
            await pilot.press(key)
            await settle(pilot, 0.3)
            assert isinstance(app.screen, AddRoomScreen), f"{key!r} did not open the add dialog: {app.screen}"
            await pilot.press("escape")
            await settle(pilot, 0.3)
        await pilot.press("Q")
        await settle(pilot, 0.3)
        assert isinstance(app.screen, ConfirmScreen), "capital Q asks to quit"
        await pilot.press("escape")
        await settle(pilot, 0.3)

        # the selection follows the row key, not a position in a list that may already be different
        await pilot.press("down")
        await settle(pilot, 0.3)
        assert app._selected_room().room_id == "bbb222"
        store.remove(Room("aaa111", ""))  # removed elsewhere; the table has not caught up yet
        selected = app._selected_room()
        assert selected is not None and selected.room_id == "bbb222", "still the room under the cursor"
        store.remove(Room("bbb222", ""))
        assert app._selected_room() is None, "its row is stale: no other room may be taken instead"
        await settle(pilot, 0.8)
        assert app.table.row_count == 1

        # a shortcut does nothing while a dialog is open
        await pilot.press("a")
        await settle(pilot, 0.3)
        assert isinstance(app.screen, AddRoomScreen)
        await pilot.press("S")
        await settle(pilot, 0.3)
        assert isinstance(app.screen, AddRoomScreen), "a modal dialog keeps the keys"
        await pilot.press("escape")
        await settle(pilot, 0.3)
    print("DASHBOARD KEYS OK")


asyncio.run(main())
