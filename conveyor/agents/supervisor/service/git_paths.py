from __future__ import annotations

import logging
import os
import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from conveyor.core.subprocess_env import utility_env

from ..runtime import worktree as runtime_worktree
from .common import (
    MAX_BRANCH_CHARS,
    MAX_PATH_CHARS,
    MAX_REF_CHARS,
    SupervisorServiceError,
    _FORBIDDEN_REF_SUBSTRINGS,
    _ID_TOKEN_RE,
)

log = logging.getLogger("conveyor.supervisor_service")

# ---------------------------------------------------------------------------
# Input & Git validation helpers
# ---------------------------------------------------------------------------

# Owner-facing validation text: plain Chinese, no git jargon. The ``code`` field is
# what clients and tests match on, so it never changes with the wording.

_PATH_FIELD_LABELS = {"path": "路径", "repo_path": "仓库路径", "worktree_path": "工作目录路径"}


def _path_label(field_name: str) -> str:
    return _PATH_FIELD_LABELS.get(field_name, "路径")


def _validate_id_token(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"{field_name} 需要是文字",
            code="invalid_input",
        )
    cleaned = value.strip()
    if not cleaned or not _ID_TOKEN_RE.match(cleaned):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"{field_name} 不正确",
            code="invalid_input",
        )
    return cleaned


def _canonicalize_user_path(raw: Any, field_name: str = "path") -> str:
    label = _path_label(field_name)
    if not isinstance(raw, str):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"请填写{label}",
            code="invalid_path",
        )
    trimmed = raw.strip()
    if not trimmed or len(trimmed) > MAX_PATH_CHARS:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"{label}长度需要在 1-{MAX_PATH_CHARS} 个字符之间",
            code="invalid_path",
        )
    if any(ch in trimmed for ch in ("\x00", "\r", "\n")):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"{label}里有不允许的特殊字符",
            code="invalid_path",
        )
    expanded = os.path.expanduser(trimmed)
    if not os.path.isabs(expanded):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"请填写完整{label}（以 / 开头）",
            code="invalid_path",
        )
    raw_parts = Path(expanded).parts
    if ".." in raw_parts:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"路径里不能有 ../ 这样的上级跳转",
            code="invalid_path",
        )
    return os.path.realpath(expanded)


def _canonical_internal_path(raw: str) -> str:
    if not raw:
        return ""
    return os.path.realpath(os.path.expanduser(str(raw).strip()))


def _managed_worktree_root(settings: Any) -> Path:
    task_root = getattr(settings, "codex_task_root", "") or ""
    if not task_root:
        raise SupervisorServiceError(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "还没有配置任务目录",
        )
    return Path(_canonical_internal_path(str(task_root))) / "worktrees" / "supervisor"


def _run_git(
    settings: Any,
    repo_or_wt: str,
    args: list[str],
    *,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", repo_or_wt, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=utility_env(settings),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "Git 命令超时了，可以再试一次",
            code="git_timeout",
        ) from exc
    except OSError as exc:
        raise SupervisorServiceError(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"Git 运行失败：{exc}",
            code="git_unavailable",
        ) from exc


def validate_git_repository_root(settings: Any, raw_path: Any) -> str:
    """Validate that `raw_path` resolves to the canonical root of a real main git repository."""
    canon = _canonicalize_user_path(raw_path, "路径")
    target = Path(canon)
    if not target.exists() or not target.is_dir():
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "这个路径不存在，或者不是文件夹",
            code="invalid_repository",
        )
    top = _run_git(settings, canon, ["rev-parse", "--show-toplevel"])
    if top.returncode != 0 or not top.stdout.strip():
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "这个文件夹不是 Git 仓库",
            code="invalid_repository",
        )
    top_canon = os.path.realpath(top.stdout.strip())
    if top_canon != canon:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "请选 Git 仓库最外层的主文件夹，不要选里面的子文件夹",
            code="invalid_repository_root",
        )
    # Reject secondary linked worktrees being registered as top-level repositories.
    dirs = _run_git(settings, canon, ["rev-parse", "--git-dir", "--git-common-dir"])
    if dirs.returncode != 0:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "读不到这个仓库的信息",
            code="invalid_repository",
        )
    dir_lines = [ln.strip() for ln in dirs.stdout.splitlines() if ln.strip()]
    if len(dir_lines) >= 2:
        git_dir = os.path.realpath(os.path.join(canon, dir_lines[0]))
        common_dir = os.path.realpath(os.path.join(canon, dir_lines[1]))
        if git_dir != common_dir:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "这是 Git 的工作目录，请注册它所属的主仓库文件夹",
                code="worktree_not_repo_root",
            )
    if not runtime_worktree.repo_is_git_dir(canon):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "这个仓库没有通过检查",
            code="invalid_repository",
        )
    return canon


def _detect_default_branch(settings: Any, canon_repo: str) -> str | None:
    sym = _run_git(settings, canon_repo, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], timeout=5.0)
    if sym.returncode == 0 and sym.stdout.strip():
        val = sym.stdout.strip()
        return val.split("/", 1)[1] if val.startswith("origin/") else val
    cur = _run_git(settings, canon_repo, [" symbolic-ref".strip(), "--short", "HEAD"], timeout=5.0)
    if cur.returncode == 0 and cur.stdout.strip():
        return cur.stdout.strip()
    return None


def _validate_branch_name(settings: Any, canon_repo: str, raw_branch: Any) -> str:
    if not isinstance(raw_branch, str):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "分支名称需要是文字",
            code="invalid_branch",
        )
    branch = raw_branch.strip()
    if not branch:
        return ""
    if len(branch) > MAX_BRANCH_CHARS:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"分支名称长度不能超过 {MAX_BRANCH_CHARS} 个字符",
            code="invalid_branch",
        )
    if branch.startswith("-") or branch.startswith("/") or branch.endswith("/") or branch.endswith(".lock"):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "分支名称不符合 Git 规则，请换一个（不要以 - 或 / 开头）",
            code="invalid_branch",
        )
    if any(tok in branch for tok in _FORBIDDEN_REF_SUBSTRINGS) or any(
        ch in branch for ch in ("~", "^", ":", "?", "*", "[")
    ):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "分支名称里有不允许的字符，请换一个",
            code="invalid_branch",
        )
    chk = _run_git(settings, canon_repo, ["check-ref-format", "--branch", branch], timeout=5.0)
    if chk.returncode != 0:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "Git 不接受这个分支名称，请换一个",
            code="invalid_branch",
        )
    return chk.stdout.strip() or branch


def _validate_base_ref(settings: Any, canon_repo: str, raw_ref: Any) -> tuple[str, str]:
    """Validate optional `base_ref` and return `(ref_or_HEAD, resolved_commit_sha)`."""
    ref = "HEAD"
    if raw_ref is not None:
        if not isinstance(raw_ref, str):
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "起始位置需要是文字",
                code="invalid_base_ref",
            )
        cleaned = raw_ref.strip()
        if cleaned:
            if len(cleaned) > MAX_REF_CHARS or cleaned.startswith("-"):
                raise SupervisorServiceError(
                    HTTPStatus.BAD_REQUEST,
                    "起始位置不符合 Git 规则",
                    code="invalid_base_ref",
                )
            if any(tok in cleaned for tok in ("\x00", "\r", "\n", "\t", " ")):
                raise SupervisorServiceError(
                    HTTPStatus.BAD_REQUEST,
                    "起始位置里有不允许的字符",
                    code="invalid_base_ref",
                )
            ref = cleaned
    rev = _run_git(settings, canon_repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=8.0)
    if rev.returncode != 0 or not rev.stdout.strip():
        msg = (
            "这个仓库还没有任何提交，请先提交一次再新建工作目录"
            if ref == "HEAD"
            else f"找不到 {ref} 对应的提交，请检查起始位置"
        )
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            msg,
            code="invalid_base_ref",
        )
    return ref, rev.stdout.strip()


def _path_occupied(path: Path) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True
