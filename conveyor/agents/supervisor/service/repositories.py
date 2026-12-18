from __future__ import annotations

import logging
import os
import sqlite3
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from conveyor.agents import agent_supervisor as ags

from .common import (
    MAX_NAME_CHARS,
    SupervisorServiceError,
    _ACTIVE_WORKTREE_STATES,
    _utc_now,
    require_enabled,
)
from .git_paths import (
    _canonical_internal_path,
    _detect_default_branch,
    _validate_id_token,
    validate_git_repository_root,
)
from .store import (
    _connect,
)
from .worktrees import (
    _active_tasks_by_worktree,
    _sync_repo_worktrees,
)

log = logging.getLogger("conveyor.supervisor_service")

def _format_repository(
    settings: Any,
    repo_row: dict[str, Any],
    *,
    active_by_wt: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    canon_repo = str(repo_row["canonical_path"])
    worktrees = _sync_repo_worktrees(settings, repo_row, active_by_wt=active_by_wt)
    raw_archived = repo_row.get("archived_at")
    archived_at = str(raw_archived).strip() if raw_archived else None
    return {
        "id": str(repo_row["id"]),
        "name": str(repo_row["name"]),
        "path": canon_repo,
        "validation_source": _repo_validation_source(settings, str(repo_row["id"])),
        "default_branch": _detect_default_branch(settings, canon_repo),
        "created_at": str(repo_row["created_at"]),
        "archived_at": archived_at or None,
        "worktrees": worktrees,
    }


def _repo_validation_source(settings: Any, repo_id: str) -> str:
    """Per-repository validation source: 'env' | 'repo' | 'none'.

    Lets the UI warn about missing checks without an extra call. Lazy import
    keeps supervisor_validation (which lazily imports this module) cycle-free.
    """
    try:
        from conveyor.agents import supervisor_validation

        return supervisor_validation.compute_validation_source(settings, repo_id)
    except Exception:
        return "none"


def register_repository(
    settings: Any,
    *,
    path: Any,
    name: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Validate and register a canonical git repository root. Idempotent on canonical duplicates."""
    require_enabled(settings)
    canon_repo = validate_git_repository_root(settings, path)

    clean_name = ""
    if name is not None:
        if not isinstance(name, str):
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "名称需要是文字",
                code="invalid_name",
            )
        clean_name = name.strip()
        if len(clean_name) > MAX_NAME_CHARS or any(ch in clean_name for ch in ("\x00", "\r", "\n")):
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"名称长度不能超过 {MAX_NAME_CHARS} 个字符",
                code="invalid_name",
            )
    repo_name = clean_name or Path(canon_repo).name or "repository"

    now = _utc_now()
    created = False
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM supervisor_repositories WHERE canonical_path = ?",
            (canon_repo,),
        ).fetchone()
        if existing is not None:
            repo_row = dict(existing)
            if clean_name and clean_name != repo_row["name"]:
                conn.execute(
                    "UPDATE supervisor_repositories SET name = ?, updated_at = ? WHERE id = ?",
                    (clean_name, now, repo_row["id"]),
                )
                repo_row["name"] = clean_name
                repo_row["updated_at"] = now
            conn.commit()
        else:
            repo_id = f"repo-{os.urandom(6).hex()}"
            conn.execute(
                """INSERT INTO supervisor_repositories
                   (id, name, canonical_path, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (repo_id, repo_name, canon_repo, now, now),
            )
            repo_row = {
                "id": repo_id,
                "name": repo_name,
                "canonical_path": canon_repo,
                "created_at": now,
                "updated_at": now,
                "archived_at": None,
            }
            created = True
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return _format_repository(settings, repo_row), created


def list_repositories(settings: Any, *, include_archived: bool = False) -> list[dict[str, Any]]:
    require_enabled(settings)
    conn = _connect(settings)
    try:
        sql = "SELECT * FROM supervisor_repositories"
        if not include_archived:
            sql += " WHERE archived_at IS NULL OR TRIM(archived_at) = ''"
        sql += " ORDER BY created_at ASC, id ASC"
        rows = [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()
    active_map = _active_tasks_by_worktree(settings)
    return [_format_repository(settings, row, active_by_wt=active_map) for row in rows]


def _repo_has_active_task(settings: Any, repo_row: dict[str, Any]) -> bool:
    """True when any worktree or task belonging to this repo is still active."""
    rid = str(repo_row["id"])
    canon_repo = _canonical_internal_path(str(repo_row["canonical_path"]))
    conn = _connect(settings)
    try:
        wt_paths = {
            _canonical_internal_path(str(r["canonical_path"]))
            for r in conn.execute(
                "SELECT canonical_path FROM supervisor_worktrees WHERE repo_id = ?",
                (rid,),
            ).fetchall()
        }
    finally:
        conn.close()
    if canon_repo:
        wt_paths.add(canon_repo)
    for wt_path in wt_paths:
        if wt_path and ags.has_active_task_for_worktree(settings, wt_path):
            return True
    for task in ags.list_tasks(settings, limit=500):
        if str(task.get("state") or "") not in _ACTIVE_WORKTREE_STATES:
            continue
        meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        if meta.get("repo_id") == rid:
            return True
        if canon_repo and _canonical_internal_path(str(task.get("repo_path") or "")) == canon_repo:
            return True
        if _canonical_internal_path(str(task.get("worktree_path") or "")) in wt_paths:
            return True
    return False


def _repo_has_running_goal(settings: Any, repo_id: str) -> bool:
    """True when the goals DB has a running/waiting goal for `repo_id`."""
    try:
        from conveyor.agents import supervisor_goals as goals_mod

        db_file = goals_mod._db_path(settings)
    except Exception:
        return False
    if not Path(db_file).exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{quote(str(db_file))}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return False
    try:
        conn.row_factory = sqlite3.Row
        active_states = (
            goals_mod.GOAL_RUNNING,
            goals_mod.GOAL_WAITING_QUOTA,
            goals_mod.GOAL_WAITING_USER,
        )
        placeholders = ",".join("?" for _ in active_states)
        row = conn.execute(
            f"SELECT 1 FROM supervisor_goals WHERE repo_id = ? AND state IN ({placeholders}) LIMIT 1",
            (repo_id, *active_states),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def archive_repository(settings: Any, repo_id: str) -> dict[str, Any]:
    """Hide a repository from active lists without touching code, branches, or history."""
    require_enabled(settings)
    repo_row = _get_repo_row(settings, repo_id)
    rid = str(repo_row["id"])
    if _repo_has_running_goal(settings, rid) or _repo_has_active_task(settings, repo_row):
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "这个项目还有正在跑的目标或任务，先停下再归档。",
            code="repository_busy",
        )
    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """UPDATE supervisor_repositories
               SET archived_at = COALESCE(NULLIF(TRIM(archived_at), ''), ?),
                   updated_at = ?
               WHERE id = ?""",
            (now, now, rid),
        )
        updated = conn.execute(
            "SELECT * FROM supervisor_repositories WHERE id = ?",
            (rid,),
        ).fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    assert updated is not None
    return _format_repository(settings, dict(updated))


def unarchive_repository(settings: Any, repo_id: str) -> dict[str, Any]:
    """Restore an archived repository back into the active project list."""
    require_enabled(settings)
    repo_row = _get_repo_row(settings, repo_id)
    rid = str(repo_row["id"])
    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE supervisor_repositories SET archived_at = NULL, updated_at = ? WHERE id = ?",
            (now, rid),
        )
        updated = conn.execute(
            "SELECT * FROM supervisor_repositories WHERE id = ?",
            (rid,),
        ).fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    assert updated is not None
    return _format_repository(settings, dict(updated))


def _get_repo_row(settings: Any, repo_id: str) -> dict[str, Any]:
    rid = _validate_id_token(repo_id, "repo_id")
    conn = _connect(settings)
    try:
        row = conn.execute(
            "SELECT * FROM supervisor_repositories WHERE id = ?",
            (rid,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SupervisorServiceError(
            HTTPStatus.NOT_FOUND,
            f"找不到这个仓库（{rid}）",
            code="repository_not_found",
        )
    return dict(row)
