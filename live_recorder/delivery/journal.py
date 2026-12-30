"""Persistent record of every finished recording file and what happened to its Telegram delivery."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ..core.logging_setup import LOG
from ..i18n import process_text, tr

SCHEMA_VERSION = 2

# What happened to the local copy of an uploaded file (column `local`; NULL = not handled yet)
LOCAL_DELETED = "deleted"  # permanently removed (never to the Recycle Bin) after the delivery was confirmed
LOCAL_GONE = "gone"  # was already absent when its turn came
LOCAL_KEPT = "kept"  # deliberately left on disk (changed after the upload, or outside the recordings folder)

BACKLOG = "backlog"  # finished before uploads were switched on: sent only on request
PENDING = "pending"
UPLOADING = "uploading"
UPLOADED = "uploaded"
UNCERTAIN = "uncertain"  # the final request may have reached Telegram: reconciled, never resent blindly
FAILED = "failed"
SKIPPED_SMALL = "skipped_small"
SKIPPED_SHORT = "skipped_short"
SKIPPED_LARGE = "skipped_large"
SKIPPED_INVALID = "skipped_invalid"
MISSING = "missing"

STAGE_FILE = "file"  # file parts are being uploaded: nothing is visible in the chat yet
STAGE_SEND = "send"  # the message request may have reached Telegram


@dataclass(frozen=True)
class FileRecord:
    path: Path
    room_key: str
    folder: str
    size: int
    mtime: float
    state: str
    stage: str | None
    attempts: int
    next_attempt_at: float | None
    marker: str
    message_id: int | None
    thread_id: int | None
    chat_id: int | None
    last_error: str | None
    priority: int
    reconcile_attempts: int
    upload_started_at: float | None
    updated_at: float
    local: str | None = None


class UploadJournal:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")  # a delivery is on disk before the local file is deleted
            self._ensure_schema()
        except BaseException:
            self._db.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _ensure_schema(self) -> None:
        with self._lock:
            version = int(self._db.execute("PRAGMA user_version").fetchone()[0])
            if version not in (0, SCHEMA_VERSION):
                raise RuntimeError(f"upload journal schema v{version} is not supported (this program uses v{SCHEMA_VERSION})")
            if version == 0:
                with self._db:
                    self._db.execute(
                        """
                        CREATE TABLE IF NOT EXISTS files (
                            path TEXT PRIMARY KEY,
                            room_key TEXT NOT NULL,
                            folder TEXT NOT NULL,
                            size INTEGER NOT NULL,
                            mtime REAL NOT NULL,
                            state TEXT NOT NULL,
                            stage TEXT,
                            attempts INTEGER NOT NULL DEFAULT 0,
                            next_attempt_at REAL,
                            marker TEXT NOT NULL,
                            message_id INTEGER,
                            thread_id INTEGER,
                            chat_id INTEGER,
                            last_error TEXT,
                            priority INTEGER NOT NULL DEFAULT 0,
                            reconcile_attempts INTEGER NOT NULL DEFAULT 0,
                            upload_started_at REAL,
                            created_at REAL NOT NULL,
                            updated_at REAL NOT NULL,
                            local TEXT
                        )
                        """
                    )
                    self._db.execute(
                        "CREATE TABLE IF NOT EXISTS topics (room_key TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL)"
                    )
                    self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                    self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            # Indexes are made at every start (IF NOT EXISTS): a journal of this version that was made without one gets it too.
            with self._db:
                self._db.execute("CREATE INDEX IF NOT EXISTS idx_files_state ON files(state, priority, mtime)")
                self._db.execute("CREATE INDEX IF NOT EXISTS idx_files_room ON files(room_key, mtime)")  # recent(), last_recorded()
                self._db.execute("CREATE INDEX IF NOT EXISTS idx_files_local ON files(local)")  # deleted_count()

    # --- meta / topics -------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def topic_for(self, room_key: str) -> tuple[int, int] | None:
        with self._lock:
            row = self._db.execute("SELECT chat_id, thread_id FROM topics WHERE room_key=?", (room_key,)).fetchone()
        return (int(row["chat_id"]), int(row["thread_id"])) if row else None

    def set_topic(self, room_key: str, chat_id: int, thread_id: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO topics(room_key, chat_id, thread_id) VALUES (?, ?, ?) "
                "ON CONFLICT(room_key) DO UPDATE SET chat_id=excluded.chat_id, thread_id=excluded.thread_id",
                (room_key, chat_id, thread_id),
            )

    def topic_taken(self, chat_id: int, thread_id: int, except_room: str) -> bool:
        """Is this topic already the topic of another room?"""
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM topics WHERE chat_id=? AND thread_id=? AND room_key<>? LIMIT 1",
                (chat_id, thread_id, except_room),
            ).fetchone()
        return row is not None

    def forget_topic(self, room_key: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM topics WHERE room_key=?", (room_key,))

    # --- files ---------------------------------------------------------------
    @staticmethod
    def _record(row: sqlite3.Row) -> FileRecord:
        def opt(key: str, cast):
            return cast(row[key]) if row[key] is not None else None

        return FileRecord(
            path=Path(str(row["path"])),
            room_key=str(row["room_key"]),
            folder=str(row["folder"]),
            size=int(row["size"]),
            mtime=float(row["mtime"]),
            state=str(row["state"]),
            stage=opt("stage", str),
            attempts=int(row["attempts"]),
            next_attempt_at=opt("next_attempt_at", float),
            marker=str(row["marker"]),
            message_id=opt("message_id", int),
            thread_id=opt("thread_id", int),
            chat_id=opt("chat_id", int),
            last_error=opt("last_error", str),
            priority=int(row["priority"]),
            reconcile_attempts=int(row["reconcile_attempts"]),
            upload_started_at=opt("upload_started_at", float),
            updated_at=float(row["updated_at"]),
            local=opt("local", str),
        )

    def known_paths(self) -> set[str]:
        with self._lock:
            return {str(row[0]) for row in self._db.execute("SELECT path FROM files")}

    def add_file(
        self, path: Path | str, room_key: str, folder: str, size: int, mtime: float, state: str, marker: str,
        priority: int = 0, note: str | None = None,
    ) -> bool:
        """`note` is the first `last_error` of the record (why a file that is skipped from the start is skipped)."""
        now = time.time()
        with self._lock, self._db:
            cursor = self._db.execute(
                """
                INSERT OR IGNORE INTO files(path, room_key, folder, size, mtime, state, marker, priority, last_error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (str(path), room_key, folder, size, mtime, state, marker, priority, note[:2000] if note else None, now, now),
            )
        return cursor.rowcount == 1

    def get(self, path: Path | str) -> FileRecord | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM files WHERE path=?", (str(path),)).fetchone()
        return self._record(row) if row else None

    def _update(self, path: Path | str, **values: object) -> None:
        allowed = {
            "state", "stage", "attempts", "next_attempt_at", "message_id", "thread_id", "chat_id",
            "last_error", "priority", "reconcile_attempts", "upload_started_at", "size", "mtime", "local",
        }
        if not values or not set(values) <= allowed:
            raise ValueError("invalid file update")
        values["updated_at"] = time.time()
        assignments = ", ".join(f"{key}=?" for key in values)
        with self._lock, self._db:
            self._db.execute(f"UPDATE files SET {assignments} WHERE path=?", [*values.values(), str(path)])

    # --- upload state machine ----------------------------------------------------
    def pending_paths(self, max_attempts: int, limit: int, ranked_rooms: Sequence[Collection[str]] = ()) -> list[str]:
        """The files that wait to be sent, the ones to send first at the front: oldest first (`priority`, `mtime`).

        `ranked_rooms` are groups of room keys, the best group first: the files of the first group's rooms come before
        those of the second group's, those before everybody else's, and inside each group the order is the same. It
        only orders; which files are eligible does not depend on it.
        """
        order = "priority, mtime"
        arguments: list[object] = [PENDING, FAILED, max_attempts, time.time()]
        groups = [group for group in ranked_rooms if group]
        if groups:
            tiers = " ".join(f"WHEN room_key IN (SELECT value FROM json_each(?)) THEN {rank}" for rank in range(len(groups)))
            order = f"CASE {tiers} ELSE {len(groups)} END, priority, mtime"
            arguments += [json.dumps(sorted(group)) for group in groups]
        with self._lock:
            rows = self._db.execute(
                f"""
                SELECT path FROM files
                WHERE (state=? OR (state=? AND attempts < ?)) AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY {order} LIMIT ?
                """,
                (*arguments, max(1, limit)),
            ).fetchall()
        return [str(row["path"]) for row in rows]

    def begin_upload(self, path: Path | str) -> bool:
        with self._lock, self._db:
            cursor = self._db.execute(
                """
                UPDATE files SET state=?, stage=?, attempts=attempts+1, upload_started_at=?, next_attempt_at=NULL,
                                 updated_at=?
                WHERE path=? AND state IN (?, ?)
                """,
                (UPLOADING, STAGE_FILE, time.time(), time.time(), str(path), PENDING, FAILED),
            )
        return cursor.rowcount == 1

    def mark_sending(self, path: Path | str, chat_id: int | None = None, thread_id: int | None = None) -> None:
        """The message request is about to go out. Where it goes is written down too: if the answer never arrives, the
        reconciler looks in exactly that topic, whatever happens to the room's topic record meanwhile."""
        if chat_id is None or thread_id is None:
            self._update(path, stage=STAGE_SEND)
        else:
            self._update(path, stage=STAGE_SEND, chat_id=chat_id, thread_id=thread_id)

    def mark_unsent(self, path: Path | str) -> None:
        """A flood wait turned the message request down: nothing is in the chat, the delivery is at the file stage again."""
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                "UPDATE files SET stage=?, updated_at=? WHERE path=? AND state=? AND stage=?",
                (STAGE_FILE, now, str(path), UPLOADING, STAGE_SEND),
            )

    def mark_uploaded(self, path: Path | str, chat_id: int, thread_id: int, message_id: int) -> None:
        self._update(
            path, state=UPLOADED, stage=None, chat_id=chat_id, thread_id=thread_id, message_id=message_id,
            last_error=None, next_attempt_at=None,
        )

    def mark_local(self, path: Path | str, outcome: str, note: str | None = None) -> None:
        if outcome not in {LOCAL_DELETED, LOCAL_GONE, LOCAL_KEPT}:
            raise ValueError("invalid local outcome")
        # Only the first outcome counts (the upload worker and the cleaner may meet at the same file).
        with self._lock, self._db:
            self._db.execute(
                "UPDATE files SET local=?, last_error=COALESCE(?, last_error), updated_at=? WHERE path=? AND local IS NULL",
                (outcome, note[:2000] if note else None, time.time(), str(path)),
            )

    def undeleted_uploaded(self, limit: int, chat_id: int | None = None) -> list[FileRecord]:
        """Delivered files whose local copy has not been dealt with yet (oldest first), optionally for one group."""
        where, params = "state=? AND local IS NULL AND message_id IS NOT NULL", (UPLOADED,)
        if chat_id is not None:
            where, params = where + " AND chat_id=?", (UPLOADED, chat_id)
        return self._select(where, params, "mtime", limit)

    def deleted_count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM files WHERE local=?", (LOCAL_DELETED,)).fetchone()[0])

    def mark_failed(self, path: Path | str, error: str, retry_at: float | None, spend_attempt: bool = False) -> None:
        """`spend_attempt` for a failure before the upload began (`begin_upload` is what normally counts an attempt).

        Only a delivery that is still open can fail: one that is uploaded, awaiting reconciliation or skipped stays as it is."""
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                """
                UPDATE files SET state=?, stage=NULL, last_error=?, next_attempt_at=?, updated_at=?,
                                 attempts = attempts + ?
                WHERE path=? AND state IN (?, ?, ?)
                """,
                (FAILED, error[:2000], retry_at, now, 1 if spend_attempt else 0, str(path), PENDING, UPLOADING, FAILED),
            )

    def mark_uncertain(self, path: Path | str, error: str) -> None:
        self._update(path, state=UNCERTAIN, last_error=error[:2000], next_attempt_at=None)

    def mark_skipped(self, path: Path | str, state: str, error: str) -> None:
        if state not in {SKIPPED_SMALL, SKIPPED_SHORT, SKIPPED_LARGE, SKIPPED_INVALID, MISSING}:
            raise ValueError("invalid skip state")
        self._update(path, state=state, stage=None, last_error=error[:2000], next_attempt_at=None)

    def defer(self, path: Path | str, delay_seconds: float, error: str | None = None) -> None:
        """Back to `pending`, retried later. A started attempt is refunded: nothing was sent."""
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                """
                UPDATE files
                SET attempts = CASE WHEN state=? AND attempts > 0 THEN attempts - 1 ELSE attempts END,
                    state=?, stage=NULL, last_error=?, next_attempt_at=?, updated_at=?
                WHERE path=? AND state IN (?, ?, ?)
                """,
                (UPLOADING, PENDING, error[:2000] if error else None, now + max(0.0, delay_seconds), now,
                 str(path), PENDING, UPLOADING, FAILED),
            )

    def recover_interrupted(self) -> None:
        """After a crash: a file-stage upload starts over, a send-stage one must be reconciled."""
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                """
                UPDATE files SET state=?, stage=NULL, attempts=MAX(0, attempts - 1), next_attempt_at=NULL,
                    last_error=?, updated_at=?
                WHERE state=? AND stage=?
                """,
                (PENDING, process_text(tr("the program closed during the upload; will upload the file again")), now, UPLOADING, STAGE_FILE),
            )
            self._db.execute(
                """
                UPDATE files SET state=?, last_error=?, updated_at=?
                WHERE state=?
                """,
                (UNCERTAIN, process_text(tr("the program closed during the upload; checking against the topic")), now, UPLOADING),
            )

    # --- reconciliation ----------------------------------------------------------
    def uncertain_files(self) -> list[FileRecord]:
        return self._select("state=?", (UNCERTAIN,), "mtime")

    def record_reconcile(self, path: Path | str, error: str, max_checks: int) -> None:
        """One more failed check; once exhausted the file becomes a plain failure that can be retried by hand."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE files SET reconcile_attempts=reconcile_attempts+1, last_error=?, updated_at=? WHERE path=? AND state=?",
                (error[:2000], time.time(), str(path), UNCERTAIN),
            )
            self._db.execute(
                """
                UPDATE files SET state=?, attempts=?, last_error=?,
                                 updated_at=?
                WHERE path=? AND state=? AND reconcile_attempts >= ?
                """,
                (
                    FAILED, 1_000_000, process_text(tr("message not found in the topic; upload the file again")),
                    time.time(), str(path), UNCERTAIN, max_checks,
                ),
            )

    # --- queries for the dashboard -------------------------------------------------
    def _select(self, where: str, params: tuple, order: str, limit: int | None = None) -> list[FileRecord]:
        tail = f" LIMIT {max(1, int(limit))}" if limit is not None else ""
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM files WHERE {where} ORDER BY {order}{tail}", params).fetchall()
        return [self._record(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("SELECT state, COUNT(*) FROM files GROUP BY state").fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def backlog(self) -> list[FileRecord]:
        return self._select("state=?", (BACKLOG,), "mtime")

    def recent(self, room_key: str, limit: int) -> list[FileRecord]:
        """The newest files of a room, for its page in the dashboard."""
        return self._select("room_key=?", (room_key,), "mtime DESC", limit)

    @staticmethod
    def last_recorded(path: Path) -> dict[str, float]:
        """The newest recording per room (room key -> mtime) from a journal file, read on a connection of its own: for another
        thread than the uploader's, and the files themselves are deleted after delivery."""
        if not path.exists():
            return {}
        try:
            db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error as exc:
            LOG.warning("Could not open the upload journal to read the last recordings: %s", exc)
            return {}
        try:
            return {str(key): float(moment) for key, moment in db.execute("SELECT room_key, MAX(mtime) FROM files GROUP BY room_key") if moment}
        except sqlite3.Error as exc:
            LOG.warning("Could not read the last recordings from the upload journal (another version, or not made yet?): %s", exc)
            return {}
        finally:
            db.close()

    def exhausted(self, max_attempts: int) -> list[FileRecord]:
        return self._select("state=? AND attempts >= ?", (FAILED, max_attempts), "mtime")

    def requeue(self, paths: Iterable[Path | str], priority: int) -> int:
        """Backlog and terminally failed files go back to `pending` behind the fresh recordings."""
        keys = [str(item) for item in paths]
        total = 0
        with self._lock, self._db:
            for start in range(0, len(keys), 500):
                chunk = keys[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                cursor = self._db.execute(
                    f"""
                    UPDATE files SET state=?, stage=NULL, attempts=0, priority=?, last_error=NULL,
                                     next_attempt_at=NULL, reconcile_attempts=0, updated_at=?
                    WHERE state IN (?, ?) AND path IN ({marks})
                    """,
                    (PENDING, priority, time.time(), BACKLOG, FAILED, *chunk),
                )
                total += cursor.rowcount
        return total


def retry_write(write: Callable[[], None], tries: int) -> None:
    """Run a write that records an outcome (a delivery) up to `tries` times; the last failure is raised. The pause for a locked
    database is the connection's own (30 s), so there is nothing to sleep between the tries - and no sleeping on the uploader's loop."""
    for attempt in range(1, max(1, tries) + 1):
        try:
            write()
            return
        except sqlite3.Error as exc:
            if attempt >= tries:
                raise
            LOG.warning("Writing to the upload journal failed (try %d of %d): %s", attempt, tries, exc)
