from __future__ import annotations

import logging
import os
import sqlite3
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from .common import (
    SupervisorServiceError,
)

log = logging.getLogger("conveyor.supervisor_service")

_SCHEMA_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()

_WEB_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS supervisor_repositories (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    canonical_path TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);

CREATE TABLE IF NOT EXISTS supervisor_worktrees (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    canonical_path TEXT NOT NULL UNIQUE,
    managed INTEGER NOT NULL DEFAULT 0,
    chat_session_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    branch TEXT,
    FOREIGN KEY(repo_id) REFERENCES supervisor_repositories(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sup_worktrees_repo ON supervisor_worktrees(repo_id);

CREATE TABLE IF NOT EXISTS supervisor_task_requests (
    request_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS supervisor_repo_validation (
    repo_id TEXT PRIMARY KEY,
    selected_json TEXT NOT NULL,
    specs_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(repo_id) REFERENCES supervisor_repositories(id) ON DELETE CASCADE
);
"""


# ---------------------------------------------------------------------------
# SQLite persistence (isolated from agent_supervisor.sqlite3 lock domain)
# ---------------------------------------------------------------------------

def _db_path(settings: Any) -> Path:
    mem_root = getattr(settings, "codex_memory_root", "") or ""
    if not mem_root:
        raise SupervisorServiceError(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "还没有配置存储目录",
        )
    state_dir = Path(os.path.realpath(os.path.expanduser(str(mem_root)))) / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / "supervisor_web.sqlite3"


def _connect(settings: Any) -> sqlite3.Connection:
    path = _db_path(settings)
    key = str(path)
    with _SCHEMA_INIT_LOCK:
        need_init = key not in _INITIALIZED_DBS or not path.exists()
    conn = sqlite3.connect(key, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    if need_init:
        with _SCHEMA_INIT_LOCK:
            if key not in _INITIALIZED_DBS or not path.exists():
                conn.executescript(_WEB_SCHEMA_SQL)
                _migrate_web_schema(conn)
                _INITIALIZED_DBS.add(key)
    return conn


def _migrate_web_schema(conn: sqlite3.Connection) -> None:
    """Additive columns for databases created by older builds."""
    repo_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(supervisor_repositories)").fetchall()}
    if "archived_at" not in repo_cols:
        try:
            conn.execute("ALTER TABLE supervisor_repositories ADD COLUMN archived_at TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(supervisor_worktrees)").fetchall()}
    if "branch" not in cols:
        # The branch a managed worktree was created on; the merge refuses to
        # commit/merge when the worktree HEAD has been moved to another branch.
        try:
            conn.execute("ALTER TABLE supervisor_worktrees ADD COLUMN branch TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
