from __future__ import annotations

import logging
import os
import sqlite3
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.transcript_store import get_transcript_store, session_identity

from .common import (
    SUPERVISOR_CHAT_PREFIX,
    SupervisorServiceError,
    WEB_CHANNEL,
    WEB_OPERATOR_ID,
    _ACTIVE_WORKTREE_STATES,
    _utc_now,
    require_enabled,
)
from .git_paths import (
    _canonical_internal_path,
    _detect_default_branch,
    _managed_worktree_root,
    _path_occupied,
    _run_git,
    _validate_base_ref,
    _validate_branch_name,
    _validate_id_token,
)
from .store import (
    _connect,
)

log = logging.getLogger("conveyor.supervisor_service")

# ---------------------------------------------------------------------------
# Worktree enumeration, persistence, and session binding
# ---------------------------------------------------------------------------

def _enumerate_git_worktrees(settings: Any, canon_repo: str) -> list[dict[str, Any]]:
    if not Path(canon_repo).is_dir():
        return []
    proc = _run_git(settings, canon_repo, ["worktree", "list", "--porcelain"], timeout=10.0)
    if proc.returncode != 0:
        return []

    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    def _flush(item: dict[str, Any]) -> None:
        raw_wt = item.get("raw_path")
        if not raw_wt:
            return
        wt_canon = os.path.realpath(raw_wt)
        # A folder that was deleted on disk leaves a *prunable* entry behind: it is
        # no usable worktree, but the branch and every commit on it survive. The
        # entry is kept (flagged ``missing``) so `_sync_repo_worktrees` can still
        # show a worktree Conveyor itself manages instead of silently dropping it.
        entries.append({
            "path": wt_canon,
            "head": str(item.get("head") or ""),
            "branch": str(item.get("branch") or ""),
            "detached": bool(item.get("detached", False)),
            "git_locked": bool(item.get("locked", False)),
            "missing": not Path(wt_canon).is_dir(),
        })

    for line in proc.stdout.splitlines():
        if not line.strip():
            if current:
                _flush(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                _flush(current)
            current = {"raw_path": line[len("worktree "):].strip()}
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            if ref.startswith("refs/heads/"):
                current["branch"] = ref[len("refs/heads/"):]
            else:
                current["branch"] = ref
        elif line.strip() == "bare":
            # A bare repository is not a worktree, so it has nothing to list.
            if current.get("raw_path") and os.path.realpath(current["raw_path"]) == canon_repo:
                return []
        elif line.strip() == "detached":
            current["detached"] = True
        elif line.startswith("locked"):
            current["locked"] = True
    if current:
        _flush(current)
    return entries


def _ensure_worktree_transcript_session(
    settings: Any,
    *,
    wt_id: str,
    repo_name: str,
    branch_label: str,
    chat_session_id: str | None = None,
) -> str:
    source_chat_id = f"{SUPERVISOR_CHAT_PREFIX}{wt_id}"
    durable_id = chat_session_id or session_identity(WEB_CHANNEL, source_chat_id, WEB_OPERATOR_ID)
    title = f"Code · {repo_name} ({branch_label or 'detached'})"
    get_transcript_store(settings).insert_session_if_absent(
        durable_id,
        channel=WEB_CHANNEL,
        operator_id=WEB_OPERATOR_ID,
        source_chat_id=source_chat_id,
        title=title,
    )
    return durable_id


def _active_tasks_by_worktree(settings: Any) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    for task in ags.list_tasks(settings, limit=500):
        if task.get("state") not in _ACTIVE_WORKTREE_STATES:
            continue
        wp = _canonical_internal_path(str(task.get("worktree_path") or ""))
        if wp and wp not in mapping:
            mapping[wp] = task
    return mapping


def _repo_branch_exists(settings: Any, canon_repo: str, branch: Any) -> bool:
    """True when the branch itself still exists — the commits survive a deleted folder."""
    cleaned = str(branch or "").strip()
    if not cleaned or cleaned.startswith("-"):
        return False
    proc = _run_git(
        settings,
        canon_repo,
        ["show-ref", "--verify", "--quiet", f"refs/heads/{cleaned}"],
        timeout=5.0,
    )
    return proc.returncode == 0


def _branch_commits_ahead_of_default(settings: Any, canon_repo: str, branch: str) -> int:
    """Cheap `ahead_of_base` for a worktree whose folder is gone: count from the default branch."""
    base = _detect_default_branch(settings, canon_repo) or ""
    if not base or not _repo_branch_exists(settings, canon_repo, base):
        return 0
    proc = _run_git(
        settings,
        canon_repo,
        ["rev-list", "--count", f"refs/heads/{base}..refs/heads/{branch}"],
        timeout=8.0,
    )
    if proc.returncode != 0:
        return 0
    try:
        return max(0, int(proc.stdout.strip() or "0"))
    except ValueError:
        return 0


def _missing_worktree_view(
    settings: Any,
    *,
    repo_id: str,
    repo_name: str,
    canon_repo: str,
    row: dict[str, Any],
    git_entry: dict[str, Any] | None,
    active_map: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """List view for a managed worktree whose folder is gone but whose branch lives on.

    Returns None when there is nothing left to show or restore: an unmanaged row,
    a folder that is actually there, or a branch git no longer knows. The row and
    the branch are never touched here — only reported.
    """
    wt_path = str(row.get("canonical_path") or "")
    if not wt_path or wt_path == canon_repo or not bool(row.get("managed")):
        return None
    if Path(wt_path).is_dir():
        return None
    branch = str(row.get("branch") or (git_entry or {}).get("branch") or "").strip()
    if not branch or not _repo_branch_exists(settings, canon_repo, branch):
        return None
    head = str((git_entry or {}).get("head") or "").strip()
    if not head:
        head = _run_git(
            settings,
            canon_repo,
            ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
            timeout=5.0,
        ).stdout.strip()
    if not head:
        return None

    wt_id = str(row["id"])
    chat_sid = _ensure_worktree_transcript_session(
        settings,
        wt_id=wt_id,
        repo_name=repo_name,
        branch_label=branch,
        chat_session_id=str(row["chat_session_id"]) if row.get("chat_session_id") else None,
    )
    active_task = active_map.get(wt_path)
    active_task_id = str(active_task["id"]) if active_task else None
    active_task_state = (
        str(active_task.get("state") or "").strip().lower() if active_task else ""
    )
    has_runtime_lock = bool(active_task_id) or ags.has_active_task_for_worktree(settings, wt_path)
    if active_task_state in ("waiting_user", "waiting_for_user", "waiting_for_human"):
        is_locked = False
    else:
        is_locked = bool(has_runtime_lock)
    return {
        "id": wt_id,
        "repo_id": repo_id,
        "path": wt_path,
        "branch": branch,
        "head": head,
        "is_main": False,
        "managed": True,
        "locked": is_locked,
        "active_task_id": active_task_id,
        "active_task_state": active_task_state or None,
        "chat_session_id": chat_sid,
        "state": "missing",
        "missing": True,
        "ahead_of_base": _branch_commits_ahead_of_default(settings, canon_repo, branch),
    }


def _sync_repo_worktrees(
    settings: Any,
    repo_row: dict[str, Any],
    *,
    active_by_wt: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    repo_id = str(repo_row["id"])
    repo_name = str(repo_row["name"])
    canon_repo = str(repo_row["canonical_path"])
    managed_root = _managed_worktree_root(settings)
    git_wts = _enumerate_git_worktrees(settings, canon_repo)
    # Only worktrees whose folder is really there may be (re)registered: a
    # prunable entry is not a worktree, and an external one was never ours.
    registered = frozenset(gw["path"] for gw in git_wts)
    live_wts = [gw for gw in git_wts if not gw.get("missing")]
    absent_git_wts = {str(gw["path"]): gw for gw in git_wts if gw.get("missing")}
    active_map = active_by_wt if active_by_wt is not None else _active_tasks_by_worktree(settings)

    now = _utc_now()
    conn = _connect(settings)
    db_by_path: dict[str, dict[str, Any]] = {}
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing_rows = conn.execute(
            "SELECT * FROM supervisor_worktrees WHERE repo_id = ?",
            (repo_id,),
        ).fetchall()
        for r in existing_rows:
            db_by_path[str(r["canonical_path"])] = dict(r)

        for gw in live_wts:
            wt_path = gw["path"]
            is_main = wt_path == canon_repo
            row = db_by_path.get(wt_path)
            if row is None:
                # Check if path was registered under another repo record (should not happen)
                other = conn.execute(
                    "SELECT * FROM supervisor_worktrees WHERE canonical_path = ?",
                    (wt_path,),
                ).fetchone()
                if other is not None:
                    row = dict(other)
                    db_by_path[wt_path] = row
                else:
                    wt_id = f"wt-{os.urandom(6).hex()}"
                    source_chat_id = f"{SUPERVISOR_CHAT_PREFIX}{wt_id}"
                    chat_sid = session_identity(WEB_CHANNEL, source_chat_id, WEB_OPERATOR_ID)
                    wt_p = Path(wt_path)
                    in_managed_root = (not is_main) and (
                        wt_p == managed_root or managed_root in wt_p.parents
                    )
                    valid_wt = False
                    if in_managed_root:
                        valid_wt, _ = ags.validate_worktree(
                            settings,
                            canon_repo,
                            wt_path,
                            registered_paths=registered,
                        )
                    managed_int = 1 if (in_managed_root and valid_wt) else 0
                    conn.execute(
                        """INSERT INTO supervisor_worktrees
                           (id, repo_id, canonical_path, managed, chat_session_id, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (wt_id, repo_id, wt_path, managed_int, chat_sid, now, now),
                    )
                    row = {
                        "id": wt_id,
                        "repo_id": repo_id,
                        "canonical_path": wt_path,
                        "managed": managed_int,
                        "chat_session_id": chat_sid,
                        "created_at": now,
                        "updated_at": now,
                    }
                    db_by_path[wt_path] = row
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    live_paths: set[str] = set()
    active_wt_paths: set[str] | None = None
    for gw in live_wts:
        wt_path = gw["path"]
        live_paths.add(wt_path)
        row = db_by_path.get(wt_path)
        if not row:
            continue
        is_main = wt_path == canon_repo
        branch_display = gw["branch"] or ("detached" if gw["detached"] else "")
        wt_id = str(row["id"])
        chat_sid = _ensure_worktree_transcript_session(
            settings,
            wt_id=wt_id,
            repo_name=repo_name,
            branch_label=branch_display or "detached",
            chat_session_id=str(row["chat_session_id"]) if row.get("chat_session_id") else None,
        )
        is_managed = False
        if not is_main and bool(row.get("managed")):
            wt_p = Path(wt_path)
            if wt_p == managed_root or managed_root in wt_p.parents:
                valid_ok, _ = ags.validate_worktree(
                    settings,
                    canon_repo,
                    wt_path,
                    registered_paths=registered,
                )
                is_managed = bool(valid_ok)

        active_task = active_map.get(wt_path)
        active_task_id = str(active_task["id"]) if active_task else None
        active_task_state = str(active_task.get("state") or "").strip().lower() if active_task else ""
        if active_task_id:
            has_runtime_lock = True
        else:
            if active_wt_paths is None:
                active_wt_paths = ags.active_worktree_paths(settings)
            has_runtime_lock = ags._canonical_path(wt_path) in active_wt_paths
        # ``waiting_user`` (e.g. needs_validation) still owns the worktree for redispatch, but the
        # owner must be able to configure checks and dispatch again — do not show as inflight-locked.
        if active_task_state in ("waiting_user", "waiting_for_user", "waiting_for_human"):
            is_locked = bool(gw["git_locked"])
        else:
            is_locked = bool(gw["git_locked"] or has_runtime_lock)

        results.append({
            "id": wt_id,
            "repo_id": repo_id,
            "path": wt_path,
            "branch": branch_display or "detached",
            "head": gw["head"],
            "is_main": is_main,
            "managed": is_managed,
            "locked": is_locked,
            "active_task_id": active_task_id,
            "active_task_state": active_task_state or None,
            "chat_session_id": chat_sid,
            "state": "ready",
            "missing": False,
        })

    # Managed worktrees whose folder is gone: the branch (and every commit on it)
    # survives, so they stay listed as `missing` — restored, never dropped.
    for wt_path, row in db_by_path.items():
        if wt_path in live_paths:
            continue
        view = _missing_worktree_view(
            settings,
            repo_id=repo_id,
            repo_name=repo_name,
            canon_repo=canon_repo,
            row=row,
            git_entry=absent_git_wts.get(wt_path),
            active_map=active_map,
        )
        if view is not None:
            results.append(view)

    # Sort: main worktree first, then usable managed worktrees, then the ones whose
    # folder is missing (they need restoring before anything can run on them), then unmanaged.
    results.sort(key=lambda w: (
        0 if w["is_main"] else (1 if w["managed"] else 2),
        1 if w.get("missing") else 0,
        w["branch"],
        w["id"],
    ))
    return results


def create_managed_worktree(
    settings: Any,
    repo_id: str,
    *,
    branch: Any = None,
    base_ref: Any = None,
) -> dict[str, Any]:
    """Create a real git worktree under the runtime's managed supervisor root."""
    from .repositories import _get_repo_row
    require_enabled(settings)
    repo_row = _get_repo_row(settings, repo_id)
    canon_repo = str(repo_row["canonical_path"])
    if not Path(canon_repo).is_dir() or not ags.repo_is_git_dir(canon_repo):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "这个仓库在磁盘上已经不见了，或者不再是 Git 仓库",
            code="invalid_repository",
        )

    req_branch = _validate_branch_name(settings, canon_repo, branch) if branch is not None else ""
    ref_arg, resolved_base_sha = _validate_base_ref(settings, canon_repo, base_ref)

    managed_root = _managed_worktree_root(settings)
    managed_root.mkdir(parents=True, exist_ok=True)
    max_wt = int(getattr(settings, "agent_supervisor_max_worktrees", 32) or 32)
    existing_dirs = [p for p in managed_root.iterdir() if p.is_dir()]
    if len(existing_dirs) >= max_wt:
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            f"工作目录数量到上限了（{max_wt} 个），请先删掉不用的",
            code="worktree_limit_reached",
        )
    raw_budget = os.getenv("CONVEYOR_MAX_WORKTREES_BYTES", "")
    budget_bytes = (
        int(raw_budget)
        if raw_budget.strip().isdigit()
        else int(getattr(settings, "conveyor_max_worktrees_bytes", 0) or 0)
    )
    if budget_bytes > 0:
        total_bytes = 0
        for p in managed_root.rglob("*"):
            try:
                if p.is_file():
                    total_bytes += p.stat().st_size
            except OSError:
                continue
            if total_bytes > budget_bytes:
                raise SupervisorServiceError(
                    HTTPStatus.CONFLICT,
                    "工作目录占用的空间超出上限了，请先删掉不用的",
                    code="worktree_budget_exceeded",
                )

    wt_token = os.urandom(6).hex()
    wt_id = f"wt-{wt_token}"
    eff_branch = req_branch or f"sup/{wt_token[:8]}"
    wt_dir = managed_root / f"sup-{wt_token}"

    branch_exists = (
        _run_git(
            settings,
            canon_repo,
            ["show-ref", "--verify", "--quiet", f"refs/heads/{eff_branch}"],
            timeout=5.0,
        ).returncode
        == 0
    )
    if branch_exists:
        if base_ref is not None and str(base_ref).strip():
            branch_rev = _run_git(
                settings,
                canon_repo,
                ["rev-parse", "--verify", "--quiet", f"refs/heads/{eff_branch}^{{commit}}"],
                timeout=5.0,
            )
            if branch_rev.returncode == 0 and branch_rev.stdout.strip() != resolved_base_sha:
                raise SupervisorServiceError(
                    HTTPStatus.CONFLICT,
                    f"分支 {eff_branch} 已经存在，而且指向的不是同一个提交",
                    code="branch_conflict",
                )
        add_cmd = ["worktree", "add", str(wt_dir), eff_branch]
    else:
        add_cmd = ["worktree", "add", "-b", eff_branch, str(wt_dir), ref_arg]

    proc = _run_git(settings, canon_repo, add_cmd, timeout=30.0)
    if proc.returncode != 0:
        err_detail = redact_text((proc.stderr or proc.stdout or "git worktree add failed").strip())
        status = (
            HTTPStatus.CONFLICT
            if "already checked out" in err_detail or "already exists" in err_detail
            else HTTPStatus.BAD_REQUEST
        )
        raise SupervisorServiceError(
            status,
            f"新建工作目录失败：{truncate(err_detail, 280)}",
            code="worktree_create_failed",
        )

    wt_canon = os.path.realpath(str(wt_dir))
    valid_ok, valid_reason = ags.validate_worktree(settings, canon_repo, wt_canon)
    if not valid_ok:
        _run_git(settings, canon_repo, ["worktree", "remove", "--force", wt_canon], timeout=10.0)
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"新建的工作目录没有通过安全检查：{valid_reason}",
            code="worktree_policy_violation",
        )

    now = _utc_now()
    source_chat_id = f"{SUPERVISOR_CHAT_PREFIX}{wt_id}"
    chat_sid = session_identity(WEB_CHANNEL, source_chat_id, WEB_OPERATOR_ID)

    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO supervisor_worktrees
               (id, repo_id, canonical_path, managed, chat_session_id, created_at, updated_at, branch)
               VALUES (?, ?, ?, 1, ?, ?, ?, ?)
               ON CONFLICT(canonical_path) DO UPDATE SET
                 managed = 1,
                 branch = excluded.branch,
                 updated_at = excluded.updated_at""",
            (wt_id, str(repo_row["id"]), wt_canon, chat_sid, now, now, eff_branch),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    synced = _sync_repo_worktrees(settings, repo_row)
    for item in synced:
        if item["path"] == wt_canon:
            return item
    raise SupervisorServiceError(
        HTTPStatus.INTERNAL_SERVER_ERROR,
        "工作目录已经建好，但读取不到它的信息",
    )


def _path_inside_managed_root(managed_root: Path, raw_path: str) -> bool:
    """True when `raw_path` sits inside (or is) the managed supervisor worktree root."""
    if not raw_path:
        return False
    candidate = Path(os.path.realpath(raw_path))
    root = Path(os.path.realpath(managed_root))
    return candidate == root or root in candidate.parents


def _restore_target_path(
    settings: Any,
    managed_root: Path,
    original_path: str,
) -> str:
    """The original path whenever it can be reused, else a fresh one under the same root.

    Reusing the recorded path is the whole point: goals, tasks and chat sessions
    reference the worktree by id, and their stored paths keep pointing at a
    directory that exists again.
    """
    if _path_inside_managed_root(managed_root, original_path) and not _path_occupied(
        Path(original_path)
    ):
        return original_path
    managed_root.mkdir(parents=True, exist_ok=True)
    for _ in range(8):
        candidate = str(managed_root / f"sup-{os.urandom(6).hex()}")
        if not _path_occupied(Path(candidate)):
            return candidate
    raise SupervisorServiceError(
        HTTPStatus.CONFLICT,
        "没能给恢复的工作目录找到一个可用的位置，请稍后再试",
        code="worktree_path_unavailable",
    )


def restore_missing_worktree(settings: Any, worktree_id: Any) -> dict[str, Any]:
    """Recreate a managed worktree whose folder was deleted (branch and commits intact).

    `git worktree prune` drops the stale admin entry, then `git worktree add`
    recreates the very same directory from the surviving branch, and the stored
    path is only rewritten when the original one cannot be reused. Nothing is
    deleted here: the row, the branch and every commit on it are left alone.
    """
    from .repositories import _get_repo_row
    require_enabled(settings)
    wid = _validate_id_token(worktree_id, "worktree_id")
    conn = _connect(settings)
    try:
        row = conn.execute(
            "SELECT * FROM supervisor_worktrees WHERE id = ?",
            (wid,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SupervisorServiceError(
            HTTPStatus.NOT_FOUND,
            f"找不到这个工作目录（{wid}）",
            code="worktree_not_found",
        )
    repo_row = _get_repo_row(settings, str(row["repo_id"]))
    canon_repo = str(repo_row["canonical_path"])
    if not Path(canon_repo).is_dir() or not ags.repo_is_git_dir(canon_repo):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "这个仓库在磁盘上已经不见了，或者不再是 Git 仓库",
            code="invalid_repository",
        )
    original_path = str(row["canonical_path"] or "")
    if not original_path or original_path == canon_repo or not bool(row["managed"]):
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "只有受 Supervisor 托管的工作目录才能恢复",
            code="unmanaged_worktree",
        )
    if Path(original_path).is_dir():
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "这个工作目录的文件夹已经在位了，不用恢复",
            code="worktree_not_missing",
        )

    # The branch is read before pruning: git still knows it from the stale entry.
    branch = str(row["branch"] or "").strip()
    if not branch:
        for gw in _enumerate_git_worktrees(settings, canon_repo):
            if str(gw.get("path") or "") == original_path and gw.get("branch"):
                branch = str(gw["branch"]).strip()
                break
    if not branch or not _repo_branch_exists(settings, canon_repo, branch):
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "这个工作目录的分支已经不在了，没有办法恢复；仓库里的提交没有被动过",
            code="branch_missing",
        )

    prune = _run_git(settings, canon_repo, ["worktree", "prune"], timeout=30.0)
    if prune.returncode != 0:
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "清理失效的工作目录记录失败了，请稍后再试",
            code="worktree_prune_failed",
        )

    managed_root = _managed_worktree_root(settings)
    wt_path = _restore_target_path(settings, managed_root, original_path)
    add = _run_git(settings, canon_repo, ["worktree", "add", wt_path, branch], timeout=60.0)
    if add.returncode != 0:
        detail = redact_text((add.stderr or add.stdout or "git worktree add failed").strip())
        if "already checked out" in detail or "already used by" in detail:
            raise SupervisorServiceError(
                HTTPStatus.CONFLICT,
                f"分支 {branch} 正在别的工作目录里用着，先把它停下来再恢复",
                code="branch_in_use",
            )
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            f"恢复工作目录失败：{truncate(detail, 240)}",
            code="worktree_restore_failed",
        )

    wt_canon = os.path.realpath(wt_path)
    valid_ok, valid_reason = ags.validate_worktree(settings, canon_repo, wt_canon)
    if not valid_ok:
        _run_git(settings, canon_repo, ["worktree", "remove", "--force", wt_canon], timeout=15.0)
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"恢复的工作目录没有通过安全检查：{valid_reason}",
            code="worktree_policy_violation",
        )

    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """UPDATE supervisor_worktrees
                   SET canonical_path = ?, managed = 1, branch = ?, updated_at = ?
                   WHERE id = ?""",
                (wt_canon, branch, now, wid),
            )
        except sqlite3.IntegrityError as exc:
            raise SupervisorServiceError(
                HTTPStatus.CONFLICT,
                "这个位置已经被别的工作目录占用了，请稍后再试",
                code="worktree_path_unavailable",
            ) from exc
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    synced = _sync_repo_worktrees(settings, repo_row)
    for item in synced:
        if str(item["id"]) == wid:
            return item
    raise SupervisorServiceError(
        HTTPStatus.INTERNAL_SERVER_ERROR,
        "工作目录已经恢复，但读取不到它的信息",
    )
