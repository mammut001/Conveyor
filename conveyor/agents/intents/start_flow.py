"""Project creation and timed-goal start handlers for chat intents."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from conveyor.agents import supervisor_goals as goals_mod
from conveyor.agents import supervisor_service as svc
from conveyor.agents import supervisor_validation

from .cards import (
    _build_created_project_card,
    _build_existing_project_card,
    _build_pick_project_card,
    _build_timed_goal_confirmation_card,
)
from .detection import (
    MAX_DURATION_MINUTES,
    MIN_DURATION_MINUTES,
    Intent,
    _short_goal_title,
)
from .formatting import (
    DEFAULT_TIMED_GOAL_OUTCOME,
    _format_duration_zh,
    _normalize_deadline_iso,
    format_relative_deadline_zh,
)
from .repos import (
    _ensure_ready_worktree,
    _find_repo_by_id,
    _find_repo_by_name,
    _has_github_configured,
    _match_repo_mentioned_in_text,
    _repo_has_validation,
    _safe_list_repos,
    _summarize_roles_and_overrides,
)
from .store import (
    _get_session_state,
    _set_pending_state,
    _set_recent_repo,
    create_action_card,
)

# The parallel timed-goal backend task adds duration_minutes (30..1440) and
# mode ('outcome' | 'continuous'). Unknown keys are accepted safely either way.
GOAL_TIMEBOX_SUPPORTED = True


def _execute_create_project_now(
    settings: Any,
    session_id: str,
    project_name: str,
    *,
    description: str = "",
) -> tuple[str, dict[str, Any] | None]:
    try:
        result = svc.create_managed_project(settings, name=project_name)
    except svc.SupervisorServiceError as exc:
        if exc.code == "project_exists":
            existing = _find_repo_by_name(_safe_list_repos(settings), project_name)
            if existing is not None:
                _set_recent_repo(settings, session_id, str(existing["id"]))
                return _build_existing_project_card(settings, session_id, existing)
        return exc.message, None

    repo = result["repository"]
    worktree = result.get("worktree")
    _set_recent_repo(settings, session_id, str(repo["id"]))
    return _build_created_project_card(
        settings,
        session_id,
        repo,
        worktree,
        description=description,
    )


def _handle_create_project_intent(
    settings: Any,
    session_id: str,
    intent: Intent,
) -> tuple[str, dict[str, Any] | None]:
    if not svc.is_enabled(settings):
        return "目前还没有开启项目管理功能，请先检查配置。", None

    description = (intent.goal_text or "").strip()

    if intent.mentions_github:
        configured = _has_github_configured(settings)
        name_part = f"「{intent.project_name}」" if intent.project_name else ""
        if configured:
            msg = (
                f"检测到已配置 GitHub，但这个版本只会在本机为你创建托管的 Git 仓库{name_part}，"
                "不会在 GitHub 上新建。要为你创建本机托管项目吗？"
            )
        else:
            msg = (
                f"这个版本只会在本机为你创建托管的 Git 仓库{name_part}，"
                "不会在 GitHub 上新建。要为你创建本机托管项目吗？"
            )
        server_payload: dict[str, Any] = {"project_name": intent.project_name or ""}
        if description:
            server_payload["description"] = description
        card = create_action_card(
            settings,
            session_id=session_id,
            title="创建本机托管项目",
            text=msg,
            buttons=[
                {
                    "label": "创建本机托管项目",
                    "action": "create_hosted_project",
                    "style": "primary",
                    "client_payload": {},
                    "server_payload": server_payload,
                },
                {
                    "label": "取消",
                    "action": "cancel_action",
                    "style": "secondary",
                    "client_payload": {},
                    "server_payload": {"outcome": "已取消创建项目"},
                },
            ],
        )
        return msg, card

    if not intent.project_name:
        pending_payload = {"description": description} if description else {}
        _set_pending_state(settings, session_id, "awaiting_project_name", pending_payload)
        return "项目叫什么名字？（英文字母、数字、短横线）", None

    return _execute_create_project_now(
        settings,
        session_id,
        intent.project_name,
        description=description,
    )


def _handle_start_timed_goal_intent(
    settings: Any,
    session_id: str,
    intent: Intent,
    raw_text: str,
) -> tuple[str, dict[str, Any] | None]:
    if not svc.is_enabled(settings):
        return "目前还没有开启项目目标功能，请先检查配置。", None

    repos = _safe_list_repos(settings)
    if not repos:
        text = "目前还没有项目，请先创建一个项目再开始持续改进。"
        card = create_action_card(
            settings,
            session_id=session_id,
            title="还没有项目",
            text=text,
            buttons=[
                {
                    "label": "去创建项目",
                    "action": "prefill_create_project",
                    "style": "primary",
                    "client_payload": {},
                    "server_payload": {"prompt": "帮我创建一个项目叫 "},
                }
            ],
        )
        return text, card

    target_repo: dict[str, Any] | None = None
    explicit_missing_name = ""

    # 1. Explicit project name in message, or matching a known project name in text.
    if intent.project_name:
        target_repo = _find_repo_by_name(repos, intent.project_name)
        if target_repo is None:
            explicit_missing_name = intent.project_name
    else:
        target_repo = _match_repo_mentioned_in_text(repos, raw_text)

    # 2. Most recently created/opened project in this chat session.
    if target_repo is None and not explicit_missing_name:
        recent_id = _get_session_state(settings, session_id).get("recent_repo_id", "")
        if recent_id:
            target_repo = _find_repo_by_id(repos, recent_id)

    # 3. Single existing project.
    if target_repo is None and not explicit_missing_name and len(repos) == 1:
        target_repo = repos[0]

    duration_minutes = int(intent.duration_minutes or 60)

    if target_repo is None:
        prefix = (
            f"没有找到叫「{explicit_missing_name}」的项目，要在哪个项目上干？"
            if explicit_missing_name
            else "在哪个项目上干？"
        )
        return _build_pick_project_card(
            settings,
            session_id,
            repos,
            duration_minutes,
            intent.goal_text,
            prefix_text=prefix,
            original_duration_minutes=intent.original_duration_minutes,
        )

    _set_recent_repo(settings, session_id, str(target_repo["id"]))
    return _build_timed_goal_confirmation_card(
        settings,
        session_id,
        target_repo,
        duration_minutes,
        intent.original_duration_minutes,
        intent.goal_text,
    )


def _start_timed_goal_from_action(
    server: Any,
    settings: Any,
    session_id: str,
    payload: dict[str, Any],
    *,
    enable_check_script: bool = True,
) -> tuple[str, str, dict[str, Any] | None]:
    """Start a continuous timed goal after explicit confirmation.

    Returns ``(action_outcome, reply_text, follow_up_card)``.
    """
    repo_id = str(payload.get("repo_id") or "")
    duration_minutes = int(payload.get("duration_minutes") or 60)
    duration_minutes = max(MIN_DURATION_MINUTES, min(MAX_DURATION_MINUTES, duration_minutes))
    goal_text = str(payload.get("goal_text") or "").strip() or DEFAULT_TIMED_GOAL_OUTCOME

    repos = _safe_list_repos(settings)
    repo = _find_repo_by_id(repos, repo_id)
    if repo is None:
        msg = "找不到对应的项目，请到「项目」页面确认后再试。"
        card = create_action_card(
            settings,
            session_id=session_id,
            title="找不到项目",
            text=msg,
            buttons=[
                {
                    "label": "打开项目列表",
                    "action": "open_code",
                    "style": "primary",
                    "client_payload": {"view": "code"},
                    "server_payload": {},
                }
            ],
        )
        return "启动失败：找不到项目", msg, card

    _, role_overrides, executor_refusal = _summarize_roles_and_overrides(settings)
    if executor_refusal:
        card = create_action_card(
            settings,
            session_id=session_id,
            title="执行者未就绪",
            text=executor_refusal,
            buttons=[
                {
                    "label": "查看执行者设置",
                    "action": "open_workers",
                    "style": "primary",
                    "client_payload": {"view": "workers"},
                    "server_payload": {},
                }
            ],
        )
        return "启动失败：执行者未就绪", executor_refusal, card

    try:
        if enable_check_script and not _repo_has_validation(settings, str(repo["id"])):
            supervisor_validation.set_repo_validation(settings, str(repo["id"]), ["check-script"])
        requested_wt_id = str(payload.get("worktree_id") or "").strip()
        if requested_wt_id:
            worktree = next(
                (w for w in (repo.get("worktrees") or []) if str(w.get("id") or "") == requested_wt_id),
                None,
            )
            if worktree is None:
                raise svc.SupervisorServiceError(
                    HTTPStatus.NOT_FOUND,
                    "找不到原来的工作目录，请到「项目」页面确认后再试。",
                    code="worktree_not_found",
                )
        else:
            worktree = _ensure_ready_worktree(settings, repo)
        body: dict[str, Any] = {
            "repo_id": str(repo["id"]),
            "worktree_id": str(worktree["id"]),
            "title": _short_goal_title(goal_text),
            "outcome": goal_text,
            "role_overrides": role_overrides,
        }
        if session_id:
            body["origin_session_id"] = session_id
        if GOAL_TIMEBOX_SUPPORTED:
            body["duration_minutes"] = duration_minutes
            body["mode"] = "continuous"
        created_goal = goals_mod.create_goal(server, settings, body)
        if not isinstance(created_goal, dict):
            created_goal = {}
    except svc.SupervisorServiceError as exc:
        target_view = "workers" if "executor" in (exc.code or "") else "code"
        btn_label = "查看执行者设置" if target_view == "workers" else "打开项目 › 目标"
        client_payload = (
            {"view": "workers"}
            if target_view == "workers"
            else {"view": "code", "tab": "goals", "repo_id": str(repo["id"]), "worktree_id": ""}
        )
        card = create_action_card(
            settings,
            session_id=session_id,
            title="无法开始目标",
            text=exc.message,
            buttons=[
                {
                    "label": btn_label,
                    "action": "open_workers" if target_view == "workers" else "open_goal_progress",
                    "style": "primary",
                    "client_payload": client_payload,
                    "server_payload": {},
                }
            ],
        )
        return f"启动失败：{exc.message}", exc.message, card

    _set_recent_repo(settings, session_id, str(repo["id"]))
    deadline_iso = _normalize_deadline_iso(created_goal.get("deadline_at"))
    if deadline_iso:
        relative_end = format_relative_deadline_zh(duration_minutes)
        reply_text = f"已经开始了，{relative_end}。随时在 项目 › 目标 里看进度或停止。"
        duration_label = _format_duration_zh(duration_minutes)
        action_outcome = f"已开始持续改进「{repo['name']}」（{duration_label}）"
    else:
        raw_rounds = created_goal.get("max_iterations")
        try:
            rounds = int(raw_rounds) if raw_rounds is not None else goals_mod.DEFAULT_MAX_ITERATIONS
        except (TypeError, ValueError):
            rounds = goals_mod.DEFAULT_MAX_ITERATIONS
        if rounds <= 0:
            rounds = goals_mod.DEFAULT_MAX_ITERATIONS
        reply_text = f"已经开始了，最多跑 {rounds} 轮。随时在 项目 › 目标 里看进度或停止。"
        action_outcome = f"已开始持续改进「{repo['name']}」（最多 {rounds} 轮）"
    card = create_action_card(
        settings,
        session_id=session_id,
        title="已开始持续改进",
        text=reply_text,
        deadline_at=deadline_iso,
        buttons=[
            {
                "label": "查看进度",
                "action": "open_goal_progress",
                "style": "primary",
                "client_payload": {
                    "view": "code",
                    "tab": "goals",
                    "repo_id": str(repo["id"]),
                    "worktree_id": str(worktree["id"]),
                },
                "server_payload": {},
            }
        ],
    )
    return action_outcome, reply_text, card
