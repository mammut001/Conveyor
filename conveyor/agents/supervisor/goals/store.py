from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from conveyor.agents.supervisor.service import common as service_common
from conveyor.core.redaction import redact_text, truncate

from .constants import (
    EVAL_STALE_SECONDS,
    GOAL_MODE_OUTCOME,
    MAX_REASON_CHARS,
    MAX_TITLE_CHARS,
    TITLE_ELLIPSIS,
)

log = logging.getLogger("conveyor.supervisor_goals")

_SCHEMA_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int, int]] = set()
_REPLY_LOCKS_GUARD = threading.Lock()
_REPLY_LOCKS: dict[str, threading.Lock] = {}
_GOAL_INFLIGHT_STATES = service_common._INFLIGHT_STATES | frozenset({"pending_dispatch"})
_GOAL_ACTIVE_TASK_STATES = service_common._ACTIVE_WORKTREE_STATES | frozenset({"pending_dispatch"})


def _goal_reply_lock(goal_id: str) -> threading.Lock:
    with _REPLY_LOCKS_GUARD:
        lock = _REPLY_LOCKS.get(goal_id)
        if lock is None:
            lock = threading.Lock()
            _REPLY_LOCKS[goal_id] = lock
        return lock

_GOALS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS supervisor_goals (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    title TEXT NOT NULL,
    outcome TEXT NOT NULL,
    max_iterations INTEGER NOT NULL DEFAULT 5,
    role_overrides_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    question TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    stop_reason TEXT NOT NULL DEFAULT '',
    last_next_prompt TEXT NOT NULL DEFAULT '',
    deadline_at TEXT,
    mode TEXT NOT NULL DEFAULT 'outcome',
    resume_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    origin_session_id TEXT,
    last_digest_at TEXT,
    last_digest_rounds INTEGER
);

CREATE TABLE IF NOT EXISTS supervisor_goal_iterations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id TEXT NOT NULL,
    n INTEGER NOT NULL,
    task_id TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '',
    decision_reason TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    task_final_state TEXT NOT NULL DEFAULT '',
    evaluating INTEGER NOT NULL DEFAULT 0,
    evaluating_since TEXT NOT NULL DEFAULT '',
    passed INTEGER NOT NULL DEFAULT 0,
    round_title TEXT NOT NULL DEFAULT '',
    UNIQUE(goal_id, n)
);
CREATE INDEX IF NOT EXISTS idx_sup_goals_state ON supervisor_goals(state);
CREATE INDEX IF NOT EXISTS idx_sup_goal_iters_goal ON supervisor_goal_iterations(goal_id, n);

-- goal_notify.py: which (goal, state, updated_at) transitions the owner was already
-- told about. Survives restarts, so a second tick never repeats a notification.
CREATE TABLE IF NOT EXISTS supervisor_goal_notifications (
    goal_id TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (goal_id, state, updated_at)
);

-- Finish report idempotency: at most one web-chat finish report per goal.
CREATE TABLE IF NOT EXISTS supervisor_goal_reports (
    goal_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    card_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


_GOAL_SCHEMA_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("supervisor_goals", "deadline_at", "TEXT"),
    ("supervisor_goals", "mode", "TEXT NOT NULL DEFAULT 'outcome'"),
    ("supervisor_goals", "resume_at", "TEXT"),
    ("supervisor_goals", "consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("supervisor_goals", "origin_session_id", "TEXT"),
    ("supervisor_goals", "last_digest_at", "TEXT"),
    ("supervisor_goals", "last_digest_rounds", "INTEGER"),
    ("supervisor_goal_iterations", "passed", "INTEGER NOT NULL DEFAULT 0"),
    ("supervisor_goal_iterations", "round_title", "TEXT NOT NULL DEFAULT ''"),
)


def _now() -> datetime:
    """Return current UTC datetime. Tests patch this function for deterministic clocks."""
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc_dt.isoformat(timespec="seconds")


def _parse_utc(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utc_now() -> str:
    return _format_utc(_now())


def _deadline_passed(goal: dict[str, Any], *, at: datetime | None = None) -> bool:
    deadline_dt = _parse_utc(goal.get("deadline_at"))
    if deadline_dt is None:
        return False
    now_dt = at or _now()
    return now_dt >= deadline_dt


def _service_error(status: int | HTTPStatus, message: str, *, code: str | None = None) -> service_common.SupervisorServiceError:
    """HTTP-mappable error in the exact same JSON shape as every other supervisor route."""
    return service_common.SupervisorServiceError(status, message, code=code)


# ---------------------------------------------------------------------------
# SQLite persistence (sibling DB under the same supervisor state root)
# ---------------------------------------------------------------------------

def _db_path(settings: Any) -> Path:
    mem_root = getattr(settings, "codex_memory_root", "") or ""
    if not mem_root:
        raise _service_error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "supervisor storage root is not configured",
        )
    state_dir = Path(os.path.realpath(os.path.expanduser(str(mem_root)))) / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / "supervisor_goals.sqlite3"


def _migrate_schema(conn: sqlite3.Connection) -> None:
    table_cols: dict[str, set[str]] = {}
    for table, column, column_def in _GOAL_SCHEMA_MIGRATIONS:
        cols = table_cols.get(table)
        if cols is None:
            rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
            cols = {str(r["name"]) for r in rows}
            table_cols[table] = cols
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_def}")
            cols.add(column)


def _connect(settings: Any) -> sqlite3.Connection:
    path = _db_path(settings)
    key = str(path)
    st_before = path.stat() if path.exists() else None
    key_before = (key, st_before.st_dev, st_before.st_ino) if st_before is not None else None
    with _SCHEMA_INIT_LOCK:
        need_init = key_before is None or key_before not in _INITIALIZED_DBS
    conn = sqlite3.connect(key, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    if need_init:
        with _SCHEMA_INIT_LOCK:
            st = path.stat()
            cur_key = (key, st.st_dev, st.st_ino)
            if cur_key not in _INITIALIZED_DBS:
                conn.executescript(_GOALS_SCHEMA_SQL)
                _migrate_schema(conn)
                _INITIALIZED_DBS.add(cur_key)
    return conn


# ---------------------------------------------------------------------------
# Row shaping / validation helpers
# ---------------------------------------------------------------------------

def _decode_json_object(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def _goal_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = set(row.keys())
    raw_deadline = row["deadline_at"] if "deadline_at" in keys else None
    raw_mode = row["mode"] if "mode" in keys else GOAL_MODE_OUTCOME
    raw_resume = row["resume_at"] if "resume_at" in keys else None
    raw_consec = row["consecutive_failures"] if "consecutive_failures" in keys else 0
    raw_origin = row["origin_session_id"] if "origin_session_id" in keys else None
    raw_last_digest_at = row["last_digest_at"] if "last_digest_at" in keys else None
    raw_last_digest_rounds = row["last_digest_rounds"] if "last_digest_rounds" in keys else None
    return {
        "id": str(row["id"]),
        "repo_id": str(row["repo_id"]),
        "worktree_id": str(row["worktree_id"]),
        "title": str(row["title"]),
        "outcome": str(row["outcome"]),
        "max_iterations": int(row["max_iterations"]),
        "role_overrides": _decode_json_object(row["role_overrides_json"]),
        "state": str(row["state"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "question": str(row["question"] or ""),
        "summary": str(row["summary"] or ""),
        "stop_reason": str(row["stop_reason"] or ""),
        "last_next_prompt": str(row["last_next_prompt"] or ""),
        "deadline_at": str(raw_deadline) if raw_deadline else None,
        "mode": str(raw_mode or GOAL_MODE_OUTCOME),
        "resume_at": str(raw_resume) if raw_resume else None,
        "consecutive_failures": int(raw_consec or 0),
        "origin_session_id": str(raw_origin).strip() if raw_origin else None,
        "last_digest_at": str(raw_last_digest_at) if raw_last_digest_at else None,
        "last_digest_rounds": int(raw_last_digest_rounds) if raw_last_digest_rounds is not None else None,
    }


def _iteration_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = set(row.keys())
    raw_passed = row["passed"] if "passed" in keys else 0
    raw_title = row["round_title"] if "round_title" in keys else ""
    return {
        "n": int(row["n"]),
        "task_id": str(row["task_id"] or ""),
        "prompt": str(row["prompt"] or ""),
        "decision": str(row["decision"] or ""),
        "decision_reason": str(row["decision_reason"] or ""),
        "started_at": str(row["started_at"] or ""),
        "finished_at": str(row["finished_at"] or ""),
        "task_final_state": str(row["task_final_state"] or ""),
        "passed": bool(raw_passed),
        "round_title": str(raw_title or ""),
    }


def _iteration_ran(iteration: dict[str, Any]) -> bool:
    return bool(
        iteration.get("task_id")
        or iteration.get("decision")
        or iteration.get("task_final_state")
    )


def _iteration_completed(iteration: dict[str, Any]) -> bool:
    return bool(
        iteration.get("finished_at")
        or iteration.get("decision")
        or iteration.get("task_final_state")
    )


def digests_enabled(settings: Any) -> bool:
    """Off switch: ``CONVEYOR_GOAL_DIGESTS=false`` (`Settings.goal_digests_enabled`)."""
    return bool(getattr(settings, "goal_digests_enabled", True))


def _get_goal_row(settings: Any, goal_id: Any) -> dict[str, Any]:
    if not isinstance(goal_id, str) or not goal_id.strip():
        raise _service_error(HTTPStatus.BAD_REQUEST, "goal_id is required", code="invalid_goal_id")
    gid = goal_id.strip()
    conn = _connect(settings)
    try:
        row = conn.execute("SELECT * FROM supervisor_goals WHERE id = ?", (gid,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise _service_error(HTTPStatus.NOT_FOUND, f"目标不存在: {gid}", code="goal_not_found")
    return _goal_row_to_dict(row)


def _iterations(
    settings: Any,
    goal_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    owns_conn = conn is None
    if owns_conn:
        conn = _connect(settings)
    try:
        rows = conn.execute(
            "SELECT * FROM supervisor_goal_iterations WHERE goal_id = ? ORDER BY n ASC",
            (goal_id,),
        ).fetchall()
    finally:
        if owns_conn:
            conn.close()
    return [_iteration_row_to_dict(r) for r in rows]


def _update_goal(settings: Any, goal_id: str, **fields: Any) -> dict[str, Any]:
    if not fields:
        return _get_goal_row(settings, goal_id)
    allowed = {
        "state",
        "question",
        "summary",
        "stop_reason",
        "last_next_prompt",
        "updated_at",
        "max_iterations",
        "deadline_at",
        "mode",
        "resume_at",
        "consecutive_failures",
        "last_digest_at",
        "last_digest_rounds",
    }
    assignments = []
    values: list[Any] = []
    for key, value in fields.items():
        if key not in allowed:
            raise KeyError(f"unsupported goal field: {key}")
        assignments.append(f"{key} = ?")
        values.append(value)
    values.append(goal_id)
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            f"UPDATE supervisor_goals SET {', '.join(assignments)} WHERE id = ?",
            values,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return _get_goal_row(settings, goal_id)


# ---------------------------------------------------------------------------
# Iteration persistence helpers
# ---------------------------------------------------------------------------

def _ensure_iteration(settings: Any, goal_id: str, n: int, prompt: str) -> dict[str, Any]:
    """Insert iteration `n` when absent (idempotent), then return the stored row."""
    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT OR IGNORE INTO supervisor_goal_iterations
               (goal_id, n, task_id, prompt, decision, decision_reason,
                started_at, finished_at, task_final_state, evaluating, evaluating_since)
               VALUES (?, ?, '', ?, '', '', ?, '', '', 0, '')""",
            (goal_id, n, prompt, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM supervisor_goal_iterations WHERE goal_id = ? AND n = ?",
            (goal_id, n),
        ).fetchone()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if row is None:  # pragma: no cover - defensive
        raise _service_error(HTTPStatus.INTERNAL_SERVER_ERROR, "无法记录目标轮次")
    return _iteration_row_to_dict(row)


def _set_iteration_task(settings: Any, goal_id: str, n: int, task_id: str) -> None:
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE supervisor_goal_iterations SET task_id = ? WHERE goal_id = ? AND n = ?",
            (task_id, goal_id, n),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _clear_iteration_task(settings: Any, goal_id: str, n: int) -> None:
    """Forget a task that never ran, so the next tick can create a fresh one."""
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE supervisor_goal_iterations SET task_id = '' WHERE goal_id = ? AND n = ?",
            (goal_id, n),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _clear_iteration_for_retry(settings: Any, goal_id: str, n: int) -> None:
    """Reset task_id and claim flags so the same iteration `n` can retry after quota pause."""
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """UPDATE supervisor_goal_iterations
               SET task_id = '', evaluating = 0, evaluating_since = ''
               WHERE goal_id = ? AND n = ?""",
            (goal_id, n),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _claim_iteration(settings: Any, goal_id: str, n: int) -> bool:
    """Atomically claim an iteration for evaluation.

    Returns False when another tick is already evaluating it, or when it already
    carries a decision (evaluation is idempotent: never re-evaluated). A claim
    left behind by a crashed tick is taken over once it is older than
    `EVAL_STALE_SECONDS`.
    """
    now = _utc_now()
    try:
        stale_cutoff = _format_utc(
            datetime.fromtimestamp(_now().timestamp() - EVAL_STALE_SECONDS, tz=timezone.utc)
        )
    except Exception:  # pragma: no cover - defensive
        stale_cutoff = ""
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """UPDATE supervisor_goal_iterations
               SET evaluating = 1, evaluating_since = ?
               WHERE goal_id = ? AND n = ?
                 AND (decision = '' OR decision IS NULL)
                 AND (evaluating = 0 OR evaluating_since = '' OR evaluating_since < ?)""",
            (now, goal_id, n, stale_cutoff),
        )
        claimed = cur.rowcount == 1
        if claimed:
            conn.commit()
        else:
            conn.rollback()
        return claimed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _display_title(text: str) -> str:
    """One-line title: whitespace collapsed, cut at `MAX_TITLE_CHARS` with 「…」.

    Never the `...[truncated]` marker from `truncate()` (an 81-character single-line
    outcome used to collapse into nothing but that marker).
    """
    collapsed = " ".join(redact_text(str(text or "")).split())
    if len(collapsed) > MAX_TITLE_CHARS:
        return collapsed[:MAX_TITLE_CHARS] + TITLE_ELLIPSIS
    return collapsed


def _record_decision(
    settings: Any,
    goal_id: str,
    n: int,
    *,
    decision: str,
    reason: str,
    task_state: str,
    passed: bool = False,
    round_title: str = "",
) -> None:
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """UPDATE supervisor_goal_iterations
               SET decision = ?, decision_reason = ?, task_final_state = ?,
                   finished_at = ?, passed = ?, round_title = ?,
                   evaluating = 0, evaluating_since = ''
               WHERE goal_id = ? AND n = ?""",
            (
                decision,
                truncate(redact_text(str(reason or "")), MAX_REASON_CHARS),
                str(task_state or ""),
                _utc_now(),
                1 if passed else 0,
                _display_title(round_title) if round_title else "",
                goal_id,
                n,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
