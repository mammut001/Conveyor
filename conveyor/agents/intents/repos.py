"""Repository, worktree, GitHub, and executor lookup helpers."""

from __future__ import annotations

import re
from typing import Any

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc
from conveyor.agents import supervisor_validation

from .formatting import _format_executors_summary


def _has_github_configured(settings: Any) -> bool:
    if bool(getattr(settings, "github_token", "")):
        return True
    try:
        from personal_tools.github_tools import _check_config

        return _check_config(settings) is None
    except Exception:
        return False

def _summarize_roles_and_overrides(settings: Any) -> tuple[str, dict[str, dict[str, Any]], str | None]:
    """Return ``(chinese_roles_summary, role_overrides, refusal_error_or_none)``."""
    roles_cfg = ags.load_roles(settings)
    try:
        cap = svc.get_capabilities(settings)
        roles_cap = cap.get("roles") or {}
    except svc.SupervisorServiceError:
        roles_cap = {}

    role_executors: list[str] = []
    overrides: dict[str, dict[str, Any]] = {}
    any_available = False
    first_reason = ""
    ui_executors = {name for name, _label in svc._UI_EXPOSED_EXECUTORS}

    for role in ("analyst", "implementer", "reviewer"):
        rc = roles_cfg[role]
        info = roles_cap.get(role) or {}
        executor = str(info.get("executor") or rc.executor or "")
        model = info.get("model") if "model" in info else (rc.model or None)
        avail = info.get("available")
        if avail is None:
            ok, reason = ags.get_executor(settings, executor).available()
            avail = bool(ok)
        else:
            reason = str(info.get("reason") or "")
        if avail:
            any_available = True
        elif not first_reason and reason:
            first_reason = reason
        role_executors.append(executor)
        if executor in ui_executors:
            entry: dict[str, Any] = {"executor": executor}
            if model:
                entry["model"] = model
            overrides[role] = entry

    summary = _format_executors_summary(role_executors)
    refusal = None
    if not any_available:
        detail = f"（{first_reason}）" if first_reason else ""
        refusal = f"目前没有可用的执行者{detail}，请先在「执行者」页面配置好后再试。"
    return summary, overrides, refusal

def _first_managed_worktree(repo: dict[str, Any]) -> dict[str, Any] | None:
    """First managed worktree that is actually usable.

    A worktree whose folder is gone (`missing`) still owns its branch, but nothing can
    run in it until the owner restores it — never hand it to a dispatch or a card.
    """
    for wt in repo.get("worktrees") or []:
        if wt.get("managed") and not wt.get("is_main") and not wt.get("missing") \
                and str(wt.get("state") or "") != "missing":
            return wt
    return None

def _ensure_ready_worktree(settings: Any, repo: dict[str, Any]) -> dict[str, Any]:
    existing = _first_managed_worktree(repo)
    if existing is not None:
        return existing
    return svc.create_managed_worktree(settings, str(repo["id"]))

def _safe_list_repos(settings: Any) -> list[dict[str, Any]]:
    try:
        return [r for r in svc.list_repositories(settings) if not r.get("archived_at")]
    except svc.SupervisorServiceError:
        return []

def _find_repo_by_id(repos: list[dict[str, Any]], repo_id: str) -> dict[str, Any] | None:
    for r in repos:
        if r.get("id") == repo_id:
            return r
    return None

def _find_repo_by_name(repos: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    target = name.strip().lower()
    if not target:
        return None
    for r in repos:
        if str(r.get("name") or "").strip().lower() == target:
            return r
    return None

def _match_repo_mentioned_in_text(repos: list[dict[str, Any]], text: str) -> dict[str, Any] | None:
    # Prefer longest name match first so "todo-app-v2" beats "todo-app".
    for repo in sorted(repos, key=lambda r: len(str(r.get("name") or "")), reverse=True):
        rname = str(repo.get("name") or "").strip()
        if not rname:
            continue
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(rname)}(?![A-Za-z0-9_-])", text, re.IGNORECASE):
            return repo
    return None

def _repo_has_validation(settings: Any, repo_id: str) -> bool:
    if not repo_id:
        return False
    try:
        info = supervisor_validation.get_repo_validation(settings, repo_id)
    except svc.SupervisorServiceError:
        return False
    return str(info.get("source") or "none") != "none"
