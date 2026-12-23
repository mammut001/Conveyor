"""Goal finish report and progress digest posting helpers for web chat."""

from __future__ import annotations

from typing import Any

from .delivery import _persist_follow_up_message
from .store import create_action_card

def post_goal_finish_report(
    settings: Any,
    *,
    session_id: str,
    report_text: str,
    goal_id: str,
    repo_id: str,
    worktree_id: str,
    source_branch: str,
    target_branch: str,
    outcome: str,
) -> dict[str, Any]:
    """Persist the goal finish report and its three-button action card into web chat."""
    card = create_action_card(
        settings,
        session_id=session_id,
        title="目标已结束",
        text=report_text,
        buttons=[
            {
                "label": "查看改动",
                "action": "open_project",
                "style": "secondary",
                "client_payload": {
                    "view": "code",
                    "tab": "goals",
                    "repo_id": repo_id,
                    "worktree_id": worktree_id,
                    "goal_id": goal_id,
                    "show_changes": True,
                },
                "server_payload": {},
            },
            {
                "label": "合并到主分支",
                "action": "request_merge_worktree",
                "style": "primary",
                "client_payload": {},
                "server_payload": {
                    "goal_id": goal_id,
                    "repo_id": repo_id,
                    "worktree_id": worktree_id,
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                },
            },
            {
                "label": "再跑 1 小时",
                "action": "rerun_goal_one_hour",
                "style": "secondary",
                "client_payload": {},
                "server_payload": {
                    "goal_id": goal_id,
                    "repo_id": repo_id,
                    "worktree_id": worktree_id,
                    "duration_minutes": 60,
                    "goal_text": outcome,
                },
            },
        ],
    )
    _persist_follow_up_message(settings, session_id, report_text, card)
    return card


def post_goal_progress_digest(
    settings: Any,
    *,
    session_id: str,
    text: str,
) -> dict[str, Any]:
    """Persist one short progress digest message into the goal's web-chat session."""
    return _persist_follow_up_message(settings, session_id, text)
