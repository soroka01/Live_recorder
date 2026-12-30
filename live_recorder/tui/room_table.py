"""The table of rooms of the dashboard: its columns, the order of the rows, and the cells of a row."""
from __future__ import annotations

from rich.text import Text
from textual.widgets import DataTable
from textual.widgets.data_table import CellDoesNotExist

from ..backend import Backend
from ..core.vocabulary import KIND_OFF
from ..i18n import tr
from ..rooms import Room, RoomStore
from ..sites import SITE_TANGO
from ..state import classify
from ..streaming.monitor import Monitor
from .formats import status_text

STATUS_COLUMN_WIDTH = 26
SITE_MARKS = {SITE_TANGO: "T"}  # in front of the name of a room of that site; Bigo (the first site) has none


class RoomTable(DataTable):
    """One row per room (the row key is the room's key), in the order of the site and the bot."""

    def __init__(self, store: RoomStore, monitor: Monitor, backend: Backend, **kwargs) -> None:
        super().__init__(cursor_type="row", zebra_stripes=True, **kwargs)
        self.store = store
        self.monitor = monitor
        self.backend = backend
        self.add_column(tr("STATUS"), key="status", width=STATUS_COLUMN_WIDTH)
        self.add_column(tr("ROOM"), key="name")
        self.add_column("ID", key="id", width=24)
        self.add_column(tr("UPDATED"), key="updated", width=12)

    def _row_cells(self, room: Room) -> tuple[Text, str]:
        changed = self.monitor.changed_at_for(room)
        status = self.monitor.status_for(room)
        if classify(room, status) == KIND_OFF:
            # switched off by hand: shown as such at once, even while its last check is still finishing
            return Text("■  " + tr("switched off"), style="#6f7f91"), changed.strftime("%H:%M:%S") if changed else "—"
        return status_text(status), changed.strftime("%H:%M:%S") if changed else "—"

    @staticmethod
    def _name_cell(room: Room) -> Text:
        """The name of the room (a Text: no markup in names); a room of another site than Bigo starts with its mark, `T ` for Tango."""
        name = room.name or room.room_id
        return Text(f"{SITE_MARKS[room.site_name]} {name}") if room.site_name in SITE_MARKS else Text(name)

    def ordered_rooms(self) -> list[Room]:
        """The rooms in the order of the site and the bot: the longest broadcast first, then by how recently they were on air."""
        order = {key: index for index, key in enumerate(self.backend.room_order())}  # memory only: this runs on the UI thread
        return sorted(self.store.snapshot(), key=lambda room: order.get(room.key, len(order)))

    def cursor_key(self) -> str | None:
        """The key of the room under the cursor; None when the table is empty."""
        try:
            return self.coordinate_to_cell_key(self.cursor_coordinate).row_key.value
        except CellDoesNotExist:
            return None

    def rebuild(self) -> None:
        """Fill the table again from the store; the cursor stays on its room."""
        cursor_row = self.cursor_row
        selected = self.cursor_key()
        rooms = self.ordered_rooms()
        self.clear()
        for room in rooms:
            status, updated = self._row_cells(room)
            self.add_row(status, self._name_cell(room), room.display_id, updated, key=room.key)
        if self.row_count:
            row = next((index for index, room in enumerate(rooms) if room.key == selected), None)  # the cursor stays on its room
            self.move_cursor(row=min(cursor_row, self.row_count - 1) if row is None else row)

    def refresh_cells(self) -> bool:
        """The tick: update the cells in place. Returns True when the rows themselves were out of date and were rebuilt."""
        rooms = self.ordered_rooms()
        if [row.key.value for row in self.ordered_rows] != [room.key for room in rooms]:  # a room came, went or changed its place
            self.rebuild()
            return True
        for room in rooms:
            status, updated = self._row_cells(room)
            try:
                self.update_cell(room.key, "status", status)
                self.update_cell(room.key, "id", room.display_id)  # a Tango handle that was found out after the row was made
                self.update_cell(room.key, "updated", updated)
            except Exception:
                self.rebuild()
                break
        return False
