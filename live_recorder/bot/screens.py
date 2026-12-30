"""What the bot shows: pure functions, state in, text and buttons out. Nothing here talks to Telegram or to the program."""
from __future__ import annotations

import hashlib
import html
import re
import time
from datetime import datetime
from typing import Any

from ..core.vocabulary import (
    KIND_CHECKING,
    KIND_CLOSING,
    KIND_ERROR,
    KIND_FINISHED,
    KIND_HELD,
    KIND_NO_STREAM,
    KIND_OFF,
    KIND_OFFLINE,
    KIND_RECORDING,
    KIND_STOPPED,
    KINDS_ONLINE,
    KINDS_RECORDED,
    STATE_DISABLED,
    STATE_ERROR,
    STATE_NOT_CONFIGURED,
    STATE_OFFLINE,
    STATE_READY,
    STATE_STARTING,
    STATE_STOPPED,
    STATE_UNAUTHORIZED,
)
from ..i18n import mark, tr
from ..sizes import size_text as fmt_size
from ..streaming.monitor import STATUS_PRIVATE

PAGE_SIZE = 8
MESSAGE_LIMIT = 4000  # Telegram allows 4096 characters in a message
CAPTION_LIMIT = 1000  # and 1024 in a photo caption

KIND_EMOJI = {
    KIND_RECORDING: "🔴", KIND_CLOSING: "🟠", KIND_NO_STREAM: "🟡", KIND_CHECKING: "⚪", KIND_OFFLINE: "⚫", KIND_FINISHED: "⚫",
    KIND_ERROR: "⚠️", KIND_STOPPED: "⏹", KIND_OFF: "💤", KIND_HELD: "⏸",
}
PRIVATE_LABEL = STATUS_PRIVATE  # the label of a paid Tango show (the `private` flag of a state row), instead of the label of its kind
KIND_LABEL = {  # templates, shown with tr(): the owner reads them in the language of the program
    KIND_RECORDING: mark("recording in progress"), KIND_CLOSING: mark("closing recording"), KIND_NO_STREAM: mark("online, no stream available"),
    KIND_CHECKING: mark("checking"), KIND_OFFLINE: mark("offline"), KIND_FINISHED: mark("broadcast ended"), KIND_ERROR: mark("error"),
    KIND_STOPPED: mark("stopped"), KIND_OFF: mark("monitoring off"), KIND_HELD: mark("on air, recording paused"),
}
FILTERS = [
    ("a", mark("All"), lambda row: True),
    ("r", mark("Recording"), lambda row: row["kind"] in KINDS_RECORDED),
    ("o", mark("Online"), lambda row: row["kind"] in KINDS_ONLINE),
    ("f", mark("Off"), lambda row: row["kind"] == KIND_OFF),
    ("e", mark("Errors"), lambda row: row["kind"] == KIND_ERROR),
]
UPLOAD_STATE_LABEL = {
    STATE_DISABLED: mark("upload off"), STATE_NOT_CONFIGURED: mark("not configured"), STATE_STARTING: mark("connecting…"),
    STATE_OFFLINE: mark("no connection"), STATE_UNAUTHORIZED: mark("not signed in"), STATE_ERROR: mark("error"), STATE_STOPPED: mark("stopped"),
}


def help_text() -> str:
    return tr(
        "<b>Live Recorder — bot</b>\n\n"
        "/panel — control panel (one message with buttons)\n"
        "/rooms — list of rooms\n"
        "/add <i>bigo.tv / tango.me link or ID</i> [name] — add a room "
        "(Tango: a profile link tango.me/name or tango:name; a link to the broadcast itself stops working when the broadcast ends)\n"
        "/mute and /unmute — turn notifications off and on\n\n"
        "The bot replies to the owner only."
    )


def kind_label(row: dict[str, Any]) -> str:
    """The status of a room card: PRIVATE for a paid show, else the words of its kind (the raw status of a kind that has none)."""
    if row.get("private"):
        return tr(PRIVATE_LABEL)
    template = KIND_LABEL.get(row["kind"])
    return tr(template) if template is not None else row["status"]


def filter_label(rule: tuple) -> str:
    _code, label, _test = rule
    return tr(label)


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


_BROKEN_END = re.compile(r"(&[#\w]{0,10}|<[^>]*)$")


def fit(text: str, limit: int = MESSAGE_LIMIT) -> str:
    """The text cut to Telegram's limit at a line end (else at a space), never inside an entity or a tag."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for separator in ("\n", " "):
        position = cut.rfind(separator)
        if position > limit // 2:
            cut = cut[:position]
            break
    return _BROKEN_END.sub("", cut)


def key_hash(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]


def fmt_dur(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def telegram_line(uploads: dict[str, Any]) -> str:
    state = uploads.get("state", "")
    if state == STATE_READY:
        group = tr(" → “{group}”", group=esc(uploads["group"])) if uploads.get("group") else ""
        extra = [tr("to upload {count}", count=uploads["pending"] + uploads["uploading"]), tr("uploaded {count}", count=uploads["uploaded"])]
        if uploads.get("uncertain"):
            extra.append(tr("unconfirmed {count}", count=uploads["uncertain"]))
        if uploads.get("failed"):
            extra.append(tr("errors {count}", count=uploads["failed"]))
        return f"📤 {esc(uploads.get('account', ''))}{group}\n      {' · '.join(extra)}"
    template = UPLOAD_STATE_LABEL.get(state)
    return tr("📤 Telegram: {state}", state=tr(template) if template is not None else state)


def render_home(state: dict[str, Any], notify: bool, now: float | None = None) -> tuple[str, list[list[dict[str, str]]]]:
    now = time.time() if now is None else now
    summary = state["summary"]
    rows = state["rooms"]  # in the order the backend gives (the longest broadcast first), like the site
    lines = [
        "<b>Live Recorder</b>" + (tr(" · ⏹ shutting down") if state.get("shutting_down") else ""),
        tr("🔴 recording <b>{recording}</b> · online <b>{online}</b> · rooms <b>{total}</b>",
           recording=summary["recording"], online=summary["online"], total=summary["total"])
        + (tr(" · off <b>{off}</b>", off=summary["off"]) if summary["off"] else ""),
        telegram_line(state["uploads"]),
    ]
    disk = state.get("disk") or {}
    hold = state.get("hold") or {}  # (an answer without it: no guard, no pause)
    if disk.get("free") is not None:
        lines.append(tr("💾 {size} free", size=fmt_size(disk["free"])))
    if hold.get("disk_low"):
        goes_on = tr(", it will continue when {size} is free", size=fmt_size(disk["resume"])) if disk.get("resume") else ""
        lines.append(tr("⚠️ Low disk space: recording is paused{goes_on}", goes_on=goes_on))
    elif disk.get("favorites_only"):  # (the early stage: not "paused", the favorites go on)
        goes_on = (tr(", the others will continue when {size} is free", size=fmt_size(disk["favorites_only_resume"]))
                   if disk.get("favorites_only_resume") else "")
        lines.append(tr("⚠️ Low disk space: only favorite rooms are recorded{goes_on}", goes_on=goes_on))
    if hold.get("paused"):
        lines.append(tr("⏸ Recording is paused manually (uploading to Telegram continues)"))
    held = [row for row in rows if row["kind"] == KIND_HELD]
    if held:
        lines.append(tr("⏸ on air but not recorded: <b>{count}</b>", count=len(held)))
    live = [row for row in rows if row["kind"] in KINDS_ONLINE]
    if live:
        lines.append("")
        for row in live[:12]:
            detail = ""
            if row["recording"] and row["recording"].get("started"):
                detail = f" · {fmt_dur(now - row['recording']['started'])}"
                if row["recording"].get("part_bytes"):
                    detail += tr(" · part {size}", size=fmt_size(row["recording"]["part_bytes"]))
            elif row.get("private"):
                detail = f" · {tr(PRIVATE_LABEL)}"
            elif row["kind"] == KIND_NO_STREAM:
                detail = tr(" · no stream available")
            lines.append(f"{KIND_EMOJI[row['kind']]} {esc(row['name'])}{detail}")
        if len(live) > 12:
            lines.append(tr("… and {more} more", more=len(live) - 12))
    errors = [row for row in rows if row["kind"] == KIND_ERROR]
    if errors:
        lines.append("")
        lines.extend(f"⚠️ {esc(row['name'])}: {esc(row['status'][:80])}" for row in errors[:5])
    lines += ["", tr("<i>updated {time}</i>", time=f"{datetime.fromtimestamp(now):%H:%M:%S}")]
    uploads = state["uploads"]
    backlog = uploads.get("backlog", 0) + uploads.get("failed", 0)
    keyboard = [
        [{"text": tr("Rooms"), "callback_data": "l:a:0"}, {"text": tr("Refresh"), "callback_data": "h"}],
        [{"text": tr("📦 Backlog ({count})", count=backlog), "callback_data": "m:bk"},
         {"text": tr("🔔 Notifications: on") if notify else tr("🔔 Notifications: off"), "callback_data": "m:nt"}],
        [{"text": tr("▶ Start all"), "callback_data": "m:bs"}, {"text": tr("⏹ Stop all"), "callback_data": "m:bx"}],
        [{"text": tr("▶ Resume recording") if hold.get("paused") else tr("⏸ Pause recording"), "callback_data": "m:ps"}],
        [{"text": tr("Restart"), "callback_data": "m:rs"}, {"text": tr("Quit program"), "callback_data": "m:qt"}],
    ]
    return "\n".join(lines), keyboard


def render_rooms(state: dict[str, Any], filt: str, page: int) -> tuple[str, list[list[dict[str, str]]]]:
    rule = next((f for f in FILTERS if f[0] == filt), FILTERS[0])
    rows = [row for row in state["rooms"] if rule[2](row)]
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    chunk = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    text = tr("<b>Rooms</b> · {filter}: {count}", filter=esc(filter_label(rule)), count=len(rows))
    if pages > 1:
        text += tr(" · page {page}/{pages}", page=page + 1, pages=pages)
    if not rows:
        text += "\n\n" + tr("Nothing matches this filter.")
    keyboard: list[list[dict[str, str]]] = [
        [{"text": f"{KIND_EMOJI.get(row['kind'], '')} {row['name']}"[:40], "callback_data": f"r:{key_hash(row['key'])}"}] for row in chunk
    ]
    nav = []
    if page > 0:
        nav.append({"text": "◀", "callback_data": f"l:{filt}:{page - 1}"})
    nav.append({"text": f"{page + 1}/{pages}", "callback_data": f"l:{filt}:{page}"})
    if page < pages - 1:
        nav.append({"text": "▶", "callback_data": f"l:{filt}:{page + 1}"})
    keyboard.append(nav)
    next_filter = FILTERS[(FILTERS.index(rule) + 1) % len(FILTERS)]
    keyboard.append([
        {"text": tr("Filter: {current} → {next}", current=filter_label(rule), next=filter_label(next_filter)), "callback_data": f"l:{next_filter[0]}:0"},
        {"text": tr("← Home"), "callback_data": "h"},
    ])
    return text, keyboard


def render_room(row: dict[str, Any], now: float | None = None) -> tuple[str, list[list[dict[str, str]]]]:
    now = time.time() if now is None else now
    site = f" · {esc(row['site_label'])}" if row.get("site", "bigo") != "bigo" and row.get("site_label") else ""  # named when it is not Bigo
    lines = [f"{KIND_EMOJI.get(row['kind'], '')} <b>{esc(row['name'])}</b>", f"ID: <code>{esc(row['id'])}</code>{site}",
             tr("Status: {status}", status=esc(kind_label(row)))]
    if row["kind"] == KIND_ERROR:
        lines.append(tr("Reason: {reason}", reason=esc(row["status"][:200])))
    if row.get("topic"):
        lines.append(tr("Broadcast: {topic}", topic=esc(row["topic"])))
    recording = row.get("recording")
    if recording and recording.get("started"):
        lines.append(tr("Recording in progress: {duration}", duration=fmt_dur(now - recording["started"])))
        if recording.get("part_bytes"):
            lines.append(tr("Current part: {size} (parts: {parts})", size=fmt_size(recording["part_bytes"]), parts=recording.get("parts", 0)))
    elif row.get("since"):
        lines.append(tr("Since {time}", time=f"{datetime.fromtimestamp(row['since']):%H:%M:%S}"))
    lines.append(tr("Monitoring: on") if row["enabled"] else tr("Monitoring: off"))
    h = key_hash(row["key"])
    keyboard = [
        [{"text": tr("⏹ Stop") if row["enabled"] else tr("▶ Start"), "callback_data": f"a:{'x' if row['enabled'] else 's'}:{h}"},
         {"text": tr("Check"), "callback_data": f"a:c:{h}"}],
        [{"text": tr("📷 Thumbnail"), "callback_data": f"a:p:{h}"}, {"text": tr("Broadcast ↗"), "url": row["url"]}],
        [{"text": tr("🗑 Remove"), "callback_data": f"a:d:{h}"}, {"text": tr("← Rooms"), "callback_data": "l:a:0"}],
    ]
    return "\n".join(lines), keyboard


def confirm_screen(title: str, text: str, yes_label: str, yes_data: str, back_data: str) -> tuple[str, list[list[dict[str, str]]]]:
    stamp = _minutes_base36()
    return f"<b>{esc(title)}</b>\n\n{text}", [[
        {"text": tr("Cancel"), "callback_data": f"n:{back_data}"},
        {"text": yes_label, "callback_data": f"y:{yes_data}:{stamp}"},
    ]]


def stop_recording_screen(name: str, digest: str, back: str) -> tuple[str, list[list[dict[str, str]]]]:
    return confirm_screen(
        tr("Stop recording?"),
        f"{esc(name)}\n\n" + tr("Recording is in progress. The part will be closed properly and uploaded to Telegram as usual. "
                               "The room will not be recorded until you press “Start”."),
        tr("Stop recording"), f"x:{digest}", back)


def remove_room_screen(name: str, digest: str, back: str) -> tuple[str, list[list[dict[str, str]]]]:
    return confirm_screen(
        tr("Remove the room?"), f"{esc(name)}\n\n" + tr("The room will be removed from the list; the recordings on disk will stay."),
        tr("Remove"), f"d:{digest}", back)


def backlog_screen(info: dict[str, int]) -> tuple[str, list[list[dict[str, str]]]]:
    """The question before the backlog is queued; `info` is what Backend.backlog() says."""
    lines = []
    if info["backlog_files"]:
        lines.append(tr("Recordings closed earlier: {count}, {size} in total.", count=info["backlog_files"], size=fmt_size(info["backlog_bytes"])))
    if info["failed_files"]:
        lines.append(tr("Upload failed after all attempts: {count}, {size} in total.", count=info["failed_files"], size=fmt_size(info["failed_bytes"])))
    lines.append("\n" + tr("They will be uploaded to Telegram after the fresh recordings.") + " "
                 + (tr("<b>Each file will be permanently deleted from disk (not to the recycle bin) once its upload is confirmed</b>.")
                    if info["delete_after_upload"] else tr("The files stay on disk.")))
    return confirm_screen(tr("Upload the backlog?"), "\n".join(lines), tr("Upload"), "bk", "-")


def start_all_screen() -> tuple[str, list[list[dict[str, str]]]]:
    return confirm_screen(tr("Turn on monitoring for all rooms?"), tr("All rooms that are off will start being checked."), tr("Turn on"), "bs", "-")


def stop_all_screen(recording: int) -> tuple[str, list[list[dict[str, str]]]]:
    """`recording` is the number of rooms being recorded now."""
    text = (
        tr("Recording now: {count}. The parts will be closed properly and uploaded to Telegram.", count=recording) + "\n" if recording else ""
    ) + tr("Until you turn the rooms on again, they will not be recorded.")
    return confirm_screen(tr("Turn off monitoring for all rooms?"), text, tr("Turn off"), "bx", "-")


def pause_screen(recording: int) -> tuple[str, list[list[dict[str, str]]]]:
    """`recording` is the number of rooms being recorded now."""
    text = (
        tr("Recording now: {count}. The parts will be closed properly and uploaded to Telegram.", count=recording) + "\n" if recording else ""
    ) + tr("No new recordings will start until you resume recording; uploading to Telegram continues.")
    return confirm_screen(tr("Pause recording?"), text, tr("Pause"), "ps", "-")


def restart_screen() -> tuple[str, list[list[dict[str, str]]]]:
    return confirm_screen(
        tr("Restart the program?"), tr("The recordings will be closed properly and the program will start again in the same window."),
        tr("Restart now"), "rs", "-")


def quit_screen() -> tuple[str, list[list[dict[str, str]]]]:
    return confirm_screen(
        tr("Quit the program?"),
        tr("The recordings will be closed properly and the program will exit. It can only be started again on the PC (start.bat)."),
        tr("Quit now"), "qt", "-")


def _minutes_base36(now: float | None = None) -> str:
    n = int((time.time() if now is None else now) // 60)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out or "0"


def stamp_fresh(stamp: str, now: float | None = None, *, valid_minutes: int) -> bool:
    try:
        minutes = int(stamp, 36)
    except ValueError:
        return False
    current = int((time.time() if now is None else now) // 60)
    return 0 <= current - minutes <= valid_minutes
