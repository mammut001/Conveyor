from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

log = logging.getLogger("agent_supervisor")

_LOCK = threading.Lock()
_SCHEMA_LOCK = threading.Lock()

SCHEMA_VERSION = 4
_INITIALIZED_DBS: dict[tuple[str, int, int], int] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _time_in(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() + seconds, tz=timezone.utc).isoformat()


def _parse_iso_ts(value: Any) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _canonical_path(path: str | os.PathLike[str] | None) -> str:
    """Resolve symlinks (/tmp -> /private/tmp), relative segments, and trailing slashes."""
    if path is None:
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    expanded = os.path.expanduser(raw)
    if expanded != "/":
        expanded = expanded.rstrip("/") or "/"
    try:
        resolved = os.path.realpath(expanded)
    except (OSError, ValueError):
        resolved = os.path.abspath(expanded)
    if resolved != "/":
        resolved = resolved.rstrip("/") or "/"
    return resolved


def _root(settings: Any) -> Path:
    root = Path(_canonical_path(getattr(settings, "codex_memory_root", Path.home() / ".codex")))
    (root / "state").mkdir(parents=True, exist_ok=True)
    return root


def _evidence_root(settings: Any) -> Path:
    path = _root(settings) / "state" / "agent_supervisor_evidence"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _db_path(settings: Any) -> Path:
    return _root(settings) / "state" / "agent_supervisor.sqlite3"


def _db_cache_key(path: Path) -> tuple[str, int, int] | None:
    try:
        st = os.stat(path)
        return (_canonical_path(path), st.st_dev, st.st_ino)
    except OSError:
        return None


def _ensure_schema(path: Path) -> None:
    """Initialize or migrate SQLite schema at most once per DB file/version.

    Already-migrated databases run no migration at all; the one thing they may
    still write is the ``usage_recording_since`` stamp, and only while it is
    missing (a v4 database created before that stamp existed).
    """
    key = _db_cache_key(path)
    if key is not None and _INITIALIZED_DBS.get(key) == SCHEMA_VERSION:
        return
    with _SCHEMA_LOCK:
        key = _db_cache_key(path)
        if key is not None and _INITIALIZED_DBS.get(key) == SCHEMA_VERSION:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 10000")
            if existed:
                ver_row = conn.execute("PRAGMA user_version").fetchone()
                current_version = int(ver_row[0]) if ver_row else 0
                if current_version >= SCHEMA_VERSION:
                    has_tasks = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='supervisor_tasks'"
                    ).fetchone()
                    if has_tasks is not None:
                        # Already at this version: the only thing that can still be
                        # missing is the recording stamp (a v4 database created
                        # before the meta table existed). Once the row is there
                        # the stamp call is a single read and no write.
                        _stamp_usage_recording_since(conn, own_transaction=True)
                        new_key = _db_cache_key(path)
                        if new_key is not None:
                            _INITIALIZED_DBS[new_key] = SCHEMA_VERSION
                        return
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for raw_stmt in _SCHEMA_STATEMENTS:
                    stmt = raw_stmt.strip()
                    if stmt:
                        conn.execute(stmt)
                for table_name, col_name, col_ddl in _SCHEMA_MIGRATION_COLUMNS:
                    existing_cols = {
                        str(r[1])
                        for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
                    }
                    if col_name not in existing_cols:
                        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}")
                _stamp_usage_recording_since(conn, own_transaction=False)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            new_key = _db_cache_key(path)
            if new_key is not None:
                _INITIALIZED_DBS[new_key] = SCHEMA_VERSION
        finally:
            conn.close()


def _connect(settings: Any) -> sqlite3.Connection:
    path = _db_path(settings)
    _ensure_schema(path)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _connect_ro(settings: Any) -> sqlite3.Connection:
    """Read-only SQLite connection: never acquires write locks or mutates schema."""
    path = _db_path(settings)
    _ensure_schema(path)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA query_only = ON")
    return conn


_SCHEMA_MAIN = """
CREATE TABLE IF NOT EXISTS supervisor_tasks (
    id TEXT PRIMARY KEY,
    goal TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    worktree_path TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    current_sha TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT '',
    coordinator_model TEXT NOT NULL DEFAULT '',
    analyst_model TEXT NOT NULL DEFAULT '',
    implementer_executor TEXT NOT NULL DEFAULT '',
    reviewer_model TEXT NOT NULL DEFAULT '',
    repair_round INTEGER NOT NULL DEFAULT 0,
    max_repair_rounds INTEGER NOT NULL DEFAULT 3,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT NOT NULL DEFAULT '',
    content_fingerprint TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_supervisor_tasks_state ON supervisor_tasks(state);
CREATE INDEX IF NOT EXISTS idx_supervisor_tasks_worktree ON supervisor_tasks(worktree_path);

CREATE TABLE IF NOT EXISTS supervisor_handoffs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    from_role TEXT NOT NULL,
    to_role TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    sha TEXT NOT NULL DEFAULT '',
    evidence_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES supervisor_tasks(id)
);
CREATE INDEX IF NOT EXISTS idx_supervisor_handoffs_task ON supervisor_handoffs(task_id, created_at);

CREATE TABLE IF NOT EXISTS supervisor_acceptance (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    sha TEXT NOT NULL,
    passed INTEGER NOT NULL,
    issues_json TEXT NOT NULL DEFAULT '[]',
    evidence TEXT NOT NULL DEFAULT '',
    evidence_path TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    self_reported_checks_json TEXT NOT NULL DEFAULT '[]',
    executed_checks_json TEXT NOT NULL DEFAULT '[]',
    evidence_source TEXT NOT NULL DEFAULT 'unverified',
    provenance_verified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES supervisor_tasks(id)
);
CREATE INDEX IF NOT EXISTS idx_supervisor_acceptance_task ON supervisor_acceptance(task_id, created_at);

CREATE TABLE IF NOT EXISTS supervisor_locks (
    worktree_path TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    owner_identity TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER,
    owner_process_identity TEXT NOT NULL DEFAULT '',
    writer_pid INTEGER,
    writer_pgid INTEGER,
    writer_identity TEXT NOT NULL DEFAULT '',
    writer_status TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS supervisor_executions (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    role TEXT NOT NULL,
    executor TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    prompt_sha256 TEXT NOT NULL DEFAULT '',
    pid INTEGER,
    pgid INTEGER,
    process_identity TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER,
    owner_process_identity TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    exit_code INTEGER,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    result_path TEXT NOT NULL DEFAULT '',
    evidence_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_supervisor_executions_task ON supervisor_executions(task_id, started_at);
CREATE INDEX IF NOT EXISTS idx_supervisor_executions_status ON supervisor_executions(status);

-- Per-executor-run model usage (I1): one row per run that reported usage.
-- Executors that report no usage store nothing here, so an absent row means
-- "unknown", never zero.
CREATE TABLE IF NOT EXISTS supervisor_execution_usage (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    executor TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_supervisor_execution_usage_task ON supervisor_execution_usage(task_id);
-- The one-off recording stamp lives in supervisor_meta, created by
-- _stamp_usage_recording_since (see _SCHEMA_META_TABLE).

CREATE TABLE IF NOT EXISTS supervisor_deployments (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    source_machine TEXT NOT NULL DEFAULT '',
    target_machine TEXT NOT NULL DEFAULT '',
    build_version TEXT NOT NULL DEFAULT '',
    live_version TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_supervisor_deployments_task ON supervisor_deployments(task_id);

CREATE TABLE IF NOT EXISTS supervisor_deployment_stages (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    detail TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    finished_at TEXT,
    FOREIGN KEY(run_id) REFERENCES supervisor_deployments(id)
);
CREATE INDEX IF NOT EXISTS idx_supervisor_deployment_stages_run ON supervisor_deployment_stages(run_id, stage);
"""

_SCHEMA_STATEMENTS = tuple(s.strip() for s in _SCHEMA_MAIN.split(";") if s.strip())

# Meta row holding the instant per-run usage recording began. Runs that started
# before it simply predate recording, which is NOT the same as "this executor
# failed to report"; the stamp is written once and never rewritten.
_USAGE_RECORDING_SINCE_KEY = "usage_recording_since"
_SCHEMA_META_TABLE = """CREATE TABLE IF NOT EXISTS supervisor_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)"""

_SCHEMA_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("supervisor_tasks", "content_fingerprint", "TEXT NOT NULL DEFAULT ''"),
    ("supervisor_acceptance", "evidence_path", "TEXT NOT NULL DEFAULT ''"),
    ("supervisor_acceptance", "fingerprint", "TEXT NOT NULL DEFAULT ''"),
    ("supervisor_acceptance", "self_reported_checks_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("supervisor_acceptance", "executed_checks_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("supervisor_acceptance", "evidence_source", "TEXT NOT NULL DEFAULT 'unverified'"),
    ("supervisor_acceptance", "provenance_verified", "INTEGER NOT NULL DEFAULT 0"),
    ("supervisor_locks", "owner_identity", "TEXT NOT NULL DEFAULT ''"),
    ("supervisor_locks", "owner_pid", "INTEGER"),
    ("supervisor_locks", "owner_process_identity", "TEXT NOT NULL DEFAULT ''"),
    ("supervisor_locks", "writer_pid", "INTEGER"),
    ("supervisor_locks", "writer_pgid", "INTEGER"),
    ("supervisor_locks", "writer_identity", "TEXT NOT NULL DEFAULT ''"),
    ("supervisor_locks", "writer_status", "TEXT NOT NULL DEFAULT ''"),
    ("supervisor_executions", "owner_pid", "INTEGER"),
    ("supervisor_executions", "owner_process_identity", "TEXT NOT NULL DEFAULT ''"),
)


def _stamp_usage_recording_since(conn: sqlite3.Connection, *, own_transaction: bool) -> None:
    """Write ``usage_recording_since`` once, the first time this DB is opened.

    Called right after ``supervisor_execution_usage`` exists (fresh v4 migration)
    and on the first open of an already-migrated database, so a database that
    predates recording gets a stamp the moment it is upgraded. The value is
    never rewritten: it marks when recording began, not when we last looked.
    """
    try:
        conn.execute(_SCHEMA_META_TABLE)
        row = conn.execute("SELECT value FROM supervisor_meta WHERE key = ?",
                           (_USAGE_RECORDING_SINCE_KEY,)).fetchone()
    except sqlite3.Error:
        return
    if row is not None and str(row[0] or "").strip():
        return
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT OR IGNORE INTO supervisor_meta (key, value) VALUES (?, ?)",
                     (_USAGE_RECORDING_SINCE_KEY, _utc_now()))
        if own_transaction:
            conn.execute("COMMIT")
    except Exception:
        if own_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    if "metadata_json" in data and isinstance(data["metadata_json"], str):
        try:
            data["metadata"] = json.loads(data["metadata_json"] or "{}")
        except Exception:
            data["metadata"] = {}
    if "issues_json" in data and isinstance(data.get("issues_json"), str):
        try:
            data["issues"] = json.loads(data["issues_json"] or "[]")
        except Exception:
            data["issues"] = []
    if "self_reported_checks_json" in data and isinstance(data.get("self_reported_checks_json"), str):
        try:
            data["self_reported_checks"] = json.loads(data["self_reported_checks_json"] or "[]")
        except Exception:
            data["self_reported_checks"] = []
    if "executed_checks_json" in data and isinstance(data.get("executed_checks_json"), str):
        try:
            data["executed_checks"] = json.loads(data["executed_checks_json"] or "[]")
        except Exception:
            data["executed_checks"] = []
    if "passed" in data:
        data["passed"] = bool(data["passed"])
    if "provenance_verified" in data:
        data["provenance_verified"] = bool(data["provenance_verified"])
    return data
