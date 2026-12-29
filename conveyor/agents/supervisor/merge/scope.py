"""Worktree scope, branch names, and the merge file list."""
from __future__ import annotations

import logging
import os
from http import HTTPStatus
from typing import Any

from conveyor.agents import supervisor_diff as diff_mod
from conveyor.agents.supervisor.merge.errors import (
    CODE_WORKTREE_MISSING,
    CODE_WORKTREE_NOT_FOUND,
    _error,
)
from conveyor.agents.supervisor.merge.git import (
    _branch_exists,
    _current_branch,
    _git,
    _git_ok,
)
from conveyor.agents.supervisor.service import common as service_common
from conveyor.agents.supervisor.service import git_paths
from conveyor.agents.supervisor.service import store as service_store
from conveyor.agents.supervisor.service import worktrees as service_worktrees

log = logging.getLogger("conveyor.supervisor_merge")

# ---------------------------------------------------------------------------
# scope resolution: worktree id -> (row, path, repo row, live worktree entry)
# ---------------------------------------------------------------------------

def _resolve_scope(settings: Any, worktree_id: Any) -> dict[str, Any]:
    """Resolve a worktree id through the service layer's rows + live git state.

    Never trusts a caller-supplied path: the id must exist in
    `supervisor_worktrees`, its repository must still be registered, and the
    worktree must still be enumerated by `git worktree list` for that repository.
    """
    service_common.require_enabled(settings)
    wid = git_paths._validate_id_token(worktree_id, "worktree_id")
    conn = service_store._connect(settings)
    try:
        row = conn.execute(
            "SELECT * FROM supervisor_worktrees WHERE id = ?",
            (wid,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise _error(
            HTTPStatus.NOT_FOUND,
            f"worktree 不存在: {wid}",
            code=CODE_WORKTREE_NOT_FOUND,
        )
    repo_row = service_store._get_repo_row(settings, str(row["repo_id"]))
    synced = service_worktrees._sync_repo_worktrees(settings, repo_row)
    wt = next((item for item in synced if str(item["id"]) == wid), None)
    if wt is None:
        raise _error(
            HTTPStatus.NOT_FOUND,
            "worktree 已经不在仓库的 git 工作树列表里，无法合并",
            code=CODE_WORKTREE_MISSING,
        )
    return {
        "worktree_id": wid,
        "worktree": wt,
        "repo_row": repo_row,
        "repo_id": str(repo_row["id"]),
        "worktree_path": str(wt["path"]),
        "main_path": str(repo_row["canonical_path"]),
        # Branch recorded when the managed worktree was created (may be empty
        # for rows written by older builds); never the live HEAD.
        "recorded_branch": str(row["branch"] or "") if "branch" in row.keys() else "",
    }


# ---------------------------------------------------------------------------
# target branch (the repository's default branch, resolved stably)
# ---------------------------------------------------------------------------

def _remote_default_branch(settings: Any, main_path: str) -> str:
    rc, out, _ = _git(
        settings, main_path, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
    )
    if rc != 0 or not out.strip():
        return ""
    branch = out.strip().split("/", 1)[1] if out.strip().startswith("origin/") else out.strip()
    return branch if _branch_exists(settings, main_path, branch) else ""


def _target_branch(settings: Any, scope: dict[str, Any]) -> str:
    """The repository's default branch, resolved without trusting the checkout.

    `origin/HEAD` first, then the conventional `main` / `master` (only when they
    really exist), and only as a last resort whatever the main checkout happens
    to have checked out right now. Deliberately *not* the current branch first:
    the whole point of rule 3 is to refuse when the main checkout drifted away
    from the default branch.
    """
    main_path = str(scope["main_path"])
    remote = _remote_default_branch(settings, main_path)
    if remote:
        return remote
    for candidate in ("main", "master"):
        if _branch_exists(settings, main_path, candidate):
            return candidate
    return _current_branch(settings, main_path)

def _is_safe_branch_name(branch: str) -> bool:
    """A branch name git cannot mistake for an option or a revision range."""
    cleaned = str(branch or "").strip()
    if not cleaned or cleaned.startswith("-"):
        return False
    return not any(tok in cleaned for tok in ("..", "\n", "\x00", " ", "~", "^", ":", "?", "*", "["))


def _expected_source_branches(scope: dict[str, Any]) -> set[str]:
    """The branch this managed worktree was created on, from the supervisor DB.

    Rows written before the branch was recorded fall back to the only names
    Conveyor itself ever gives a new managed worktree: `sup/<token[:8]>`
    (`create_managed_worktree` without a branch) or the directory name
    (`git worktree add <path>` in `agent_supervisor.create_worktree`). The live
    HEAD is never trusted: an agent can point it at any branch, `main` included.
    """
    recorded = str(scope.get("recorded_branch") or "").strip()
    if recorded:
        return {recorded}
    name = os.path.basename(str(scope.get("worktree_path") or "").rstrip(os.sep))
    candidates: set[str] = set()
    if name.startswith("sup-") and len(name) > len("sup-"):
        candidates.add(name)
        candidates.add(f"sup/{name[len('sup-'):][:8]}")
    return candidates


def _worktree_folder_missing(scope: dict[str, Any]) -> bool:
    """True when the worktree's folder was deleted on disk (its branch still lives)."""
    wt = scope.get("worktree") or {}
    return bool(wt.get("missing")) or str(wt.get("state") or "") == "missing"


def _branch_commits_ahead(
    settings: Any,
    scope: dict[str, Any],
    target_branch: str,
    source_branch: str,
) -> int:
    """Commits on `source_branch` that `target_branch` does not have, read from the main checkout.

    Used when the worktree's folder is gone: `git -C <worktree>` cannot run, but the
    branch itself still answers for every commit it holds.
    """
    if not source_branch or not target_branch or source_branch == target_branch:
        return 0
    main_path = str(scope["main_path"])
    if not _branch_exists(settings, main_path, source_branch):
        return 0
    rc, out, _ = _git(
        settings,
        main_path,
        ["rev-list", "--count", f"refs/heads/{target_branch}..refs/heads/{source_branch}"],
    )
    if rc != 0:
        return 0
    try:
        return max(0, int(out.strip() or "0"))
    except ValueError:
        return 0

# ---------------------------------------------------------------------------
# changed files / commit distance (reuses supervisor_diff for the file list)
# ---------------------------------------------------------------------------

def _merge_base(settings: Any, scope: dict[str, Any], target_branch: str) -> str:
    """Best common ancestor of the target branch and the worktree HEAD."""
    rc, out, _ = _git(
        settings,
        str(scope["worktree_path"]),
        ["merge-base", f"refs/heads/{target_branch}", "HEAD"],
    )
    return out.strip() if rc == 0 else ""


def _commits_ahead(settings: Any, scope: dict[str, Any], target_branch: str) -> int:
    rc, out, _ = _git(
        settings,
        str(scope["worktree_path"]),
        ["rev-list", "--count", f"refs/heads/{target_branch}..HEAD"],
    )
    if rc != 0:
        return 0
    try:
        return int(out.strip() or "0")
    except ValueError:
        return 0


def _changed_files(settings: Any, scope: dict[str, Any], target_branch: str) -> list[dict[str, Any]]:
    """Same `files` shape as the task/goal diff endpoints.

    A preview must never explode because of the file list: the main checkout and
    unmanaged worktrees are exactly the cases the owner needs a blocker for, and
    `supervisor_diff` refuses to diff anything outside the managed root.
    """
    if not target_branch:
        return []
    base = _merge_base(settings, scope, target_branch)
    if not base:
        try:
            base = _git_ok(
                settings,
                str(scope["main_path"]),
                ["rev-parse", "--verify", "--quiet", f"refs/heads/{target_branch}"],
            ).strip()
        except service_common.SupervisorServiceError:
            return []
    if not base:
        return []
    try:
        payload = diff_mod.build_worktree_diff(
            settings,
            worktree_path=str(scope["worktree_path"]),
            base_sha=base,
            include_text=False,
            risks_already_checked=True,
        )
    except service_common.SupervisorServiceError as exc:
        log.info("merge preview: no file list for worktree %s (%s)", scope["worktree_id"], exc.code)
        return []
    files = payload.get("files")
    return list(files) if isinstance(files, list) else []
