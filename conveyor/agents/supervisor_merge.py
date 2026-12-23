"""supervisor_merge.py — owner-confirmed 「合并到主分支」 for Supervisor worktrees.

README step 5 (目标驱动的闭环): when a goal or task finishes, its changes sit in
a *managed Supervisor worktree* (branch e.g. `goal-calc`) under the runtime's
managed worktree root. The owner has no way to take them — this module is that
explicit, owner-triggered merge back into the repository's default branch in the
main checkout.

    GET  /api/supervisor/worktrees/<worktree_id>/merge-preview   (read-only)
    POST /api/supervisor/worktrees/<worktree_id>/merge           (owner-confirmed)

Design contract (see docs/agent-supervisor.md 「合并到主分支」):
- Never trust a caller-supplied path: the worktree id is resolved through
  `supervisor_service`'s own rows + live `git worktree list` enumeration, and the
  merge target is always the *main checkout* of the registered repository.
- Every git call runs with a timeout (60 s), `--no-pager`, forced
  `core.hooksPath=/dev/null`, `core.fsmonitor=false`, `commit.gpgsign=false`,
  `core.editor=true`, `core.attributesFile=/dev/null`, a scrubbed child env
  (copied from `supervisor_diff._git_env`) and never `shell=True`. Nothing is
  ever pushed.
- Agents in the worktree are untrusted and can write the shared `.git`
  directory: `supervisor_diff.repo_exec_findings` (config incl. `include.*`,
  every attributes file) runs before any git call that reads worktree content,
  and the source branch must be the one recorded when the managed worktree was
  created (never the target branch), checked before anything is committed.
- Every rule is a *blocker* with a Chinese message: preview reports them all,
  POST re-checks them and answers `409` with the first one.
- Merges are serialized per repository (module-level lock registry) and hold the
  worktree's runtime lock for the whole operation, so no task can start mid-merge.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import quote

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_diff as diff_mod
from conveyor.agents import supervisor_service as svc
from conveyor.core.redaction import redact_text

log = logging.getLogger("conveyor.supervisor_merge")

from conveyor.agents.supervisor.merge.audit import (
    _AUDIT_INSERT_SQL,
    _MERGE_SCHEMA_STATEMENTS,
    _audit_db,
    _record_audit,
    _utc_now,
    list_merge_audit,
)
from conveyor.agents.supervisor.merge.errors import (
    CODE_BRANCH_CHANGED,
    CODE_COMMIT_FAILED,
    CODE_CONFIRM_REQUIRED,
    CODE_DETACHED_SOURCE,
    CODE_INVALID_BODY,
    CODE_INVALID_MESSAGE,
    CODE_MERGE_ABORT_FAILED,
    CODE_MERGE_CONFLICT,
    CODE_MERGE_FAILED,
    CODE_MISSING_GIT_IDENTITY,
    CODE_NOTHING_TO_MERGE,
    CODE_TARGET_BRANCH_UNKNOWN,
    CODE_TARGET_DIRTY,
    CODE_TARGET_NOT_CHECKED_OUT,
    CODE_TARGET_UNTRACKED_FILES,
    CODE_UNMANAGED_WORKTREE,
    CODE_UNSAFE_GITATTRIBUTES,
    CODE_UNSAFE_REPO_CONFIG,
    CODE_WORKTREE_BUSY,
    CODE_WORKTREE_FOLDER_MISSING,
    CODE_WORKTREE_MISSING,
    CODE_WORKTREE_NOT_FOUND,
    MAX_MESSAGE_CHARS,
    SupervisorMergeError,
    WORKTREE_FOLDER_MISSING_MESSAGE,
    _blocker,
    _error,
)
from conveyor.agents.supervisor.merge.git import (
    GIT_TERMINATE_GRACE_SECONDS,
    GIT_TIMEOUT_CODE,
    GIT_TIMEOUT_SECONDS,
    _branch_exists,
    _current_branch,
    _git,
    _git_argv,
    _git_env,
    _git_ok,
    _has_uncommitted,
    _head_sha,
    _is_clean,
)
from conveyor.agents.supervisor.merge.goal_state import (
    DEFAULT_COMMIT_MESSAGE,
    GOAL_COMMIT_MESSAGE_TEMPLATE,
    _busy_message,
    _default_commit_message,
    _goal_achieved_state,
    _goal_running_state,
    _goal_title_for_commit,
    _goals_db_rows,
    _running_goal_ids,
)
from conveyor.agents.supervisor.merge.scope import (
    _branch_commits_ahead,
    _changed_files,
    _commits_ahead,
    _expected_source_branches,
    _is_safe_branch_name,
    _merge_base,
    _remote_default_branch,
    _resolve_scope,
    _target_branch,
    _worktree_folder_missing,
)

# --------------------------------------------------------------------------
# limits & fixed strings
# --------------------------------------------------------------------------
MERGE_AUTHOR_NAME = "Conveyor"
MERGE_AUTHOR_EMAIL = "conveyor@localhost"
# Synthetic lock holder id: the merge is not a task, but it must keep the
# worktree's runtime lock so `dispatch` cannot start a task mid-merge.
MERGE_LOCK_TASK_PREFIX = "merge-"
MERGE_LOCK_TTL_SECONDS = 3600
MERGE_MESSAGE_TEMPLATE = "合并 {branch}（Conveyor）"
# How many clashing paths one message names before it stops listing.
UNTRACKED_OVERWRITE_LIMIT = 5


_MISSING_GIT_IDENTITY_MARKERS = (
    "committer identity unknown",
    "author identity unknown",
    "please tell me who you are",
    "unable to auto-detect email address",
    "no email was given",
    "no name was given",
    "empty ident name",
)


def _is_missing_git_identity_error(stderr: str, stdout: str = "") -> bool:
    """Return True when git failed to create a commit due to missing identity."""
    combined = f"{stderr}\n{stdout}".lower()
    return any(marker in combined for marker in _MISSING_GIT_IDENTITY_MARKERS)

# --------------------------------------------------------------------------
# per-repository merge serialization
# --------------------------------------------------------------------------
_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.Lock] = {}


def _repo_merge_lock(repo_id: str) -> threading.Lock:
    """One lock per repository id, created on demand (module-level registry)."""
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(repo_id)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[repo_id] = lock
        return lock


# ---------------------------------------------------------------------------
# rule 5: repository configuration / attributes that can run commands
# ---------------------------------------------------------------------------
# The scan itself lives in `supervisor_diff.repo_exec_findings` (shared with the
# task/goal diff endpoints): effective repository config with `include.*`
# followed, every `.gitattributes` in the worktree (tracked, untracked,
# ignored, index blobs), the main checkout's attributes files and
# `<git common dir>/info/attributes`. These names stay importable here.
_DISABLING_VALUES = diff_mod._DISABLING_VALUES
_value_runs_commands = diff_mod.value_runs_commands
_config_key_runs_commands = diff_mod.config_key_runs_commands


def _repo_risk_blockers(settings: Any, scope: dict[str, Any]) -> list[dict[str, str]]:
    """Blockers for every setting that could make git run a program.

    Must run before any git call that reads worktree content (`status`, `diff`,
    `add`, `merge`): those are exactly the calls a planted filter fires on.
    """
    findings = diff_mod.repo_exec_findings(
        settings,
        str(scope["worktree_path"]),
        main_checkout=str(scope["main_path"]),
    )
    blockers: list[dict[str, str]] = []
    for kind, label in findings:
        if kind == diff_mod.RISK_KIND_CONFIG:
            blockers.append(_blocker(
                CODE_UNSAFE_REPO_CONFIG,
                f"仓库配置里有会执行命令的设置（{label}），为安全起见不自动合并",
            ))
        else:
            blockers.append(_blocker(
                CODE_UNSAFE_GITATTRIBUTES,
                f"仓库里的 .gitattributes 配置了会执行命令的 filter/merge/diff 驱动（{label}），"
                "为安全起见不自动合并",
            ))
    return blockers


# ---------------------------------------------------------------------------
# blockers (every hard rule, each with a Chinese message)
# ---------------------------------------------------------------------------


def _collect_blockers(
    settings: Any,
    scope: dict[str, Any],
    *,
    target_branch: str,
    source_branch: str,
    risk_blockers: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Evaluate rules 1-5. Preview reports all of them; POST answers the first.

    `risk_blockers` lets the preview pass the scan it already ran; otherwise it
    is computed here, always before the first git call that reads worktree
    content (`_is_clean` / `status`).
    """
    blockers: list[dict[str, str]] = []
    wt = scope["worktree"]
    main_path = str(scope["main_path"])

    # 1. Only managed Supervisor worktrees, never the main checkout itself.
    if bool(wt.get("is_main")) or not bool(wt.get("managed")):
        blockers.append(_blocker(
            CODE_UNMANAGED_WORKTREE,
            "只能合并受 Supervisor 托管的 worktree，主工作目录不能作为合并来源",
        ))
        return blockers

    # 1b. The folder itself is gone (deleted on disk): the branch still holds every
    # commit, but nothing can be committed or merged out of a directory that is
    # not there. Restoring it is one click in 项目; never guess a path here.
    if bool(wt.get("missing")) or str(wt.get("state") or "") == "missing":
        blockers.append(_blocker(CODE_WORKTREE_FOLDER_MISSING, WORKTREE_FOLDER_MISSING_MESSAGE))
        return blockers

    # 2. Nothing may be running on the worktree.
    busy = _busy_message(settings, scope)
    if busy:
        blockers.append(_blocker(CODE_WORKTREE_BUSY, busy))
        return blockers

    # 5. No repository config / attributes that can run commands. Checked
    # first among the git rules: everything after this may read worktree content.
    if risk_blockers is None:
        risk_blockers = _repo_risk_blockers(settings, scope)
    if risk_blockers:
        blockers.extend(risk_blockers)
        return blockers

    if not _is_safe_branch_name(target_branch):
        blockers.append(_blocker(
            CODE_TARGET_BRANCH_UNKNOWN,
            "没能确定这个仓库的默认分支，无法合并",
        ))
        return blockers

    if not _is_safe_branch_name(source_branch):
        blockers.append(_blocker(
            CODE_DETACHED_SOURCE,
            "工作目录现在不在任何分支上（detached HEAD），先切回分支再合并",
        ))
        return blockers

    # 5c. The worktree must still be on the branch it was created on, and that
    # branch can never be the merge target: otherwise step (a) would commit
    # straight onto e.g. `main`.
    if source_branch == target_branch or source_branch not in _expected_source_branches(scope):
        blockers.append(_blocker(
            CODE_BRANCH_CHANGED,
            "工作目录的分支被改动过，为安全起见不合并",
        ))
        return blockers

    # 3. The main checkout must have the target branch checked out.
    head_branch = _current_branch(settings, main_path)
    if head_branch != target_branch:
        blockers.append(_blocker(
            CODE_TARGET_NOT_CHECKED_OUT,
            f"主工作目录当前不在 {target_branch} 分支上，请先切回去再合并",
        ))

    # 4. The main checkout must be clean.
    if not _is_clean(settings, main_path):
        blockers.append(_blocker(
            CODE_TARGET_DIRTY,
            "主工作目录里有还没提交的改动，为了不弄乱它，先不合并",
        ))

    # 4b. Untracked files the merge would overwrite (git refuses those too).
    blockers.extend(_untracked_overwrite_blockers(settings, scope, target_branch))

    return blockers


# ---------------------------------------------------------------------------
# preview payload
# ---------------------------------------------------------------------------

def build_merge_preview(settings: Any, worktree_id: Any) -> dict[str, Any]:
    """Read-only 「可以合并吗」 report for one managed worktree.

    The repository is scanned for program-running settings first; while any is
    present nothing that reads worktree content runs (no diff, no status), so
    opening the preview can never fire a filter an agent planted.
    """
    scope = _resolve_scope(settings, worktree_id)
    if _worktree_folder_missing(scope):
        # Nothing on disk to scan or diff. Report the branch that still holds the
        # work and the one action that can bring it back — never a git error.
        target_branch = _target_branch(settings, scope)
        source_branch = str(
            scope["worktree"].get("branch") or scope.get("recorded_branch") or ""
        ).strip()
        return {
            "worktree_id": str(scope["worktree_id"]),
            "repo_id": str(scope["repo_id"]),
            "source_branch": source_branch,
            "target_branch": target_branch,
            "can_merge": False,
            "blockers": [
                _blocker(CODE_WORKTREE_FOLDER_MISSING, WORKTREE_FOLDER_MISSING_MESSAGE)
            ],
            "files": [],
            "commits_ahead": _branch_commits_ahead(
                settings, scope, target_branch, source_branch
            ),
            "has_uncommitted": False,
        }
    target_branch = _target_branch(settings, scope)
    source_branch = _current_branch(settings, str(scope["worktree_path"]))
    risk_blockers = _repo_risk_blockers(settings, scope)
    blockers = _collect_blockers(
        settings, scope, target_branch=target_branch, source_branch=source_branch,
        risk_blockers=risk_blockers,
    )
    inspect = not risk_blockers
    return {
        "worktree_id": str(scope["worktree_id"]),
        "repo_id": str(scope["repo_id"]),
        "source_branch": source_branch,
        "target_branch": target_branch,
        "can_merge": not blockers,
        "blockers": blockers,
        "files": _changed_files(settings, scope, target_branch) if inspect else [],
        "commits_ahead": _commits_ahead(settings, scope, target_branch),
        "has_uncommitted": (
            _has_uncommitted(settings, str(scope["worktree_path"])) if inspect else False
        ),
    }


# ---------------------------------------------------------------------------
# body validation
# ---------------------------------------------------------------------------

def _validate_body(body: Any) -> str:
    """`{"confirm": true, "message": optional str <=200}` -> cleaned message."""
    if not isinstance(body, dict):
        raise _error(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象", code=CODE_INVALID_BODY)
    if body.get("confirm") is not True:
        raise _error(
            HTTPStatus.BAD_REQUEST,
            "请确认后再合并（confirm: true）",
            code=CODE_CONFIRM_REQUIRED,
        )
    raw = body.get("message")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise _error(
            HTTPStatus.BAD_REQUEST,
            f"message 必须是不超过 {MAX_MESSAGE_CHARS} 个字的字符串",
            code=CODE_INVALID_MESSAGE,
        )
    cleaned = raw.strip()
    if len(cleaned) > MAX_MESSAGE_CHARS:
        raise _error(
            HTTPStatus.BAD_REQUEST,
            f"message 最长 {MAX_MESSAGE_CHARS} 个字",
            code=CODE_INVALID_MESSAGE,
        )
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise _error(
            HTTPStatus.BAD_REQUEST,
            "message 里不能有换行或控制字符",
            code=CODE_INVALID_MESSAGE,
        )
    return cleaned


# ---------------------------------------------------------------------------
# the merge itself
# ---------------------------------------------------------------------------

def _commit_worktree_changes(settings: Any, scope: dict[str, Any], message: str) -> None:
    """Rule 7a: commit the worktree's uncommitted changes as `Conveyor`."""
    worktree_path = str(scope["worktree_path"])
    commit_message = message or _default_commit_message(settings, scope)
    rc, _out, err = _git(settings, worktree_path, ["add", "-A"])
    if rc != 0:
        raise _error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"暂存工作目录改动失败: {redact_text((err or '').strip())[:200]}",
            code=CODE_COMMIT_FAILED,
        )
    rc, _out, err = _git(
        settings,
        worktree_path,
        ["commit", "--no-verify", "-m", commit_message],
        config=(
            f"user.name={MERGE_AUTHOR_NAME}",
            f"user.email={MERGE_AUTHOR_EMAIL}",
        ),
    )
    if rc != 0:
        if not _has_uncommitted(settings, worktree_path):
            # e.g. only ignored files were pending: nothing was actually added.
            raise _error(
                HTTPStatus.CONFLICT,
                "这个 worktree 里没有可以合并到主分支的改动",
                code=CODE_NOTHING_TO_MERGE,
            )
        raise _error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"提交工作目录改动失败: {redact_text((err or '').strip())[:200]}",
            code=CODE_COMMIT_FAILED,
        )


def _conflicting_paths(settings: Any, main_path: str) -> list[str]:
    rc, out, _ = _git(
        settings,
        main_path,
        ["diff", "--name-only", "--diff-filter=U", "--no-ext-diff", "--no-textconv", "-z"],
    )
    if rc != 0:
        return []
    return [p for p in out.split("\0") if p]


def _merge_head_state(settings: Any, main_path: str) -> bool | None:
    """True when MERGE_HEAD exists, False when absent, None when unreadable."""
    try:
        rc, _out, _ = _git(
            settings, main_path, ["rev-parse", "--verify", "--quiet", "MERGE_HEAD"],
        )
    except SupervisorMergeError:
        return None
    if rc == 0:
        return True
    if rc == 1:
        return False
    return None


def _merge_in_progress(settings: Any, main_path: str) -> bool:
    """True when the main checkout is in the middle of a merge."""
    rc, _out, _ = _git(
        settings, main_path, ["rev-parse", "--verify", "--quiet", "MERGE_HEAD"],
    )
    return rc == 0


def _git_index_lock_path(settings: Any, main_path: str) -> Path | None:
    rc, out, _ = _git(settings, main_path, ["rev-parse", "--git-path", "index.lock"])
    if rc != 0:
        return None
    raw = out.strip()
    if not raw:
        return None
    lock = Path(raw)
    return lock if lock.is_absolute() else Path(main_path) / lock


def _untracked_paths_checked(settings: Any, path: str) -> tuple[bool, list[str]]:
    """Untracked (not ignored) files of one checkout, `-z` so names stay exact."""
    rc, out, _ = _git(settings, path, ["status", "--porcelain", "-z", "--untracked-files=all"])
    if rc != 0:
        return False, []
    paths = []
    for record in out.split("\0"):
        if record.startswith("?? "):
            paths.append(record[3:])
    return True, paths


def _untracked_paths(settings: Any, path: str) -> list[str]:
    """Untracked (not ignored) files of one checkout, `-z` so names stay exact."""
    _ok, paths = _untracked_paths_checked(settings, path)
    return paths


def _added_paths(settings: Any, scope: dict[str, Any], target_branch: str) -> set[str]:
    """Paths this merge would add to the main checkout.

    Committed additions on the source branch plus files the worktree has not
    committed yet (they become a commit of their own just before the merge).
    """
    worktree_path = str(scope["worktree_path"])
    rc, out, _ = _git(
        settings,
        worktree_path,
        [
            "diff", "--name-only", "--diff-filter=A", "--no-ext-diff", "--no-textconv", "-z",
            f"refs/heads/{target_branch}...HEAD",
        ],
    )
    added = {p for p in out.split("\0") if p} if rc == 0 else set()
    rc, out, _ = _git(settings, worktree_path, ["ls-files", "--others", "--exclude-standard", "-z"])
    if rc == 0:
        added.update(p for p in out.split("\0") if p)
    return added


def _clashing_untracked(main_path: str, untracked: list[str], added: set[str]) -> list[str]:
    """Added paths that would overwrite an untracked path of the main checkout.

    git reports a nested repository as one `dir/` entry, so a `dir/` entry clashes
    only with added paths under it that exist in the main checkout.
    """
    clashing: list[str] = []
    for entry in untracked:
        if entry.endswith("/"):
            clashing.extend(sorted(
                p for p in added
                if p.startswith(entry) and os.path.lexists(os.path.join(main_path, p))
            ))
        elif entry in added:
            clashing.append(entry)
    return list(dict.fromkeys(clashing))


def _untracked_overwrite_blockers(
    settings: Any, scope: dict[str, Any], target_branch: str,
) -> list[dict[str, str]]:
    """Blocker for untracked files in the main checkout that the merge would overwrite.

    `_is_clean` ignores untracked files on purpose, so without this check the
    preview says "可以合并" and `git merge` then refuses with a message that
    looks like a conflict the executor could resolve.
    """
    added = _added_paths(settings, scope, target_branch)
    if not added:
        return []
    main_path = str(scope["main_path"])
    clashing = _clashing_untracked(main_path, _untracked_paths(settings, main_path), added)
    if not clashing:
        return []
    shown = "、".join(clashing[:UNTRACKED_OVERWRITE_LIMIT])
    if len(clashing) > UNTRACKED_OVERWRITE_LIMIT:
        shown += " 等"
    return [_blocker(
        CODE_TARGET_UNTRACKED_FILES,
        f"主工作目录里有没被 git 管理的同名文件（{shown}），合并会覆盖它们；请先移走或删掉，再合并",
    )]


def _untracked_overwrite_paths(stderr: str) -> list[str]:
    """Paths git refused to overwrite in its "untracked working tree files" error."""
    lines = stderr.splitlines()
    for index, line in enumerate(lines):
        if "untracked working tree files would be overwritten" not in line:
            continue
        found = []
        for candidate in lines[index + 1:]:
            if not candidate.startswith(("\t", " ")):
                break
            name = candidate.strip()
            if name:
                found.append(name)
        return found
    return []


def _merge_file_count(settings: Any, main_path: str, merge_commit: str) -> int:
    rc, out, _ = _git(
        settings,
        main_path,
        [
            "diff", "--name-only", "--no-ext-diff", "--no-textconv", "-z",
            f"{merge_commit}^1",
            merge_commit,
        ],
    )
    if rc != 0 or not merge_commit:
        return 0
    return len([p for p in out.split("\0") if p])


_ISSUE_MERGE_HEAD = "未结束的合并（MERGE_HEAD）"


def _merge_state_issues(
    settings: Any,
    main_path: str,
    *,
    main_head_before: str,
) -> list[str]:
    """Check MERGE_HEAD, HEAD and tracked files against the pre-merge state."""
    issues: list[str] = []
    merge_state = _merge_head_state(settings, main_path)
    if merge_state is None:
        issues.append("无法确认 MERGE_HEAD 状态")
    elif merge_state:
        issues.append(_ISSUE_MERGE_HEAD)

    try:
        head_after = _head_sha(settings, main_path)
    except SupervisorMergeError:
        issues.append("无法确认 HEAD 状态")
    else:
        if not head_after or head_after != main_head_before:
            issues.append("HEAD 位置已变化")

    try:
        clean = _is_clean(settings, main_path)
    except SupervisorMergeError:
        issues.append("无法确认已跟踪文件状态")
    else:
        if not clean:
            issues.append("已跟踪文件的未提交改动")
    return issues


def _merge_leftover_issues(
    settings: Any,
    main_path: str,
    *,
    main_head_before: str,
    added_paths: set[str],
    existing_added_before: set[str],
    untracked_before: set[str] | None,
) -> list[str]:
    """Describe anything keeping the main checkout from its pre-merge state."""
    issues: list[str] = []
    try:
        lock_path = _git_index_lock_path(settings, main_path)
    except SupervisorMergeError:
        issues.append("无法确认 .git/index.lock 状态")
    else:
        if lock_path is None:
            issues.append("无法确认 .git/index.lock 状态")
        elif os.path.lexists(lock_path):
            issues.append(".git/index.lock")

    issues.extend(_merge_state_issues(settings, main_path, main_head_before=main_head_before))

    leftovers = {
        p for p in added_paths
        if p not in existing_added_before and os.path.lexists(os.path.join(main_path, p))
    }
    try:
        untracked_ok, untracked_after = _untracked_paths_checked(settings, main_path)
    except SupervisorMergeError:
        issues.append("无法确认未跟踪文件状态")
    else:
        if not untracked_ok:
            issues.append("无法确认未跟踪文件状态")
        elif untracked_before is not None:
            leftovers.update(p for p in untracked_after if p not in untracked_before)

    if leftovers:
        ordered = sorted(leftovers)
        shown = "、".join(ordered[:UNTRACKED_OVERWRITE_LIMIT])
        if len(ordered) > UNTRACKED_OVERWRITE_LIMIT:
            shown += f" 等 {len(ordered)} 个文件"
        issues.append(f"残留的未跟踪文件（{shown}）")
    return issues


def _cleanup_after_merge_timeout(
    settings: Any,
    scope: dict[str, Any],
    *,
    source_branch: str,
    target_branch: str,
    main_head_before: str,
    added_paths: set[str],
    existing_added_before: set[str],
    untracked_before: set[str] | None,
) -> None:
    main_path = str(scope["main_path"])
    issues: list[str] = []
    merge_state = _merge_head_state(settings, main_path)
    if merge_state is True:
        try:
            abort_rc, _abort_out, abort_err = _git(
                settings, main_path, ["merge", "--abort"],
            )
        except SupervisorMergeError as abort_exc:
            detail = redact_text(str(abort_exc))[:MAX_MESSAGE_CHARS]
            issues.append(f"撤销合并失败：{detail}" if detail else "撤销合并失败")
            log.error(
                "merge of %s into %s timed out and merge --abort failed (worktree %s)",
                source_branch, target_branch, scope["worktree_id"], exc_info=True,
            )
        else:
            if abort_rc != 0:
                first_line = next(
                    (line.strip() for line in (abort_err or "").splitlines() if line.strip()),
                    "",
                )
                detail = redact_text(first_line)[:MAX_MESSAGE_CHARS]
                issues.append(f"撤销合并失败：{detail}" if detail else "撤销合并失败")
                log.error(
                    "merge of %s into %s timed out and merge --abort exited %s (worktree %s): %s",
                    source_branch, target_branch, abort_rc, scope["worktree_id"], detail,
                )

    issues.extend(_merge_leftover_issues(
        settings,
        main_path,
        main_head_before=main_head_before,
        added_paths=added_paths,
        existing_added_before=existing_added_before,
        untracked_before=untracked_before,
    ))
    if issues:
        raise _error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"合并超时，没能把主工作目录恢复原状，请手动检查并修复（{'；'.join(issues)}）",
            code=CODE_MERGE_ABORT_FAILED,
        )


def _run_merge_cleanup(settings: Any, main_path: str, flag: str, label: str) -> str | None:
    try:
        rc, _out, err = _git(settings, main_path, ["merge", flag])
    except SupervisorMergeError as exc:
        detail = redact_text(str(exc))[:MAX_MESSAGE_CHARS]
        return f"{label}：{detail}" if detail else label
    if rc != 0:
        first_line = next((line.strip() for line in (err or "").splitlines() if line.strip()), "")
        detail = redact_text(first_line)[:MAX_MESSAGE_CHARS]
        return f"{label}：{detail}" if detail else label
    return None


def _undo_failed_merge(
    settings: Any,
    scope: dict[str, Any],
    *,
    source_branch: str,
    target_branch: str,
    main_head_before: str,
) -> None:
    main_path = str(scope["main_path"])
    cmd_errors: list[str] = []
    if _merge_head_state(settings, main_path) is True:
        abort_err = _run_merge_cleanup(settings, main_path, "--abort", "撤销合并失败")
        if abort_err:
            cmd_errors.append(abort_err)

    issues = _merge_state_issues(settings, main_path, main_head_before=main_head_before)
    if issues == [_ISSUE_MERGE_HEAD]:
        # Older git can write MERGE_HEAD before failing on index.lock; when HEAD
        # and tracked files are untouched, --quit clears merge state without the index.
        quit_err = _run_merge_cleanup(settings, main_path, "--quit", "清理合并状态失败")
        if quit_err:
            cmd_errors.append(quit_err)
        issues = _merge_state_issues(settings, main_path, main_head_before=main_head_before)

    if issues:
        details = [*cmd_errors, *issues]
        log.error(
            "merge of %s into %s failed and could not restore main checkout (worktree %s): %s",
            source_branch, target_branch, scope["worktree_id"], "; ".join(details),
        )
        raise _error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"合并失败，没能把主工作目录恢复原状，请手动检查并修复（{'；'.join(details)}）",
            code=CODE_MERGE_ABORT_FAILED,
        )


def _run_merge(settings: Any, scope: dict[str, Any], message: str) -> dict[str, Any]:
    """Rules 6-8 for one already-locked merge attempt.

    Every blocker is re-evaluated *before* the first write: when any rule fails
    the merge is refused with a `409` and neither the worktree nor the main
    checkout is touched at all (no commit, no merge, no audit row).
    """
    main_path = str(scope["main_path"])
    target_branch = _target_branch(settings, scope)
    source_branch = _current_branch(settings, str(scope["worktree_path"]))

    # Re-check every rule: nothing may have changed since the preview.
    blockers = _collect_blockers(
        settings, scope, target_branch=target_branch, source_branch=source_branch,
    )
    if blockers:
        first = blockers[0]
        raise _error(HTTPStatus.CONFLICT, first["message"], code=first["code"])

    worktree_path = str(scope["worktree_path"])

    def _require_same_source_branch() -> None:
        # Re-read right before each write: the HEAD may not move mid-merge.
        if _current_branch(settings, worktree_path) != source_branch:
            raise _error(
                HTTPStatus.CONFLICT,
                "工作目录的分支被改动过，为安全起见不合并",
                code=CODE_BRANCH_CHANGED,
            )

    # 7a. Uncommitted work becomes a Conveyor-authored commit on the worktree.
    if _has_uncommitted(settings, worktree_path):
        _require_same_source_branch()
        _commit_worktree_changes(settings, scope, message)

    # 7b. Nothing to merge?
    if _commits_ahead(settings, scope, target_branch) <= 0:
        raise _error(
            HTTPStatus.CONFLICT,
            "这个 worktree 里没有可以合并到主分支的改动",
            code=CODE_NOTHING_TO_MERGE,
        )

    # 7c. Merge into the main checkout, never pushing anywhere. The fully
    # qualified ref keeps a same-named tag (or other ref) from being merged.
    _require_same_source_branch()
    main_head_before = _head_sha(settings, main_path)
    merge_message = MERGE_MESSAGE_TEMPLATE.format(branch=source_branch)
    # Only a merge this call started may be aborted on failure.
    merge_was_in_progress = _merge_in_progress(settings, main_path)
    added_paths = _added_paths(settings, scope, target_branch)
    existing_added_before = {
        p for p in added_paths if os.path.lexists(os.path.join(main_path, p))
    }
    untracked_ok_before, untracked_list_before = _untracked_paths_checked(settings, main_path)
    untracked_before = set(untracked_list_before) if untracked_ok_before else None
    try:
        rc, _out, err = _git(
            settings,
            main_path,
            [
                "merge",
                "--no-ff",
                "--no-verify",
                "--no-edit",
                "-m",
                merge_message,
                f"refs/heads/{source_branch}",
            ],
            terminate_grace=GIT_TERMINATE_GRACE_SECONDS,
        )
    except SupervisorMergeError as exc:
        if exc.code == GIT_TIMEOUT_CODE and not merge_was_in_progress:
            _cleanup_after_merge_timeout(
                settings,
                scope,
                source_branch=source_branch,
                target_branch=target_branch,
                main_head_before=main_head_before,
                added_paths=added_paths,
                existing_added_before=existing_added_before,
                untracked_before=untracked_before,
            )
        raise
    if rc != 0:
        conflicts = _conflicting_paths(settings, main_path)
        overwritten = _untracked_overwrite_paths(err)
        if merge_was_in_progress:
            # A merge this call did not start: leave it exactly as it was.
            raise _error(
                HTTPStatus.CONFLICT,
                "主工作目录里有一个还没结束的合并，请先手动处理完再合并",
                code=CODE_TARGET_DIRTY,
            )
        _undo_failed_merge(
            settings,
            scope,
            source_branch=source_branch,
            target_branch=target_branch,
            main_head_before=main_head_before,
        )
        if not conflicts and overwritten:
            # Not a conflict: the obstacle is an untracked file in the main
            # checkout, which no merge inside the worktree can resolve.
            shown = "、".join(overwritten[:UNTRACKED_OVERWRITE_LIMIT])
            if len(overwritten) > UNTRACKED_OVERWRITE_LIMIT:
                shown += " 等"
            raise _error(
                HTTPStatus.CONFLICT,
                f"主工作目录里有没被 git 管理的同名文件（{shown}），合并会覆盖它们；"
                "已经撤销，请先移走或删掉这些文件再合并",
                code=CODE_TARGET_UNTRACKED_FILES,
            )
        if not conflicts and _is_missing_git_identity_error(err, _out):
            raise _error(
                HTTPStatus.CONFLICT,
                "服务器上的 git 没有设置提交人信息，合并没有进行",
                code=CODE_MISSING_GIT_IDENTITY,
            )
        if not conflicts:
            # Neither a conflict nor one of the known obstacles: report what git
            # itself said instead of calling it a conflict the executor could fix.
            first_line = next((line.strip() for line in err.splitlines() if line.strip()), "")
            detail = redact_text(first_line)[:MAX_MESSAGE_CHARS]
            raise _error(
                HTTPStatus.CONFLICT,
                f"合并失败，已经撤销，主工作目录没有变化：{detail}",
                code=CODE_MERGE_FAILED,
            )
        raise _error(
            HTTPStatus.CONFLICT,
            "合并有冲突，已经撤销，主工作目录没有变化。可以让执行者在工作目录里先合并主分支再试。",
            code=CODE_MERGE_CONFLICT,
            extra={"conflicts": conflicts},
        )

    merge_commit = _head_sha(settings, main_path)
    if not merge_commit:
        raise _error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "合并之后没能读到主工作目录的 HEAD",
            code=CODE_MERGE_ABORT_FAILED,
        )

    # 7d. Audit row + honest payload.
    audit_recorded = _record_audit(
        settings,
        scope,
        source_branch=source_branch,
        target_branch=target_branch,
        merge_commit=merge_commit,
    )
    payload = {
        "merged": True,
        "target_branch": target_branch,
        "merge_commit": merge_commit,
        "files_changed": _merge_file_count(settings, main_path, merge_commit),
        "audit_recorded": audit_recorded,
    }
    if not audit_recorded:
        # The merge itself is done and reported honestly; a missing audit row
        # must reach the owner instead of only the log, or the one record of
        # what landed on the default branch is the operator's memory.
        log.error(
            "merge of %s into %s succeeded but no audit row was written (worktree %s)",
            source_branch,
            target_branch,
            scope["worktree_id"],
        )
        payload["warning"] = "合并已经完成，但审计记录没有写进去；请手动记下这次合并的提交。"
    return payload


def merge_worktree(settings: Any, worktree_id: Any, body: Any) -> dict[str, Any]:
    """Owner-confirmed 「合并到主分支」.

    Serialized per repository and holding the worktree's runtime lock, so no task
    can be dispatched on the worktree while the merge runs.
    """
    message = _validate_body(body)
    scope = _resolve_scope(settings, worktree_id)
    repo_id = str(scope["repo_id"])
    with _repo_merge_lock(repo_id):
        worktree_path = str(scope["worktree_path"])
        lock_task_id = f"{MERGE_LOCK_TASK_PREFIX}{scope['worktree_id']}"
        try:
            ags.acquire_worktree_lock(
                settings, worktree_path, lock_task_id, ttl_seconds=MERGE_LOCK_TTL_SECONDS
            )
        except Exception as exc:  # SupervisorLockError / sqlite errors
            log.warning(
                "merge lock refused for worktree %s: %s", scope["worktree_id"], exc
            )
            raise _error(
                HTTPStatus.CONFLICT,
                "这个 worktree 上还有正在跑的任务或目标，等它结束后再合并",
                code=CODE_WORKTREE_BUSY,
            ) from exc
        try:
            return _run_merge(settings, scope, message)
        finally:
            try:
                ags.release_worktree_lock(settings, worktree_path, lock_task_id)
            except Exception:
                log.warning(
                    "merge lock release failed for worktree %s",
                    scope["worktree_id"],
                    exc_info=True,
                )
