"""SQLite persistence for tickets, notes, Codex jobs, and passive-reply budgets.

The file is the local queue. If the process stops, pending jobs and unused
reply state are still here when it starts again.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, tzinfo, timezone
from pathlib import Path

from qq_codex_bridge.models import Job, Note, RelayMessage, Ticket, TicketKind

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    topic TEXT NOT NULL,
    submitter_openid TEXT NOT NULL,
    group_openid TEXT NOT NULL,
    status TEXT NOT NULL,
    codex_session_id TEXT,
    last_reply TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL,
    sender_openid TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (ticket_id) REFERENCES tickets(id)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    note_id INTEGER,
    source_msg_id TEXT NOT NULL,
    group_openid TEXT NOT NULL,
    reply_channel TEXT NOT NULL DEFAULT 'group',
    received_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    approval_mode TEXT NOT NULL DEFAULT '',
    branch_name TEXT NOT NULL DEFAULT '',
    worktree_path TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    idle_status TEXT NOT NULL DEFAULT '',
    question_day TEXT NOT NULL DEFAULT '',
    question_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (ticket_id) REFERENCES tickets(id)
);
CREATE TABLE IF NOT EXISTS question_days (
    day TEXT PRIMARY KEY,
    codex_session_id TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_messages (
    message_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reply_budget (
    msg_id TEXT PRIMARY KEY,
    used INTEGER NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gateway_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    session_id TEXT,
    seq INTEGER
);
CREATE TABLE IF NOT EXISTS relay_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    ticket_id INTEGER,
    question_day TEXT NOT NULL DEFAULT '',
    group_openid TEXT NOT NULL,
    reply_channel TEXT NOT NULL DEFAULT 'group',
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (ticket_id) REFERENCES tickets(id)
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_notes_ticket ON notes(ticket_id, id);
CREATE INDEX IF NOT EXISTS idx_relay_outbox_status ON relay_outbox(status, id);
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def local_day(when: datetime, *, tz: tzinfo | None = None) -> str:
    """Calendar date on this PC for the shared question session.

    The zone is the timezone of the machine running the bridge. Naive values
    are read as UTC, matching stored event times. The date is chosen when a
    question is accepted.
    """

    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if tz is None:
        tz = datetime.now().astimezone().tzinfo
    return when.astimezone(tz).date().isoformat()


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _text_column(row: sqlite3.Row, name: str) -> str:
    names = list(row.keys())
    value = row[int(names.index(name))]
    if value is None:
        return ""
    return str(value)


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class RelayTargetError(ValueError):
    """A Codex session could not be safely mapped to a bot destination."""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def requeue_running_jobs(self) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE jobs SET status = 'pending', updated_at = ? WHERE status = 'running'",
                (_iso(utc_now()),),
            )
            self._conn.commit()
            return cursor.rowcount

    def has_seen(self, message_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return row is not None

    def mark_seen(self, message_id: str, seen_at: datetime) -> bool:
        """Return False when this QQ message was already accepted."""

        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO seen_messages(message_id, seen_at) VALUES (?, ?)",
                    (message_id, _iso(seen_at)),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                return False
            return True

    def create_ticket(
        self,
        *,
        kind: TicketKind,
        topic: str,
        description: str,
        submitter_openid: str,
        group_openid: str,
        source_msg_id: str,
        received_at: datetime,
    ) -> tuple[Ticket, Job]:
        with self._lock:
            now = _iso(utc_now())
            received = _iso(received_at)
            cursor = self._conn.execute(
                """
                INSERT INTO tickets(
                    kind, topic, submitter_openid, group_openid, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'refining', ?, ?)
                """,
                (kind, topic, submitter_openid, group_openid, now, now),
            )
            ticket_id = int(cursor.lastrowid)
            note_cursor = self._conn.execute(
                """
                INSERT INTO notes(ticket_id, sender_openid, body, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (ticket_id, submitter_openid, description, now),
            )
            job = self._insert_job_locked(
                ticket_id=ticket_id,
                kind="refine",
                note_id=int(note_cursor.lastrowid),
                source_msg_id=source_msg_id,
                group_openid=group_openid,
                received_at=received,
                reply_channel="group",
            )
            self._conn.commit()
            ticket = self._ticket_by_id_locked(ticket_id)
            assert ticket is not None
            return ticket, job

    def append_note(
        self,
        *,
        ticket_id: int,
        sender_openid: str,
        body: str,
        source_msg_id: str,
        group_openid: str,
        received_at: datetime,
        reply_channel: str = "group",
    ) -> Job:
        with self._lock:
            now = _iso(utc_now())
            note_cursor = self._conn.execute(
                """
                INSERT INTO notes(ticket_id, sender_openid, body, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (ticket_id, sender_openid, body, now),
            )
            self._conn.execute(
                """
                UPDATE tickets
                SET status = 'refining', updated_at = ?
                WHERE id = ?
                """,
                (now, ticket_id),
            )
            job = self._insert_job_locked(
                ticket_id=ticket_id,
                kind="refine",
                note_id=int(note_cursor.lastrowid),
                source_msg_id=source_msg_id,
                group_openid=group_openid,
                received_at=_iso(received_at),
                reply_channel=reply_channel,
            )
            self._conn.commit()
            return job

    def enqueue_question(
        self,
        *,
        day: str,
        text: str,
        source_msg_id: str,
        group_openid: str,
        received_at: datetime,
        reply_channel: str = "group",
    ) -> Job:
        """Queue a read-only question. Nothing is written to tickets or notes."""

        with self._lock:
            job = self._insert_job_locked(
                ticket_id=None,
                kind="question",
                note_id=None,
                source_msg_id=source_msg_id,
                group_openid=group_openid,
                received_at=_iso(received_at),
                reply_channel=reply_channel,
                question_day=day,
                question_text=text,
            )
            self._conn.commit()
            return job

    def question_session_id(self, day: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT codex_session_id FROM question_days WHERE day = ?",
                (day,),
            ).fetchone()
            if row is None:
                return None
            session_id = row["codex_session_id"]
            if session_id is None or not str(session_id):
                return None
            return str(session_id)

    def enqueue_relay(
        self,
        *,
        session_id: str,
        text: str,
        ticket_id: int | None,
    ) -> RelayMessage:
        body = text.strip()
        if not body:
            raise RelayTargetError("转发内容不能为空。")
        if len(body) > 50000:
            raise RelayTargetError("转发内容超过 50000 个字符，请先整理后再发送。")

        with self._lock:
            question_day = ""
            if ticket_id is not None:
                target = self._conn.execute(
                    """
                    SELECT group_openid FROM tickets
                    WHERE id = ? AND codex_session_id = ?
                    """,
                    (ticket_id, session_id),
                ).fetchone()
                if target is None:
                    raise RelayTargetError(f"工单 #{ticket_id} 不属于当前 Codex 会话，未转发。")
                group_openid = str(target["group_openid"])
                channel = "group"
            else:
                ticket = self._conn.execute(
                    "SELECT id FROM tickets WHERE codex_session_id = ? LIMIT 1",
                    (session_id,),
                ).fetchone()
                if ticket is not None:
                    raise RelayTargetError(f"当前是工单会话，请指定工单号 #{ticket['id']}。")
                target = self._conn.execute(
                    """
                    SELECT j.group_openid, j.reply_channel, j.question_day
                    FROM question_days AS d
                    JOIN jobs AS j ON j.question_day = d.day
                    WHERE d.codex_session_id = ? AND j.kind = 'question'
                    ORDER BY j.id DESC
                    LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                if target is None:
                    raise RelayTargetError("当前 Codex 会话没有对应的 bot 问题，未转发。")
                group_openid = str(target["group_openid"])
                channel = str(target["reply_channel"] or "group")
                question_day = str(target["question_day"] or "")

            now = _iso(utc_now())
            cursor = self._conn.execute(
                """
                INSERT INTO relay_outbox(
                    session_id, ticket_id, question_day, group_openid,
                    reply_channel, text, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (session_id, ticket_id, question_day, group_openid, channel, body, now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM relay_outbox WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            assert row is not None
            return self._relay_from_row(row)

    def claim_next_relay(self) -> RelayMessage | None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM relay_outbox WHERE status = 'pending' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                self._conn.execute("COMMIT")
                return None
            now = _iso(utc_now())
            self._conn.execute(
                "UPDATE relay_outbox SET status = 'sending', updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            self._conn.execute("COMMIT")
            claimed = self._conn.execute(
                "SELECT * FROM relay_outbox WHERE id = ?",
                (row["id"],),
            ).fetchone()
            assert claimed is not None
            return self._relay_from_row(claimed)

    def complete_relay(self, relay_id: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE relay_outbox
                SET status = 'sent', last_error = '', updated_at = ?
                WHERE id = ?
                """,
                (_iso(utc_now()), relay_id),
            )
            self._conn.commit()

    def retry_relay(self, relay_id: int, error: str, *, max_attempts: int = 3) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT attempts FROM relay_outbox WHERE id = ?",
                (relay_id,),
            ).fetchone()
            if row is None:
                return 0
            attempts = int(row["attempts"]) + 1
            status = "pending" if attempts < max_attempts else "failed"
            self._conn.execute(
                """
                UPDATE relay_outbox
                SET status = ?, attempts = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, attempts, error[:200], _iso(utc_now()), relay_id),
            )
            self._conn.commit()
            return attempts

    def recover_relays(self) -> int:
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE relay_outbox SET status = 'pending', updated_at = ?
                WHERE status = 'sending'
                """,
                (_iso(utc_now()),),
            )
            self._conn.commit()
            return cursor.rowcount

    def codex_session_ids(self) -> list[str]:
        """Session ids this bridge stored. Used to assign them to a Codex project."""

        with self._lock:
            tickets = self._conn.execute(
                """
                SELECT codex_session_id FROM tickets
                WHERE codex_session_id IS NOT NULL AND codex_session_id != ''
                """
            ).fetchall()
            days = self._conn.execute(
                """
                SELECT codex_session_id FROM question_days
                WHERE codex_session_id IS NOT NULL AND codex_session_id != ''
                """
            ).fetchall()
        seen: set[str] = set()
        ids: list[str] = []
        for row in (*tickets, *days):
            value = str(row["codex_session_id"])
            if value and value not in seen:
                seen.add(value)
                ids.append(value)
        return ids

    def enqueue_implement(
        self,
        *,
        ticket_id: int,
        source_msg_id: str,
        group_openid: str,
        received_at: datetime,
        approval_mode: str,
        reply_channel: str = "group",
    ) -> Job:
        with self._lock:
            now = _iso(utc_now())
            self._conn.execute(
                "UPDATE tickets SET status = 'approved', updated_at = ? WHERE id = ?",
                (now, ticket_id),
            )
            job = self._insert_job_locked(
                ticket_id=ticket_id,
                kind="implement",
                note_id=None,
                source_msg_id=source_msg_id,
                group_openid=group_openid,
                received_at=_iso(received_at),
                approval_mode=approval_mode,
                reply_channel=reply_channel,
            )
            self._conn.commit()
            return job

    def enqueue_owner_turn(
        self,
        *,
        ticket_id: int,
        sender_openid: str,
        body: str,
        source_msg_id: str,
        group_openid: str,
        received_at: datetime,
        approval_mode: str,
        reply_channel: str,
        idle_status: str,
    ) -> Job:
        """Queue the owner's verbatim message as a writable turn."""

        with self._lock:
            now = _iso(utc_now())
            note_cursor = self._conn.execute(
                """
                INSERT INTO notes(ticket_id, sender_openid, body, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (ticket_id, sender_openid, body, now),
            )
            self._conn.execute(
                "UPDATE tickets SET status = 'approved', updated_at = ? WHERE id = ?",
                (now, ticket_id),
            )
            job = self._insert_job_locked(
                ticket_id=ticket_id,
                kind="implement",
                note_id=int(note_cursor.lastrowid),
                source_msg_id=source_msg_id,
                group_openid=group_openid,
                received_at=_iso(received_at),
                approval_mode=approval_mode,
                reply_channel=reply_channel,
                idle_status=idle_status,
            )
            self._conn.commit()
            return job

    def remember_checkout(
        self,
        job_id: int,
        *,
        branch_name: str,
        worktree_path: str,
        base_sha: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE jobs
                SET branch_name = ?, worktree_path = ?, base_sha = ?, updated_at = ?
                WHERE id = ?
                """,
                (branch_name, worktree_path, base_sha, _iso(utc_now()), job_id),
            )
            self._conn.commit()

    def get_ticket(self, ticket_id: int) -> Ticket | None:
        with self._lock:
            return self._ticket_by_id_locked(ticket_id)

    def list_tickets(self, *, group_openid: str, submitter_openid: str | None) -> list[Ticket]:
        with self._lock:
            if submitter_openid is None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM tickets
                    WHERE group_openid = ?
                    ORDER BY id ASC
                    """,
                    (group_openid,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM tickets
                    WHERE group_openid = ? AND submitter_openid = ?
                    ORDER BY id ASC
                    """,
                    (group_openid, submitter_openid),
                ).fetchall()
            return [self._ticket_from_row(row) for row in rows]

    def list_tickets_any_group(self) -> list[Ticket]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tickets ORDER BY id ASC").fetchall()
            return [self._ticket_from_row(row) for row in rows]

    def note_bodies(self, ticket_id: int) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT body FROM notes WHERE ticket_id = ? ORDER BY id ASC",
                (ticket_id,),
            ).fetchall()
            return [row["body"] for row in rows]

    def get_note(self, note_id: int) -> Note | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            if row is None:
                return None
            return Note(
                id=row["id"],
                ticket_id=row["ticket_id"],
                sender_openid=row["sender_openid"],
                body=row["body"],
            )

    def claim_next_job(self) -> Job | None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'pending'
                ORDER BY id ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                self._conn.execute("COMMIT")
                return None
            now = _iso(utc_now())
            self._conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            if row["kind"] == "implement":
                self._conn.execute(
                    """
                    UPDATE tickets SET status = 'implementing', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, row["ticket_id"]),
                )
            self._conn.execute("COMMIT")
            claimed = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
            return self._job_from_row(claimed)

    def complete_job(
        self,
        job_id: int,
        *,
        session_id: str | None,
        reply_text: str,
        implemented: bool,
    ) -> None:
        with self._lock:
            now = _iso(utc_now())
            job = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                return
            if job["kind"] == "question":
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'done', last_error = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, job_id),
                )
                day = _text_column(job, "question_day")
                if session_id and day:
                    self._conn.execute(
                        """
                        INSERT INTO question_days(day, codex_session_id, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(day) DO UPDATE SET
                            codex_session_id = excluded.codex_session_id,
                            updated_at = excluded.updated_at
                        """,
                        (day, session_id, now),
                    )
                self._conn.commit()
                return
            ticket = self._conn.execute(
                "SELECT status FROM tickets WHERE id = ?",
                (job["ticket_id"],),
            ).fetchone()
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'done', last_error = '', updated_at = ?
                WHERE id = ?
                """,
                (now, job_id),
            )
            current = ticket["status"] if ticket is not None else "refining"
            idle = _text_column(job, "idle_status")
            if implemented:
                status = "implemented"
            elif idle in {"refining", "implemented"}:
                status = idle
            elif current in {"approved", "implementing", "implemented"}:
                status = current
            else:
                status = "refining"
            if session_id:
                self._conn.execute(
                    """
                    UPDATE tickets
                    SET status = ?, codex_session_id = ?, last_reply = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, session_id, reply_text, now, job["ticket_id"]),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE tickets
                    SET status = ?, last_reply = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, reply_text, now, job["ticket_id"]),
                )
            self._conn.commit()

    def retry_job(
        self,
        job_id: int,
        error: str,
        *,
        burn_attempt: bool,
        restore_status: str | None = None,
    ) -> int:
        with self._lock:
            now = _iso(utc_now())
            if burn_attempt:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'pending', attempts = attempts + 1, last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (error, now, job_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'pending', last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (error, now, job_id),
                )
            if restore_status:
                job = self._conn.execute("SELECT ticket_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if job is not None:
                    self._conn.execute(
                        "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?",
                        (restore_status, now, job["ticket_id"]),
                    )
            self._conn.commit()
            row = self._conn.execute("SELECT attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return int(row["attempts"])

    def fail_job(self, job_id: int, error: str) -> None:
        with self._lock:
            now = _iso(utc_now())
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'failed', last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (error, now, job_id),
            )
            self._conn.commit()

    def list_jobs(self, ticket_id: int | None = None) -> list[Job]:
        with self._lock:
            if ticket_id is None:
                rows = self._conn.execute("SELECT * FROM jobs ORDER BY id ASC").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE ticket_id = ? ORDER BY id ASC",
                    (ticket_id,),
                ).fetchall()
            return [self._job_from_row(row) for row in rows]

    def reserve_reply_slots(
        self,
        msg_id: str,
        received_at: datetime,
        slots: int,
        *,
        limit: int,
        window_seconds: int,
        now: datetime,
    ) -> tuple[bool, int]:
        """Reserve passive-reply slots. Return (allowed, first msg_seq).

        When the window or the remaining count cannot cover every slot, no
        slots are consumed and the caller sends a proactive message instead.
        """

        with self._lock:
            row = self._conn.execute(
                "SELECT used, received_at FROM reply_budget WHERE msg_id = ?",
                (msg_id,),
            ).fetchone()
            if row is None:
                used = 0
                anchor = received_at
                self._conn.execute(
                    "INSERT INTO reply_budget(msg_id, used, received_at) VALUES (?, 0, ?)",
                    (msg_id, _iso(received_at)),
                )
            else:
                used = int(row["used"])
                anchor = _parse_iso(row["received_at"])
            elapsed = (now - anchor).total_seconds()
            if elapsed > window_seconds or used + slots > limit:
                self._conn.commit()
                return False, used + 1
            self._conn.execute(
                "UPDATE reply_budget SET used = ? WHERE msg_id = ?",
                (used + slots, msg_id),
            )
            self._conn.commit()
            return True, used + 1

    def save_gateway_cursor(self, session_id: str | None, seq: int | None) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO gateway_cursor(id, session_id, seq) VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET session_id = excluded.session_id, seq = excluded.seq
                """,
                (session_id, seq),
            )
            self._conn.commit()

    def load_gateway_cursor(self) -> tuple[str | None, int | None]:
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id, seq FROM gateway_cursor WHERE id = 1"
            ).fetchone()
            if row is None:
                return None, None
            return row["session_id"], row["seq"]

    def _insert_job_locked(
        self,
        *,
        ticket_id: int | None,
        kind: str,
        note_id: int | None,
        source_msg_id: str,
        group_openid: str,
        received_at: str,
        approval_mode: str = "",
        reply_channel: str = "group",
        idle_status: str = "",
        question_day: str = "",
        question_text: str = "",
    ) -> Job:
        now = _iso(utc_now())
        channel = reply_channel if reply_channel in {"group", "c2c"} else "group"
        cursor = self._conn.execute(
            """
            INSERT INTO jobs(
                ticket_id, kind, status, note_id, source_msg_id, group_openid,
                reply_channel, received_at, attempts, last_error, approval_mode,
                branch_name, worktree_path, base_sha, idle_status, question_day,
                question_text, created_at, updated_at
            ) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, 0, '', ?, '', '', '', ?, ?, ?, ?, ?)
            """,
            (
                ticket_id,
                kind,
                note_id,
                source_msg_id,
                group_openid,
                channel,
                received_at,
                approval_mode,
                idle_status if idle_status in {"refining", "implemented"} else "",
                question_day,
                question_text,
                now,
                now,
            ),
        )
        row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return self._job_from_row(row)

    def _ticket_by_id_locked(self, ticket_id: int) -> Ticket | None:
        row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            return None
        return self._ticket_from_row(row)

    def _ticket_from_row(self, row: sqlite3.Row) -> Ticket:
        count = self._conn.execute(
            "SELECT COUNT(*) AS n FROM notes WHERE ticket_id = ?",
            (row["id"],),
        ).fetchone()
        return Ticket(
            id=row["id"],
            kind=row["kind"],
            topic=row["topic"],
            submitter_openid=row["submitter_openid"],
            group_openid=row["group_openid"],
            status=row["status"],
            codex_session_id=row["codex_session_id"],
            note_count=int(count["n"]),
        )

    def _job_from_row(self, row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"],
            ticket_id=row["ticket_id"],
            kind=row["kind"],
            status=row["status"],
            note_id=row["note_id"],
            source_msg_id=row["source_msg_id"],
            group_openid=row["group_openid"],
            received_at=_parse_iso(row["received_at"]),
            attempts=row["attempts"],
            last_error=row["last_error"],
            approval_mode=_text_column(row, "approval_mode"),
            branch_name=_text_column(row, "branch_name"),
            worktree_path=_text_column(row, "worktree_path"),
            base_sha=_text_column(row, "base_sha"),
            reply_channel=_text_column(row, "reply_channel") or "group",
            idle_status=_text_column(row, "idle_status"),
            question_day=_text_column(row, "question_day"),
            question_text=_text_column(row, "question_text"),
        )

    def _relay_from_row(self, row: sqlite3.Row) -> RelayMessage:
        return RelayMessage(
            id=int(row["id"]),
            session_id=str(row["session_id"]),
            group_openid=str(row["group_openid"]),
            channel=str(row["reply_channel"] or "group"),
            ticket_id=None if row["ticket_id"] is None else int(row["ticket_id"]),
            question_day=_text_column(row, "question_day"),
            text=str(row["text"]),
            received_at=_parse_iso(str(row["created_at"])),
            attempts=int(row["attempts"]),
        )

    def _migrate(self) -> None:
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(jobs)")}
        for name, ddl in (
            ("approval_mode", "TEXT NOT NULL DEFAULT ''"),
            ("branch_name", "TEXT NOT NULL DEFAULT ''"),
            ("worktree_path", "TEXT NOT NULL DEFAULT ''"),
            ("base_sha", "TEXT NOT NULL DEFAULT ''"),
            ("reply_channel", "TEXT NOT NULL DEFAULT 'group'"),
            ("idle_status", "TEXT NOT NULL DEFAULT ''"),
            ("question_day", "TEXT NOT NULL DEFAULT ''"),
            ("question_text", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in columns:
                self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {ddl}")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS question_days (
                day TEXT PRIMARY KEY,
                codex_session_id TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        notnull = {row[1]: row[3] for row in self._conn.execute("PRAGMA table_info(jobs)")}
        if notnull.get("ticket_id") == 1:
            self._rebuild_jobs_nullable_ticket()

    def _rebuild_jobs_nullable_ticket(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE jobs_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                note_id INTEGER,
                source_msg_id TEXT NOT NULL,
                group_openid TEXT NOT NULL,
                reply_channel TEXT NOT NULL DEFAULT 'group',
                received_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                approval_mode TEXT NOT NULL DEFAULT '',
                branch_name TEXT NOT NULL DEFAULT '',
                worktree_path TEXT NOT NULL DEFAULT '',
                base_sha TEXT NOT NULL DEFAULT '',
                idle_status TEXT NOT NULL DEFAULT '',
                question_day TEXT NOT NULL DEFAULT '',
                question_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (ticket_id) REFERENCES tickets(id)
            );
            INSERT INTO jobs_migrated(
                id, ticket_id, kind, status, note_id, source_msg_id, group_openid,
                reply_channel, received_at, attempts, last_error, approval_mode,
                branch_name, worktree_path, base_sha, idle_status, question_day,
                question_text, created_at, updated_at
            )
            SELECT
                id, ticket_id, kind, status, note_id, source_msg_id, group_openid,
                COALESCE(reply_channel, 'group'), received_at, attempts, last_error,
                COALESCE(approval_mode, ''), COALESCE(branch_name, ''),
                COALESCE(worktree_path, ''), COALESCE(base_sha, ''),
                COALESCE(idle_status, ''), COALESCE(question_day, ''),
                COALESCE(question_text, ''), created_at, updated_at
            FROM jobs;
            DROP TABLE jobs;
            ALTER TABLE jobs_migrated RENAME TO jobs;
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);
            """
        )
