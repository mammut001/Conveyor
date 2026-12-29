"""Goal rows consulted while a worktree is merged."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

from conveyor.agents.supervisor.goals import constants as goal_constants
from conveyor.agents.supervisor.goals import store as goal_store
from conveyor.agents.supervisor.merge.errors import MAX_MESSAGE_CHARS
from conveyor.agents.supervisor.runtime import locks as runtime_locks

DEFAULT_COMMIT_MESSAGE = "Conveyor：任务改动"
GOAL_COMMIT_MESSAGE_TEMPLATE = "Conveyor：{title}"

# ---------------------------------------------------------------------------
# rule 2: no active task / running goal on the worktree
# ---------------------------------------------------------------------------

def _goals_db_rows(settings: Any, sql: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
    """Read-only rows from the goals DB; empty when it does not exist yet."""
    try:
        db_file = goal_store._db_path(settings)
    except Exception:
        return []
    if not Path(db_file).exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{quote(str(db_file))}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return []
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _running_goal_ids(settings: Any, worktree_id: str) -> list[str]:
    """Goal ids still `running` or `waiting_quota` on this worktree (the goals DB may not exist yet)."""
    rows = _goals_db_rows(
        settings,
        "SELECT id, state FROM supervisor_goals WHERE worktree_id = ?",
        (worktree_id,),
    )
    active_states = (goal_constants.GOAL_RUNNING, goal_constants.GOAL_WAITING_QUOTA)
    return [str(row["id"]) for row in rows if str(row["state"] or "") in active_states]


def _busy_message(settings: Any, scope: dict[str, Any]) -> str:
    worktree_path = str(scope["worktree_path"])
    if runtime_locks.has_active_task_for_worktree(settings, worktree_path):
        return "这个 worktree 上还有正在跑的任务，等它结束后再合并"
    running = _running_goal_ids(settings, str(scope["worktree_id"]))
    if running:
        joined = "、".join(running[:3])
        return f"这个 worktree 上还有正在跑的目标（{joined}），等它结束后再合并"
    return ""

# ---------------------------------------------------------------------------
# default commit message
# ---------------------------------------------------------------------------

def _goal_title_for_commit(settings: Any, worktree_id: str) -> str:
    """Title of the goal that owns this worktree (achieved first, else latest)."""
    rows = _goals_db_rows(
        settings,
        "SELECT title, state, created_at FROM supervisor_goals WHERE worktree_id = ?",
        (worktree_id,),
    )
    if not rows:
        return ""
    # Newest first, then (stable) the achieved goal of this worktree wins.
    ranked = sorted(rows, key=lambda r: str(r["created_at"] or ""), reverse=True)
    ranked.sort(key=lambda r: 0 if str(r["state"] or "") == goal_constants.GOAL_ACHIEVED else 1)
    return str(ranked[0]["title"] or "").strip()


def _default_commit_message(settings: Any, scope: dict[str, Any]) -> str:
    title = _goal_title_for_commit(settings, str(scope["worktree_id"]))
    if title:
        return GOAL_COMMIT_MESSAGE_TEMPLATE.format(title=title[:MAX_MESSAGE_CHARS])
    return DEFAULT_COMMIT_MESSAGE
