"""SQLite WAL local persistence store modeled on OpenAI Skydive's local schema.

Persists sessions, tasks, per-task notes, history entries, frame/command receipts,
6-clock latency telemetry, and optional WebRTC pre-reservation blobs.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from openskydive.types import ActionClockReport, CommandReceipt

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS history_sessions (
    run_id TEXT NOT NULL UNIQUE,
    number INTEGER PRIMARY KEY AUTOINCREMENT CHECK(number > 0),
    mode TEXT NOT NULL,
    provider TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    title TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active', 'queued', 'done', 'stopped')),
    reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY(run_id) REFERENCES history_sessions(run_id)
);

CREATE TABLE IF NOT EXISTS note_files (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    contents TEXT NOT NULL,
    touched_at REAL NOT NULL,
    PRIMARY KEY(task_id, path)
);

CREATE TABLE IF NOT EXISTS history_entries (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES history_sessions(run_id),
    task_id INTEGER REFERENCES tasks(id),
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system', 'receipt')),
    text TEXT NOT NULL,
    frame_seq INTEGER,
    recorded_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_history_by_run ON history_entries(run_id, cursor);

CREATE TABLE IF NOT EXISTS action_clocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES history_sessions(run_id),
    cmd_id TEXT NOT NULL,
    dsl_line TEXT NOT NULL,
    via TEXT NOT NULL,
    ok INTEGER NOT NULL,
    observe_ms REAL,
    transport_ms REAL,
    first_token_ms REAL,
    line_ready_ms REAL,
    safety_ms REAL,
    dispatch_ms REAL,
    total_ms REAL NOT NULL,
    recorded_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS rtc_reservation (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    reservation_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    sealed_blob BLOB NOT NULL,
    updated_at REAL NOT NULL
);
"""


class SkydiveStore:
    """Thread-safe local SQLite state and audit store."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def start_session(self, run_id: str, *, mode: str, provider: str) -> int:
        now = time.time()
        cur = self._conn.execute(
            "INSERT INTO history_sessions(run_id, mode, provider, created_at) VALUES (?, ?, ?, ?)",
            (run_id, mode, provider, now),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def create_task(self, run_id: str, title: str, *, state: str = "active") -> int:
        now = time.time()
        cur = self._conn.execute(
            "INSERT INTO tasks(run_id, title, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, title, state, now, now),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def update_task_state(
        self, task_id: int, state: str, *, reason: str | None = None
    ) -> None:
        self._conn.execute(
            "UPDATE tasks SET state = ?, reason = ?, updated_at = ? WHERE id = ?",
            (state, reason, time.time(), task_id),
        )
        self._conn.commit()

    def save_note(self, task_id: int, path: str, contents: str) -> None:
        self._conn.execute(
            """
            INSERT INTO note_files(task_id, path, contents, touched_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(task_id, path) DO UPDATE SET
                contents = excluded.contents,
                touched_at = excluded.touched_at
            """,
            (task_id, path, contents, time.time()),
        )
        self._conn.commit()

    def append_history(
        self,
        run_id: str,
        *,
        role: str,
        text: str,
        task_id: int | None = None,
        frame_seq: int | None = None,
    ) -> int:
        cur = self._conn.execute(
            """
            INSERT INTO history_entries(run_id, task_id, role, text, frame_seq, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, task_id, role, text, frame_seq, time.time()),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def record_action_telemetry(
        self,
        run_id: str,
        dsl_line: str,
        receipt: CommandReceipt,
        clock: ActionClockReport,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO action_clocks(
                run_id, cmd_id, dsl_line, via, ok,
                observe_ms, transport_ms, first_token_ms, line_ready_ms,
                safety_ms, dispatch_ms, total_ms, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                receipt.cmd_id,
                dsl_line,
                receipt.via,
                1 if receipt.ok else 0,
                clock.observe_ms,
                clock.transport_ms,
                clock.first_token_ms,
                clock.line_ready_ms,
                clock.safety_ms,
                clock.dispatch_ms,
                clock.total_ms,
                time.time(),
            ),
        )
        self._conn.commit()
        self.append_history(
            run_id,
            role="receipt",
            text=json.dumps(receipt.to_dict(), separators=(",", ":")),
        )

    def list_history(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT cursor, role, text, frame_seq, recorded_at FROM history_entries WHERE run_id = ? ORDER BY cursor ASC",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_action_clocks(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM action_clocks WHERE run_id = ? ORDER BY id ASC",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def save_rtc_reservation(self, reservation_id: str, pid: int, sealed_blob: bytes) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO rtc_reservation(singleton, reservation_id, pid, sealed_blob, updated_at)
            VALUES (1, ?, ?, ?, ?)
            """,
            (reservation_id, pid, sealed_blob, time.time()),
        )
        self._conn.commit()

    def load_rtc_reservation(self) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT reservation_id, pid, sealed_blob, updated_at FROM rtc_reservation WHERE singleton = 1"
        ).fetchone()
        return dict(row) if row is not None else None

    def close(self) -> None:
        self._conn.close()
