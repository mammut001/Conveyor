from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from .models import (
    SupervisorStateError,
)
from .store import (
    _canonical_path,
    _root,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Repo / worktree validation (per-task binding)
# ---------------------------------------------------------------------------

def repo_is_git_dir(repo_path: str) -> bool:
    canon = _canonical_path(repo_path)
    if not canon:
        return False
    try:
        r = subprocess.run(
            ["git", "-C", canon, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, ValueError):
        return False
    return r.returncode == 0 and (r.stdout or "").strip() == "true"


def is_git_worktree(path: str) -> bool:
    canon = _canonical_path(path)
    if not canon:
        return False
    try:
        r = subprocess.run(
            ["git", "-C", canon, "rev-parse", "--git-dir"],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0 and bool((r.stdout or "").strip())
    except (OSError, ValueError):
        return False


def _has_live_gitdir(canon_wt: str) -> bool:
    """File-only check that a worktree still points at an existing git admin dir."""
    dot_git = Path(canon_wt) / ".git"
    try:
        if dot_git.is_dir():
            return (dot_git / "HEAD").is_file()
        with dot_git.open("rb") as fh:
            text = fh.read(4096).decode("utf-8")
        prefix = "gitdir: "
        if not text.startswith(prefix):
            return False
        target = text[len(prefix):].split("\n", 1)[0].strip()
        return bool(target) and (Path(canon_wt) / target / "HEAD").is_file()
    except (OSError, ValueError):
        return False


def registered_worktree_of(repo_path: str, worktree_path: str) -> bool:
    """True when git reports path as a worktree of that repository."""
    canon_repo = _canonical_path(repo_path)
    canon_wt = _canonical_path(worktree_path)
    if not canon_repo or not canon_wt:
        return False
    try:
        r = subprocess.run(["git", "-C", canon_repo, "worktree", "list", "--porcelain"],
                           capture_output=True, text=True, timeout=30)
        for line in (r.stdout or "").splitlines():
            if line.startswith("worktree "):
                candidate = _canonical_path(line[len("worktree "):].strip())
                if candidate and candidate == canon_wt:
                    return True
    except (OSError, ValueError):
        pass
    return False


def managed_roots(settings: Any, repo_path: str | None = None) -> list[Path]:
    roots: list[Path] = []
    task_root = getattr(settings, "codex_task_root", None)
    if task_root:
        tr = Path(_canonical_path(task_root))
        roots.append(tr)
        roots.append(tr / "worktrees")
    memory_root = getattr(settings, "codex_memory_root", None)
    if memory_root:
        roots.append(Path(_canonical_path(memory_root)))
    for name in ("workspace_roots", "worktree_roots", "task_roots"):
        for extra in getattr(settings, name, ()) or ():
            canon_extra = _canonical_path(extra)
            if canon_extra:
                roots.append(Path(canon_extra))
    if repo_path:
        canon_repo = _canonical_path(repo_path)
        if canon_repo:
            root = Path(canon_repo)
            if root.is_dir():
                roots.append(root)
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        key = _canonical_path(r)
        if key and key not in seen:
            seen.add(key)
            out.append(Path(key))
    return out


def validate_worktree(
    settings: Any,
    repo_path: str,
    worktree_path: str,
    *,
    registered_paths: frozenset[str] | None = None,
) -> tuple[bool, str]:
    """Reject arbitrary external cwd write paths; only managed git worktrees
    bound to this task's repo are accepted."""
    canon_repo = _canonical_path(repo_path)
    repo = Path(canon_repo) if canon_repo else Path("")
    if not canon_repo or not repo.is_dir() or (registered_paths is None and not repo_is_git_dir(canon_repo)):
        return False, "这个仓库不是有效的 Git 仓库"
    canon_wt = _canonical_path(worktree_path)
    if not canon_wt:
        return False, "执行前必须先选定一个工作目录"
    wt = Path(canon_wt)
    # With registered_paths, git has just listed the worktree, so a file check is enough.
    if wt == repo or not wt.is_dir() or not (
        _has_live_gitdir(canon_wt) if registered_paths is not None else is_git_worktree(canon_wt)
    ):
        return False, "这个路径不是 Git 的工作目录"
    allowed: list[Path] = []
    for root in managed_roots(settings, canon_repo):
        allowed.append(root)
        allowed.append(Path(_canonical_path(root / "worktrees")))
    inside = False
    for root in allowed:
        if root.exists() and (wt == root or root in wt.parents):
            inside = True
            break
    if not inside:
        return False, "这个工作目录不在 Conveyor 管理的位置里，请用在项目页新建的工作目录"
    is_registered = (
        canon_wt in registered_paths
        if registered_paths is not None
        else registered_worktree_of(canon_repo, canon_wt)
    )
    if not is_registered:
        return False, "这个工作目录不属于所选仓库，换一个再试"
    return True, "ok"


def create_worktree(settings: Any, repo_path: str, task_id: str,
                    *, base_ref: str = "") -> str:
    """Create a real, supervised worktree under the task root for one task."""
    canon_repo = _canonical_path(repo_path)
    if not canon_repo or not repo_is_git_dir(canon_repo):
        raise SupervisorStateError(f"repo_path is not a real git repository: {repo_path}")
    root = _managed_worktree_root(settings)
    root.mkdir(parents=True, exist_ok=True)
    _check_worktree_budget(settings, root)
    name = f"sup-{task_id[-12:]}"
    path = Path(_canonical_path(root / name))
    ref = base_ref or ""
    argv = ["git", "-C", canon_repo, "worktree", "add"]
    if ref:
        argv += ["--detach", str(path), ref]
    else:
        argv.append(str(path))
    r = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise SupervisorStateError(
            "git worktree add failed: " + (r.stderr or r.stdout or "").strip()[-500:])
    return _canonical_path(path)


def _managed_worktree_root(settings: Any) -> Path:
    task_root = getattr(settings, "codex_task_root", None)
    base = Path(_canonical_path(task_root)) if task_root else _root(settings) / "state" / "supervisor_worktrees"
    return Path(_canonical_path(base / "worktrees" / "supervisor"))


def _check_worktree_budget(settings: Any, root: Path) -> None:
    raw = os.getenv("CONVEYOR_MAX_WORKTREES_BYTES", "")
    if not raw:
        return
    try:
        budget = int(raw)
    except ValueError:
        return
    if budget <= 0:
        return
    total = 0
    for p in root.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
        if total > budget:
            raise SupervisorStateError(
                f"managed worktree budget exceeded ({total} > {budget} bytes)")
