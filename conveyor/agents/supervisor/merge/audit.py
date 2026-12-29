"""Merge audit rows in the supervisor state database."""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

from conveyor.agents.supervisor.service import common as service_common
from conveyor.agents.supervisor.service import git_paths
from conveyor.agents.supervisor.service import store as service_store

log = logging.getLogger("conveyor.supervisor_merge")

def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

# ---------------------------------------------------------------------------
# audit rows (`supervisor_merges`, in the same state DB as the service layer)
# ---------------------------------------------------------------------------
# Plain statements, not one script: each one auto-commits under
# `isolation_level=None`, so the table provably exists on disk before the insert.
_MERGE_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS supervisor_merges (
    id TEXT PRIMARY KEY,
    worktree_id TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    source_branch TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    merge_commit TEXT NOT NULL,
    created_at TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_sup_merges_repo ON supervisor_merges(repo_id)",
    "CREATE INDEX IF NOT EXISTS idx_sup_merges_worktree ON supervisor_merges(worktree_id)",
)

_AUDIT_INSERT_SQL = (
    "INSERT INTO supervisor_merges "
    "(id, worktree_id, repo_id, source_branch, target_branch, merge_commit, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)


def _audit_db(settings: Any) -> sqlite3.Connection:
    """Connection to the supervisor state DB (`service_store._db_path`) plus the audit table.

    Deliberately independent of `service_store._connect`: same file, same path resolution,
    no shared schema-init bookkeeping — so a reader and a writer can never end up
    looking at two different databases.
    """
    conn = sqlite3.connect(str(service_store._db_path(settings)), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        for statement in _MERGE_SCHEMA_STATEMENTS:
            conn.execute(statement)
    except sqlite3.Error:
        log.warning("supervisor_merges schema init failed", exc_info=True)
    return conn


def _record_audit(
    settings: Any,
    scope: dict[str, Any],
    *,
    source_branch: str,
    target_branch: str,
    merge_commit: str,
) -> bool:
    """Write the audit row; True only when it is durably readable afterwards.

    A DB failure must not fail a merge that already happened, but it must never
    pass silently either: the failure is logged with its traceback and the row
    is read back on the same connection.
    """
    audit_id = f"mrg-{os.urandom(8).hex()}"
    conn: sqlite3.Connection | None = None
    try:
        conn = _audit_db(settings)
        conn.execute(
            _AUDIT_INSERT_SQL,
            (
                audit_id,
                str(scope["worktree_id"]),
                str(scope["repo_id"]),
                source_branch,
                target_branch,
                merge_commit,
                _utc_now(),
            ),
        )
        # isolation_level=None -> autocommit; commit() is a no-op safety net.
        conn.commit()
        stored = conn.execute(
            "SELECT COUNT(*) FROM supervisor_merges WHERE id = ?", (audit_id,)
        ).fetchone()[0]
        if int(stored) != 1:
            log.error("merge audit row %s is not readable after insert", audit_id)
            return False
        return True
    except Exception:
        log.error(
            "merge audit insert failed for worktree %s",
            scope["worktree_id"],
            exc_info=True,
        )
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def list_merge_audit(settings: Any, *, worktree_id: Any = None) -> list[dict[str, Any]]:
    """Audit trail, newest first (read-only helper for operators/tests)."""
    service_common.require_enabled(settings)
    conn = _audit_db(settings)
    try:
        if worktree_id:
            wid = git_paths._validate_id_token(worktree_id, "worktree_id")
            rows = conn.execute(
                "SELECT * FROM supervisor_merges WHERE worktree_id = ? ORDER BY created_at DESC",
                (wid,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM supervisor_merges ORDER BY created_at DESC"
            ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]
