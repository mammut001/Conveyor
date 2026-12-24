"""Goal progress, stop, resume, and decider dispatch handlers for chat intents."""

from __future__ import annotations

from typing import Any

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_goals as goals_mod
from conveyor.agents import supervisor_service as svc
from conveyor.agents.goal_notify import goal_status_label

from .cards import (
    _build_duration_picker_card,
    _build_pick_project_card,
)
from .detection import (
    _DURATION_VERB_RE,
    _GITHUB_RE,
    _TIMED_VERB_DURATION_RE,
    Intent,
    _extract_goal_text,
    _extract_project_description,
    _parse_duration_match,
    _short_goal_title,
    _strip_goal_edges,
)
from .formatting import (
    DEFAULT_TIMED_GOAL_OUTCOME,
    _format_remaining_zh,
)
from .repos import (
    _find_repo_by_id,
    _match_repo_mentioned_in_text,
    _safe_list_repos,
)
from .start_flow import (
    _handle_create_project_intent,
    _handle_start_timed_goal_intent,
)
from .store import (
    _get_session_state,
    _set_recent_repo,
    create_action_card,
)

_ACTIVE_GOAL_STATES = ("running", "waiting_user", "waiting_quota")


def _has_running_goal(settings: Any) -> bool:
    if not svc.is_enabled(settings):
        return False
    try:
        goals = goals_mod.list_goals(settings)
    except svc.SupervisorServiceError:
        return False
    return any(g.get("state") == "running" for g in goals)


def _handle_progress_intent(
    settings: Any,
    session_id: str,
    raw_text: str,
    *,
    running_only: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    if not svc.is_enabled(settings):
        return "目前还没有开启项目目标功能，请先检查配置。", None

    repos = _safe_list_repos(settings)
    try:
        goals = goals_mod.list_goals(settings)
    except svc.SupervisorServiceError:
        return "现在没有在跑的目标。", None

    matched_repo = None if running_only else _match_repo_mentioned_in_text(repos, raw_text)
    selected_goal: dict[str, Any] | None = None
    no_goal_prefix = ""
    fell_back_from_recent = False

    if matched_repo is not None:
        repo_goals = [g for g in goals if g.get("repo_id") == matched_repo.get("id")]
        active_repo_goals = [g for g in repo_goals if g.get("state") in _ACTIVE_GOAL_STATES]
        selected_goal = active_repo_goals[0] if active_repo_goals else (repo_goals[0] if repo_goals else None)
    else:
        active_states = ("running",) if running_only else _ACTIVE_GOAL_STATES
        active_goals = [g for g in goals if g.get("state") in active_states]
        recent_id = _get_session_state(settings, session_id).get("recent_repo_id", "")
        recent_repo = _find_repo_by_id(repos, recent_id) if recent_id else None
        if recent_id:
            recent_active = [g for g in active_goals if g.get("repo_id") == recent_id]
            if recent_active:
                selected_goal = recent_active[0]
            elif active_goals:
                selected_goal = active_goals[0]
                fell_back_from_recent = True
                if not running_only and recent_repo is not None and recent_repo.get("name"):
                    no_goal_prefix = f"{recent_repo['name']} 还没有在跑的目标。"
        elif active_goals:
            selected_goal = active_goals[0]

    if selected_goal is None:
        return "现在没有在跑的目标。", None

    try:
        detail = goals_mod.get_goal(settings, str(selected_goal["id"]))
    except svc.SupervisorServiceError:
        detail = selected_goal

    repo = _find_repo_by_id(repos, str(detail.get("repo_id") or ""))
    repo_name = str((repo or {}).get("name") or detail.get("title") or "项目")
    repo_id = str(detail.get("repo_id") or "")
    wt_id = str(detail.get("worktree_id") or "")
    if repo_id and not no_goal_prefix and not (running_only and fell_back_from_recent):
        _set_recent_repo(settings, session_id, repo_id)

    state = str(detail.get("state") or "")
    stop_reason = str(detail.get("stop_reason") or "")
    state_label = goal_status_label(state, stop_reason)
    rem_text = (
        _format_remaining_zh(detail.get("remaining_seconds"))
        if state in _ACTIVE_GOAL_STATES
        else ""
    )
    rounds_total = int(detail.get("rounds_total") or 0)
    rounds_passed = int(detail.get("rounds_passed") or 0)

    iterations = detail.get("iterations") or []
    last_round_title = ""
    for it in reversed(iterations):
        rt = str(it.get("round_title") or "").strip()
        if rt:
            last_round_title = rt
            break

    parts = [f"{repo_name}（{state_label}）"]
    if rem_text:
        parts.append(rem_text)
    parts.append(f"已跑 {rounds_total} 轮 / 通过 {rounds_passed} 轮")
    # 已经花了多少 token：只有真的有执行者报告了用量才说，绝不编一个 0；
    # 轮次全都早于记录起点时，改成说明「那时候还没开始记录」。
    usage_phrase = ags.usage_summary_phrase(detail.get("usage"))
    if usage_phrase:
        parts.append(usage_phrase)
    line1 = "，".join(parts) + "。"
    if last_round_title:
        text = f"{line1}\n最近一轮：{last_round_title}"
    else:
        text = line1
    if no_goal_prefix:
        text = f"{no_goal_prefix}{text}"

    card = create_action_card(
        settings,
        session_id=session_id,
        title="目标进度",
        text=text,
        buttons=[
            {
                "label": "查看进度",
                "action": "open_goal_progress",
                "style": "primary",
                "client_payload": {
                    "view": "code",
                    "tab": "goals",
                    "repo_id": repo_id,
                    "worktree_id": wt_id,
                },
                "server_payload": {},
            }
        ],
    )
    return text, card


def _handle_stop_intent(
    settings: Any,
    session_id: str,
    raw_text: str,
) -> tuple[str, dict[str, Any] | None]:
    if not svc.is_enabled(settings):
        return "目前还没有开启项目目标功能，请先检查配置。", None

    repos = _safe_list_repos(settings)
    try:
        goals = goals_mod.list_goals(settings)
    except svc.SupervisorServiceError:
        return "现在没有在跑的目标。", None

    active_goals = [g for g in goals if g.get("state") in _ACTIVE_GOAL_STATES]
    if not active_goals:
        return "现在没有在跑的目标。", None

    matched_repo = _match_repo_mentioned_in_text(repos, raw_text)
    target_goal: dict[str, Any] | None = None
    if matched_repo is not None:
        for g in active_goals:
            if g.get("repo_id") == matched_repo.get("id"):
                target_goal = g
                break
        if target_goal is None:
            return f"「{matched_repo['name']}」现在没有在跑的目标。", None
    else:
        recent_id = _get_session_state(settings, session_id).get("recent_repo_id", "")
        if recent_id:
            for g in active_goals:
                if g.get("repo_id") == recent_id:
                    target_goal = g
                    break
        if target_goal is None:
            target_goal = active_goals[0]

    repo = _find_repo_by_id(repos, str(target_goal.get("repo_id") or ""))
    repo_name = str((repo or {}).get("name") or target_goal.get("title") or "当前项目")
    if repo is not None:
        _set_recent_repo(settings, session_id, str(repo["id"]))

    text = f"要停止 {repo_name} 的目标吗？已经做好的改动会保留。"
    card = create_action_card(
        settings,
        session_id=session_id,
        title="确认停止目标",
        text=text,
        buttons=[
            {
                "label": "停止",
                "action": "confirm_stop_goal",
                "style": "primary",
                "client_payload": {},
                "server_payload": {
                    "goal_id": str(target_goal["id"]),
                    "repo_id": str(target_goal.get("repo_id") or ""),
                    "repo_name": repo_name,
                },
            },
            {
                "label": "先不停",
                "action": "cancel_action",
                "style": "secondary",
                "client_payload": {},
                "server_payload": {"outcome": "先不停止，继续保持当前状态"},
            },
        ],
    )
    return text, card


def _handle_resume_intent(
    settings: Any,
    session_id: str,
    raw_text: str,
) -> tuple[str, dict[str, Any] | None]:
    if not svc.is_enabled(settings):
        return "目前还没有开启项目目标功能，请先检查配置。", None

    repos = _safe_list_repos(settings)
    if not repos:
        return "目前还没有项目，请先创建一个项目再继续。", None

    try:
        goals = goals_mod.list_goals(settings)
    except svc.SupervisorServiceError:
        goals = []

    matched_repo = _match_repo_mentioned_in_text(repos, raw_text)
    target_repo: dict[str, Any] | None = matched_repo
    last_goal: dict[str, Any] | None = None

    active_repo_ids = {str(r.get("id") or "") for r in repos}
    if target_repo is not None:
        repo_goals = [g for g in goals if g.get("repo_id") == target_repo.get("id")]
        non_active = [g for g in repo_goals if g.get("state") not in _ACTIVE_GOAL_STATES]
        last_goal = non_active[0] if non_active else (repo_goals[0] if repo_goals else None)
    else:
        recent_id = _get_session_state(settings, session_id).get("recent_repo_id", "")
        if recent_id and recent_id in active_repo_ids:
            recent_goals = [g for g in goals if g.get("repo_id") == recent_id]
            if recent_goals:
                non_active = [g for g in recent_goals if g.get("state") not in _ACTIVE_GOAL_STATES]
                last_goal = non_active[0] if non_active else recent_goals[0]
                target_repo = _find_repo_by_id(repos, recent_id)
        if last_goal is None and goals:
            eligible_goals = [g for g in goals if str(g.get("repo_id") or "") in active_repo_ids]
            non_active = [g for g in eligible_goals if g.get("state") not in _ACTIVE_GOAL_STATES]
            last_goal = non_active[0] if non_active else (eligible_goals[0] if eligible_goals else None)
            if last_goal is not None:
                target_repo = _find_repo_by_id(repos, str(last_goal.get("repo_id") or ""))

    if target_repo is None or last_goal is None:
        return "之前还没有做过项目目标，请直接告诉我你想在哪个项目上做什么。", None

    _set_recent_repo(settings, session_id, str(target_repo["id"]))
    last_goal_text = str(last_goal.get("outcome") or "").strip() or DEFAULT_TIMED_GOAL_OUTCOME
    short_title = _short_goal_title(last_goal_text)
    prompt_text = f"要继续在 {target_repo['name']} 上做「{short_title}」吗？选一下这次跑多久："
    return _build_duration_picker_card(
        settings,
        session_id,
        target_repo,
        last_goal_text,
        title="继续之前的目标",
        text=prompt_text,
        cancel_outcome="已取消继续目标",
    )


def _handle_decider_timed_goal_intent(
    settings: Any,
    session_id: str,
    raw_text: str,
) -> tuple[str, dict[str, Any] | None]:
    if not svc.is_enabled(settings):
        return "目前还没有开启项目目标功能，请先检查配置。", None

    repos = _safe_list_repos(settings)
    if not repos:
        return _handle_start_timed_goal_intent(
            settings,
            session_id,
            Intent(kind="start_timed_goal", duration_minutes=None, goal_text=raw_text),
            raw_text,
        )

    timed_match = _TIMED_VERB_DURATION_RE.search(raw_text) or _DURATION_VERB_RE.search(raw_text)
    clamped_dur, original_dur = _parse_duration_match(timed_match) if timed_match else (0, None)
    duration_minutes = clamped_dur if clamped_dur > 0 else None
    goal_text = _extract_goal_text(raw_text, verb_span=timed_match.span()) if timed_match else _strip_goal_edges(raw_text)

    if duration_minutes is not None:
        return _handle_start_timed_goal_intent(
            settings,
            session_id,
            Intent(
                kind="start_timed_goal",
                duration_minutes=duration_minutes,
                original_duration_minutes=original_dur,
                goal_text=goal_text,
                mentions_github=bool(_GITHUB_RE.search(raw_text)),
            ),
            raw_text,
        )

    target_repo = _match_repo_mentioned_in_text(repos, raw_text)
    if target_repo is None:
        recent_id = _get_session_state(settings, session_id).get("recent_repo_id", "")
        if recent_id:
            target_repo = _find_repo_by_id(repos, recent_id)
    if target_repo is None and len(repos) == 1:
        target_repo = repos[0]

    if target_repo is None:
        return _build_pick_project_card(
            settings,
            session_id,
            repos,
            0,
            goal_text or DEFAULT_TIMED_GOAL_OUTCOME,
            prefix_text="在哪个项目上持续改进？",
        )

    _set_recent_repo(settings, session_id, str(target_repo["id"]))
    return _build_duration_picker_card(
        settings,
        session_id,
        target_repo,
        goal_text or DEFAULT_TIMED_GOAL_OUTCOME,
    )


def _dispatch_decider_choice(
    settings: Any,
    session_id: str,
    choice: str,
    raw_text: str,
) -> tuple[str, dict[str, Any] | None]:
    if choice == "progress":
        return _handle_progress_intent(settings, session_id, raw_text)
    if choice == "stop":
        return _handle_stop_intent(settings, session_id, raw_text)
    if choice == "resume":
        return _handle_resume_intent(settings, session_id, raw_text)
    if choice == "create_project":
        return _handle_create_project_intent(
            settings,
            session_id,
            Intent(
                kind="create_project",
                project_name=None,
                goal_text=_extract_project_description(raw_text),
                mentions_github=bool(_GITHUB_RE.search(raw_text)),
            ),
        )
    if choice == "timed_goal":
        return _handle_decider_timed_goal_intent(settings, session_id, raw_text)
    return "", None
