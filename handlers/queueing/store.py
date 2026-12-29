"""SQLite persistence mixin for JobQueue."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from conveyor.core.env_fields import read_text
from handlers.queueing.models import QueueJobState, QueuedJob

if TYPE_CHECKING:
    from runner import CodexRunner
    from channel.types import InboundMessage, OutboundPort


class QueueStoreMixin:
    """SQLite storage and schema helpers mixed into JobQueue."""

    def _db_path(self) -> Path:
        if self._settings and hasattr(self._settings, "codex_memory_root"):
            root = Path(self._settings.codex_memory_root)
        else:
            try:
                from conveyor.core.config import load_settings
                root = Path(load_settings().codex_memory_root)
            except Exception:
                root = Path(read_text("CODEX_MEMORY_ROOT", default="~/.codex")).expanduser().resolve()
        return root / "state" / "job_queue.sqlite3"

    def _get_conn(self) -> sqlite3.Connection:
        db_path = self._db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            db_path.parent.chmod(0o700)
        except OSError:
            pass
        exists = db_path.exists()
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        if not exists:
            try:
                db_path.chmod(0o600)
            except OSError:
                pass
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        self._init_db(conn)
        return conn

    def _init_db(self, conn: sqlite3.Connection) -> None:
        """Additive/idempotent migration; old queue DBs remain readable.

        The refinement table is created on *this exact queue connection*.
        This keeps the queue database authoritative even in tests or utility
        callers whose runner settings are not the globally configured settings.
        """
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS queued_jobs (
                    id TEXT PRIMARY KEY,
                    operator_id TEXT,
                    channel TEXT,
                    chat_id TEXT,
                    mode TEXT,
                    prompt TEXT,
                    state TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    error TEXT,
                    position INTEGER,
                    metadata_json TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS queue_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS session_worktrees (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    operator_id TEXT NOT NULL,
                    source_chat_id TEXT NOT NULL,
                    worktree_path TEXT NOT NULL,
                    owner_runtime_job_id TEXT NOT NULL,
                    root_queue_job_id TEXT,
                    latest_queue_job_id TEXT,
                    latest_runtime_job_id TEXT NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    closed_at TEXT,
                    close_reason TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_session_worktrees_session_state
                    ON session_worktrees(session_id, state, updated_at DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_session_worktrees_one_active
                    ON session_worktrees(session_id) WHERE state = 'active';
                CREATE INDEX IF NOT EXISTS idx_session_worktrees_path_state
                    ON session_worktrees(worktree_path, state);
            """)
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(queued_jobs)")}
            if "session_id" not in columns:
                conn.execute("ALTER TABLE queued_jobs ADD COLUMN session_id TEXT")
            if "refinement_intent" not in columns:
                conn.execute(
                    "ALTER TABLE queued_jobs ADD COLUMN refinement_intent INTEGER NOT NULL DEFAULT 0"
                )
            if "lane" not in columns:
                # Jobs in one lane never overlap; different lanes may (job_lanes.py).
                conn.execute("ALTER TABLE queued_jobs ADD COLUMN lane TEXT NOT NULL DEFAULT 'default'")
            for column, column_type in (
                ("owner_pid", "INTEGER"), ("owner_identity", "TEXT"),
            ):
                if column not in columns:
                    conn.execute(f"ALTER TABLE queued_jobs ADD COLUMN {column} {column_type}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_queued_jobs_session_state "
                "ON queued_jobs(session_id, state, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_queued_jobs_chat "
                "ON queued_jobs(chat_id, channel, operator_id)"
            )
            # Newest-500 reads (list_jobs, job_snapshot) order by created_at DESC.
            # A plain DESC index keeps ties in the same order as the table scan.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_queued_jobs_created "
                "ON queued_jobs(created_at DESC)"
            )

    def _next_id(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT value FROM queue_metadata WHERE key = 'counter'").fetchone()
        counter = int(row[0]) + 1 if row else 1
        conn.execute(
            "INSERT OR REPLACE INTO queue_metadata (key, value) VALUES ('counter', ?)",
            (str(counter),),
        )
        self._counter = counter
        return f"q{counter}"

    def _recalculate_positions(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT id FROM queued_jobs WHERE state = 'queued' ORDER BY position ASC, created_at ASC"
        ).fetchall()
        for i, row in enumerate(rows):
            conn.execute("UPDATE queued_jobs SET position = ? WHERE id = ?", (i + 1, row[0]))

    def _row_to_job(
        self,
        row: sqlite3.Row,
        msg: "InboundMessage | None" = None,
        port: "OutboundPort | None" = None,
        runner: "CodexRunner | None" = None,
    ) -> QueuedJob:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except Exception:
            metadata = {}
        keys = set(row.keys())
        return QueuedJob(
            id=row["id"],
            mode=row["mode"],
            prompt=row["prompt"],
            channel=row["channel"],
            chat_id=row["chat_id"],
            operator_id=row["operator_id"],
            original_text=metadata.get("original_text", row["prompt"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            state=QueueJobState(row["state"]),
            position=row["position"],
            session_id=str(row["session_id"] or "") if "session_id" in keys else "",
            refinement_intent=bool(row["refinement_intent"]) if "refinement_intent" in keys else False,
            conversation_id=str(metadata.get("conversation_id") or ""),
            conversation_context=metadata.get("conversation_context") or {},
            _msg=msg,
            _port=port,
            _runner=runner,
        )

    def _get_queued_count(self, conn: sqlite3.Connection | None = None) -> int:
        if conn is not None:
            return int(conn.execute(
                "SELECT COUNT(*) FROM queued_jobs WHERE state = 'queued'"
            ).fetchone()[0])
        conn = self._get_conn()
        try:
            return int(conn.execute(
                "SELECT COUNT(*) FROM queued_jobs WHERE state = 'queued'"
            ).fetchone()[0])
        finally:
            conn.close()
