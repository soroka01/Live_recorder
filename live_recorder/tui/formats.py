"""Text for the dashboard: pure functions, nothing here touches a widget."""
from __future__ import annotations

from rich.markup import escape
from rich.text import Text

from ..core.vocabulary import (
    STATE_DISABLED,
    STATE_ERROR,
    STATE_NOT_CONFIGURED,
    STATE_OFFLINE,
    STATE_STARTING,
    STATE_STOPPED,
    STATE_UNAUTHORIZED,
)
from ..delivery.views import UploadView
from ..i18n import default_language, localize, status_key, tr
from ..streaming.monitor import (
    STATUS_CHECKING,
    STATUS_CLOSING,
    STATUS_ERROR,
    STATUS_HELD,
    STATUS_NO_STREAM,
    STATUS_OFFLINE,
    STATUS_PRIVATE,
    STATUS_RECORDING,
)

PROGRESS_BAR_WIDTH = 12
# The same letter keys on the Russian layout, so the shortcuts work without switching it.
RUSSIAN_KEYS = {
    "ф": "add_room",  # i18n: keep
    "к": "check_selected",  # i18n: keep
    "ш": "import_rooms",  # i18n: keep
    "щ": "open_recordings",  # i18n: keep
    "г": "send_backlog",  # i18n: keep
    "й": "request_quit",  # i18n: keep
    "и": "open_stream",  # i18n: keep
    "ы": "start_room",  # i18n: keep
    "ч": "stop_room",  # i18n: keep
    "ц": "open_site",  # i18n: keep
    "з": "toggle_pause",  # i18n: keep
}


def status_text(status: object) -> Text:
    """A room's status as one coloured cell of the table. The status is judged by its template (`status_key`), the words are in
    the program's language (the console has no viewer of its own); the column is `STATUS_COLUMN_WIDTH` wide: keep the words short."""
    key = status_key(status)
    if key == STATUS_RECORDING:
        return Text("●  " + tr(STATUS_RECORDING), style="bold #ff4f87")
    if key == STATUS_CLOSING:
        return Text("…  " + tr("closing recording"), style="bold #ffb454")
    if key == STATUS_NO_STREAM:
        return Text("●  " + tr("ONLINE · NO HLS"), style="bold #ffb454")
    if key == STATUS_PRIVATE:
        return Text("●  " + tr(STATUS_PRIVATE), style="bold #ffb454")
    if key == STATUS_OFFLINE:
        return Text("○  " + tr(STATUS_OFFLINE), style="#6f7f91")
    if key == STATUS_CHECKING:
        return Text("·  " + tr("checking…"), style="#6cc8ff")
    words = localize(status, default_language())
    if key == STATUS_ERROR:
        return Text("!  " + words, style="bold #ff6b6b", overflow="ellipsis")
    if key == STATUS_HELD:  # on air, not recorded: a hold is on (the disk is low, or the user paused)
        return Text("·  " + words, style="#ffb454", overflow="ellipsis")
    return Text("·  " + words, style="#9aa8b7", overflow="ellipsis")


def telegram_bar(view: UploadView) -> tuple[str, str]:
    """(css class, markup) for the Telegram status panel; only characters present in legacy console fonts."""
    note = escape(view.note)
    if view.state == STATE_DISABLED:
        return "warn", tr("Telegram: upload is off{note}. Recordings pile up on disk.", note=" · " + note if note else "")
    if view.state == STATE_NOT_CONFIGURED:
        return "bad", tr("Telegram × not configured{note}. Recordings pile up on disk.", note=": " + note if note else "")
    if view.state == STATE_UNAUTHORIZED:
        return "bad", tr("Telegram × not signed in to the account. Restart the program and sign in with the QR code.")
    if view.state == STATE_ERROR:
        return "bad", tr("Telegram × {note}", note=note)
    if view.state == STATE_STARTING:
        return "warn", tr("Telegram … connecting")
    if view.state == STATE_OFFLINE:
        return "warn", tr("Telegram … no connection, reconnecting… {note}", note=note).rstrip()
    if view.state == STATE_STOPPED:
        return "warn", tr("Telegram: stopped")
    premium = " (Premium)" if view.premium else ""
    group = tr(" → “{group}”", group=escape(view.group)) if view.group else ""
    head = f"[b]Telegram[/b] ● {escape(view.account)}{premium}{group}"
    if view.delete_mode:
        head += tr("  [#ffb454]· files are deleted from disk after upload[/]")
    parts = [tr("to upload {count}", count=view.pending + view.uploading), tr("uploaded {count}", count=view.uploaded)]
    if view.delete_mode:
        parts.append(tr("deleted from disk {count}", count=view.deleted))
    if view.uncertain:
        parts.append(tr("[#ffb454]unconfirmed {count}[/]", count=view.uncertain))
    if view.failed:
        parts.append(tr("[#ff6b6b]errors {count}[/]", count=view.failed))
    if view.cut_off:
        parts.append(tr("[dim]cut off {count}[/dim]", count=view.cut_off))
    if view.backlog:
        parts.append(tr("[#6cc8ff]backlog {count} (U)[/]", count=view.backlog))
    lines = [head, "   ".join(parts)]
    if view.transfers:
        first = view.transfers[0]
        filled = round(first.fraction * PROGRESS_BAR_WIDTH)
        speed = tr(" {speed:.1f} MB/s", speed=first.speed / 1e6) if first.speed else ""
        more = tr("  [dim]+ {more} more[/dim]", more=len(view.transfers) - 1) if len(view.transfers) > 1 else ""
        lines.append(
            tr(
                "[b]Uploading[/b] {name} {bar} {percent:.0f}%{speed}{more}",
                name=escape(first.name), bar="█" * filled + "░" * (PROGRESS_BAR_WIDTH - filled), percent=first.fraction * 100,
                speed=speed, more=more,
            )
        )
    return "ok", "\n".join(lines)
