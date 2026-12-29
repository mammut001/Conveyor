"""Action card builders for chat intents."""

from __future__ import annotations

from typing import Any

from .formatting import (
    DEFAULT_TIMED_GOAL_OUTCOME,
    _duration_clamp_note,
    _format_duration_zh,
)
from .repos import (
    _first_managed_worktree,
    _repo_has_validation,
    _summarize_roles_and_overrides,
)
from .store import create_action_card


_CLARIFY_ACTION_TEXT: dict[str, str] = {
    "progress": "查看项目进度",
    "stop": "停止正在运行的目标",
    "resume": "继续之前的项目目标",
    "create_project": "创建一个新项目",
    "timed_goal": "让助手持续改进项目",
}

def _build_created_project_card(
    settings: Any,
    session_id: str,
    repo: dict[str, Any],
    worktree: dict[str, Any] | None,
    *,
    description: str = "",
) -> tuple[str, dict[str, Any]]:
    repo_name = str(repo.get("name") or "")
    repo_id = str(repo.get("id") or "")
    wt_id = str((worktree or _first_managed_worktree(repo) or {}).get("id") or "")
    text = f"已创建项目 {repo_name}（空的 Git 仓库），可以开始了。"
    prefill_server_payload: dict[str, Any] = {"repo_id": repo_id, "repo_name": repo_name}
    clean_desc = (description or "").strip()
    if clean_desc:
        prefill_server_payload["description"] = clean_desc
    card = create_action_card(
        settings,
        session_id=session_id,
        title="项目已创建",
        text=text,
        buttons=[
            {
                "label": "打开项目",
                "action": "open_project",
                "style": "primary",
                "client_payload": {"view": "code", "repo_id": repo_id, "worktree_id": wt_id},
                "server_payload": {"repo_id": repo_id, "worktree_id": wt_id},
            },
            {
                "label": "让它开始干活",
                "action": "prefill_timed_goal",
                "style": "secondary",
                "client_payload": {"repo_id": repo_id, "repo_name": repo_name},
                "server_payload": prefill_server_payload,
            },
        ],
    )
    return text, card

def _build_existing_project_card(
    settings: Any,
    session_id: str,
    repo: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    repo_name = str(repo.get("name") or "")
    repo_id = str(repo.get("id") or "")
    wt = _first_managed_worktree(repo)
    wt_id = str((wt or {}).get("id") or "")
    text = f"已经有叫「{repo_name}」的项目了，没有改动原来的文件，你可以直接打开它。"
    card = create_action_card(
        settings,
        session_id=session_id,
        title="项目已存在",
        text=text,
        buttons=[
            {
                "label": "打开项目",
                "action": "open_project",
                "style": "primary",
                "client_payload": {"view": "code", "repo_id": repo_id, "worktree_id": wt_id},
                "server_payload": {"repo_id": repo_id, "worktree_id": wt_id},
            },
        ],
    )
    return text, card

def _build_timed_goal_confirmation_card(
    settings: Any,
    session_id: str,
    repo: dict[str, Any],
    duration_minutes: int,
    original_duration_minutes: int | None,
    goal_text: str,
) -> tuple[str, dict[str, Any]]:
    repo_id = str(repo.get("id") or "")
    repo_name = str(repo.get("name") or "")
    wt = _first_managed_worktree(repo)
    wt_id = str((wt or {}).get("id") or "")
    duration_label = _format_duration_zh(duration_minutes)
    goal_display = goal_text.strip() or DEFAULT_TIMED_GOAL_OUTCOME

    roles_summary, _, _ = _summarize_roles_and_overrides(settings)
    has_validation = _repo_has_validation(settings, repo_id)
    text = (
        f"准备在 {repo_name} 上持续改进 {duration_label}：{goal_display}。"
    )
    if original_duration_minutes and original_duration_minutes != duration_minutes:
        text += _duration_clamp_note(original_duration_minutes, duration_minutes)
    text += f"{roles_summary}。时间到或者模型额度用完会自动停。"
    if not has_validation:
        text += (
            "这个项目还没有自动检查：会让执行者先写一个 scripts/check.sh 跑真正的测试，"
            "之后每一轮都用它来验证。"
        )
    buttons: list[dict[str, Any]] = [
        {
            "label": "开始",
            "action": "confirm_start_timed_goal",
            "style": "primary",
            "client_payload": {},
            "server_payload": {
                "repo_id": repo_id,
                "duration_minutes": int(duration_minutes),
                "goal_text": goal_display,
            },
        },
    ]
    if not has_validation:
        buttons.append({
            "label": "每轮等我确认",
            "action": "confirm_start_timed_goal_manual",
            "style": "secondary",
            "client_payload": {},
            "server_payload": {
                "repo_id": repo_id,
                "duration_minutes": int(duration_minutes),
                "goal_text": goal_display,
            },
        })
    buttons.extend([
        {
            "label": "改一改",
            "action": "edit_timed_goal",
            "style": "secondary",
            "client_payload": {
                "view": "code",
                "tab": "goals",
                "repo_id": repo_id,
                "worktree_id": wt_id,
                "goal_outcome": goal_display,
                "duration_minutes": int(duration_minutes),
            },
            "server_payload": {},
        },
        {
            "label": "取消",
            "action": "cancel_action",
            "style": "secondary",
            "client_payload": {},
            "server_payload": {"outcome": "已取消这次定时任务"},
        },
    ])
    card = create_action_card(
        settings,
        session_id=session_id,
        title="确认开始持续改进",
        text=text,
        buttons=buttons,
    )
    return text, card

def _build_pick_project_card(
    settings: Any,
    session_id: str,
    repos: list[dict[str, Any]],
    duration_minutes: int,
    goal_text: str,
    *,
    prefix_text: str = "",
    original_duration_minutes: int | None = None,
) -> tuple[str, dict[str, Any]]:
    prompt_text = prefix_text or "在哪个项目上干？"
    buttons: list[dict[str, Any]] = []
    for repo in repos[:6]:
        buttons.append({
            "label": str(repo["name"]),
            "action": "pick_project",
            "style": "secondary",
            "client_payload": {},
            "server_payload": {
                "repo_id": str(repo["id"]),
                "duration_minutes": int(duration_minutes),
                "original_duration_minutes": (
                    int(original_duration_minutes) if original_duration_minutes else None
                ),
                "goal_text": goal_text,
            },
        })
    card = create_action_card(
        settings,
        session_id=session_id,
        title="选择项目",
        text=prompt_text,
        buttons=buttons,
    )
    return prompt_text, card

def _build_merge_confirmation_card(
    settings: Any,
    session_id: str,
    *,
    worktree_id: str,
    repo_id: str,
    source_branch: str,
    target_branch: str,
) -> tuple[str, dict[str, Any]]:
    text = f"把 {source_branch} 合并到 {target_branch}？合并后不能自动撤销，确认要合并吗？"
    card = create_action_card(
        settings,
        session_id=session_id,
        title="确认合并到主分支",
        text=text,
        buttons=[
            {
                "label": "确认合并",
                "action": "confirm_merge_worktree",
                "style": "primary",
                "client_payload": {},
                "server_payload": {
                    "worktree_id": worktree_id,
                    "repo_id": repo_id,
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                },
            },
            {
                "label": "取消",
                "action": "cancel_action",
                "style": "secondary",
                "client_payload": {},
                "server_payload": {"outcome": "已取消合并"},
            },
        ],
    )
    return text, card

def _build_clarifying_card(
    settings: Any,
    session_id: str,
    choice: str,
    raw_text: str,
) -> tuple[str, dict[str, Any]]:
    action_phrase = _CLARIFY_ACTION_TEXT.get(choice, "执行这个操作")
    text = f"你是想{action_phrase}吗？"
    card = create_action_card(
        settings,
        session_id=session_id,
        title="确认你的意思",
        text=text,
        buttons=[
            {
                "label": "是",
                "action": "confirm_clarified_intent",
                "style": "primary",
                "client_payload": {},
                "server_payload": {"intent_choice": choice, "raw_text": raw_text},
            },
            {
                "label": "不是",
                "action": "reject_clarified_intent",
                "style": "secondary",
                "client_payload": {},
                "server_payload": {"raw_text": raw_text},
            },
        ],
    )
    return text, card

def _build_duration_picker_card(
    settings: Any,
    session_id: str,
    repo: dict[str, Any],
    goal_text: str,
    *,
    title: str = "选择持续时间",
    text: str = "",
    cancel_outcome: str = "已取消",
) -> tuple[str, dict[str, Any]]:
    repo_id = str(repo.get("id") or "")
    repo_name = str(repo.get("name") or "")
    goal_display = goal_text.strip() or DEFAULT_TIMED_GOAL_OUTCOME
    prompt_text = text or f"在 {repo_name} 上持续改进多久？"
    card = create_action_card(
        settings,
        session_id=session_id,
        title=title,
        text=prompt_text,
        buttons=[
            {
                "label": "1 小时",
                "action": "pick_timed_goal_duration",
                "style": "primary",
                "client_payload": {},
                "server_payload": {"repo_id": repo_id, "duration_minutes": 60, "goal_text": goal_display},
            },
            {
                "label": "3 小时",
                "action": "pick_timed_goal_duration",
                "style": "secondary",
                "client_payload": {},
                "server_payload": {"repo_id": repo_id, "duration_minutes": 180, "goal_text": goal_display},
            },
            {
                "label": "10 小时",
                "action": "pick_timed_goal_duration",
                "style": "secondary",
                "client_payload": {},
                "server_payload": {"repo_id": repo_id, "duration_minutes": 600, "goal_text": goal_display},
            },
            {
                "label": "取消",
                "action": "cancel_action",
                "style": "secondary",
                "client_payload": {},
                "server_payload": {"outcome": cancel_outcome},
            },
        ],
    )
    return prompt_text, card
