"""Server-backed chat action execution and merge-branch helpers."""

from __future__ import annotations

import logging
import sqlite3
from http import HTTPStatus
from typing import Any

from conveyor.agents import intent_decider
from conveyor.agents import supervisor_goals as goals_mod
from conveyor.agents import supervisor_merge as merge_mod
from conveyor.agents import supervisor_service as svc
from conveyor.core.transcript_store import get_transcript_store

from . import store
from .cards import (
    _build_duration_picker_card,
    _build_merge_confirmation_card,
    _build_timed_goal_confirmation_card,
)
from .delivery import _persist_follow_up_message
from .detection import (
    _PREFILLED_TIMED_GOAL_RE,
    _extract_goal_text,
    _parse_duration_match,
)
from .formatting import _format_duration_zh
from .goal_flow import _dispatch_decider_choice
from .repos import _find_repo_by_id, _safe_list_repos
from .start_flow import _execute_create_project_now, _start_timed_goal_from_action
from .store import (
    _decode_json_dict,
    _row_to_card,
    _set_pending_state,
    _set_recent_repo,
)

logger = logging.getLogger("conveyor.agents.chat_intents")

_NAVIGATION_ONLY_ACTIONS = frozenset({
    "open_project",
    "open_goal_progress",
    "open_workers",
    "open_code",
})

_PREFILL_ONLY_ACTIONS = frozenset({
    "prefill_create_project",
    "prefill_timed_goal",
})

_FAILED_OUTCOME_PREFIXES = (
    "启动失败：",
    "停止失败：",
    "合并失败：",
    "没有完成：",
    "找不到所选项目",
)

_SESSION_CHANNELS = frozenset({"telegram", "feishu", "web"})


def _resolve_session_identity(
    server: Any,
    settings: Any,
    session_id: str,
) -> tuple[str, str, str] | None:
    if not session_id:
        return None
    control = getattr(server, "control", None)
    resolver = getattr(control, "resolve_session_identity", None)
    if callable(resolver):
        try:
            resolved = resolver(session_id)
        except Exception:
            resolved = None
        if (
            isinstance(resolved, tuple)
            and len(resolved) == 3
            and all(isinstance(part, str) and part for part in resolved)
            and resolved[0] in _SESSION_CHANNELS
        ):
            return resolved
    try:
        transcript = get_transcript_store(settings).get_session(session_id)
    except Exception:
        transcript = None
    if transcript is not None:
        channel = str(transcript.get("channel") or "")
        operator_id = str(transcript.get("operator_id") or "")
        source_chat_id = str(transcript.get("source_chat_id") or "")
        if channel in _SESSION_CHANNELS and operator_id and source_chat_id:
            return channel, operator_id, source_chat_id
    # Deferred goal finish reports can land in an agent session before the owner
    # has sent a message there, leaving source_chat_id empty in TranscriptStore.
    try:
        from conveyor.agents import agents
        if agents.enabled(settings):
            for agent in agents.AgentStore(settings).list():
                if agent["session_id"] == session_id:
                    return agents.WEB_CHANNEL, agents.WEB_OPERATOR, agents.chat_id_for(agent["id"])
        elif session_id == agents.session_id_for(agents.DEFAULT_AGENT_ID):
            return agents.WEB_CHANNEL, agents.WEB_OPERATOR, agents.chat_id_for(agents.DEFAULT_AGENT_ID)
    except Exception:
        pass
    return None


def card_context_text(text: str, card: dict[str, Any] | None, channel: str = "") -> str:
    """Prefix unpressed card options so prompt truncation still keeps them."""
    if card is None:
        return text
    labels = [
        str(b.get("label") or "")
        for b in (card.get("buttons") or [])
        if isinstance(b, dict) and b.get("action") not in _NAVIGATION_ONLY_ACTIONS
    ]
    labels = [label for label in labels if label.strip()]
    if not labels:
        return text
    if channel == "feishu":
        joined = " / ".join(f"{index}. {label}" for index, label in enumerate(labels, start=1))
    else:
        joined = " / ".join(labels)
    if len(joined) > 80:
        joined = joined[:79] + "…"
    if channel == "feishu":
        return f"[已发数字选项，还没选：{joined}；发别的话后这些选项失效]\n{text}"
    return f"[已发按钮卡，还没点：{joined}]\n{text}"


def format_phone_prefill(text: str) -> str:
    return f"把这句话补全再发给我：{text.strip()}"


def _record_action_turn(
    server: Any,
    settings: Any,
    session_id: str,
    *,
    action: str,
    label: str,
    outcome: str,
    follow_up_text: str,
    client_action: dict[str, Any] | None,
    failed: bool,
    msg: Any = None,
    mirror_transcript: bool = False,
    transcript_text: str | None = None,
) -> None:
    plain_text: str | None = None
    if msg is None:
        if failed or action in _PREFILL_ONLY_ACTIONS:
            return
        if isinstance(client_action, dict) and client_action.get("type") == "prefill_chat":
            return
        identity = _resolve_session_identity(server, settings, session_id)
        if identity is None:
            return
        channel, operator_id, source_chat_id = identity
        from channel.types import InboundMessage

        msg = InboundMessage(
            channel=channel,
            operator_id=operator_id,
            chat_id=source_chat_id,
            message_id=None,
            text="",
            chat_type="p2p",
        )
        mirror_transcript = False
        assistant_text = follow_up_text if follow_up_text.strip() else outcome
    elif follow_up_text.strip():
        assistant_text = follow_up_text
        plain_text = transcript_text
    elif isinstance(client_action, dict) and client_action.get("type") == "prefill_chat":
        assistant_text = format_phone_prefill(str(client_action.get("text") or ""))
    else:
        assistant_text = outcome
    if not assistant_text:
        return
    from conveyor.agents.chat_session import record_side_turn

    record_side_turn(
        settings,
        msg,
        f"点击「{label}」",
        assistant_text,
        kind="action_card",
        mirror_transcript=mirror_transcript,
        transcript_text=plain_text,
    )


def _resolve_merge_branches(
    settings: Any,
    worktree_id: str,
    fallback_source: str,
    fallback_target: str,
) -> tuple[str, str]:
    source_branch = fallback_source.strip()
    target_branch = fallback_target.strip()
    if worktree_id:
        try:
            scope = merge_mod._resolve_scope(settings, worktree_id)
            live_source = merge_mod._current_branch(settings, str(scope["worktree_path"]))
            live_target = merge_mod._target_branch(settings, scope)
            if live_source:
                source_branch = live_source
            if live_target:
                target_branch = live_target
        except Exception:
            pass
    return source_branch or "当前工作分支", target_branch or "main"


def _execute_claimed_action(
    server: Any,
    settings: Any,
    session_id: str,
    action: str,
    btn: Any,
    server_payload: dict[str, Any],
    client_payload: dict[str, Any],
) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    outcome = f"已选择「{btn['label']}」"
    follow_up_text = ""
    follow_up_card: dict[str, Any] | None = None
    client_action: dict[str, Any] | None = None
    deferred_report_goal: dict[str, Any] | None = None

    if action == "cancel_action":
        outcome = str(server_payload.get("outcome") or "已取消")
    elif action == "prefill_create_project":
        outcome = "请在输入框中补充项目名称"
        client_action = {"type": "prefill_chat", "text": str(server_payload.get("prompt") or "帮我创建一个项目叫 ")}
    elif action == "prefill_timed_goal":
        repo_id = str(server_payload.get("repo_id") or "")
        repo_name = str(server_payload.get("repo_name") or "")
        description = str(server_payload.get("description") or "").strip()
        if repo_id:
            _set_recent_repo(settings, session_id, repo_id)
        outcome = "已填到输入框，确认后发送就开始"
        duration_minutes = 120
        goal_text = description
        if description:
            timed_match = _PREFILLED_TIMED_GOAL_RE.match(description)
            if timed_match:
                clamped_dur, _ = _parse_duration_match(timed_match)
                if clamped_dur > 0:
                    duration_minutes = clamped_dur
                    goal_text = _extract_goal_text(description, verb_span=timed_match.span())
        duration_label = _format_duration_zh(duration_minutes)
        prefix = f"在 {repo_name} 上持续改进 {duration_label}：" if repo_name else f"持续改进 {duration_label}："
        client_action = {"type": "prefill_chat", "text": f"{prefix}{goal_text}" if goal_text else prefix}
    elif action == "create_hosted_project":
        pname = str(server_payload.get("project_name") or "").strip()
        description = str(server_payload.get("description") or "").strip()
        if not pname:
            pending_payload = {"description": description} if description else {}
            _set_pending_state(settings, session_id, "awaiting_project_name", pending_payload)
            outcome = "等待输入项目名称"
            follow_up_text = "项目叫什么名字？（英文字母、数字、短横线）"
        else:
            follow_up_text, follow_up_card = _execute_create_project_now(
                settings,
                session_id,
                pname,
                description=description,
            )
            outcome = f"已处理本地托管项目「{pname}」"
    elif action == "pick_project":
        repo_id = str(server_payload.get("repo_id") or "")
        raw_dur = server_payload.get("duration_minutes")
        duration_minutes = int(raw_dur) if raw_dur is not None else 60
        raw_orig = server_payload.get("original_duration_minutes")
        original_duration_minutes = int(raw_orig) if isinstance(raw_orig, int) and raw_orig > 0 else None
        goal_text = str(server_payload.get("goal_text") or "")
        repo = _find_repo_by_id(_safe_list_repos(settings), repo_id)
        if repo is None:
            outcome = "找不到所选项目"
            follow_up_text = "找不到所选项目，请到「项目」页面确认。"
        else:
            _set_recent_repo(settings, session_id, repo_id)
            outcome = f"已选择项目「{repo['name']}」"
            if duration_minutes <= 0:
                follow_up_text, follow_up_card = _build_duration_picker_card(
                    settings,
                    session_id,
                    repo,
                    goal_text,
                )
            else:
                follow_up_text, follow_up_card = _build_timed_goal_confirmation_card(
                    settings,
                    session_id,
                    repo,
                    duration_minutes,
                    original_duration_minutes,
                    goal_text,
                )
    elif action == "pick_timed_goal_duration":
        repo_id = str(server_payload.get("repo_id") or "")
        duration_minutes = int(server_payload.get("duration_minutes") or 60)
        goal_text = str(server_payload.get("goal_text") or "")
        repo = _find_repo_by_id(_safe_list_repos(settings), repo_id)
        if repo is None:
            outcome = "找不到所选项目"
            follow_up_text = "找不到所选项目，请到「项目」页面确认。"
        else:
            _set_recent_repo(settings, session_id, repo_id)
            outcome = f"已选择持续 {_format_duration_zh(duration_minutes)}"
            follow_up_text, follow_up_card = _build_timed_goal_confirmation_card(
                settings,
                session_id,
                repo,
                duration_minutes,
                None,
                goal_text,
            )
    elif action == "confirm_stop_goal":
        goal_id = str(server_payload.get("goal_id") or "")
        repo_name = str(server_payload.get("repo_name") or "当前项目")
        try:
            stopped_goal = goals_mod.stop_goal(server, settings, goal_id, post_report=False)
        except svc.SupervisorServiceError as exc:
            outcome = f"停止失败：{exc.message}"
            follow_up_text = exc.message
        else:
            outcome = f"已停止「{repo_name}」的目标"
            follow_up_text = f"已停止 {repo_name} 的目标，已经做好的改动会保留。"
            deferred_report_goal = stopped_goal
    elif action == "confirm_clarified_intent":
        intent_choice = str(server_payload.get("intent_choice") or "")
        raw_text = str(server_payload.get("raw_text") or "")
        outcome = f"已确认：{intent_decider.INTENT_ACTION_LABELS.get(intent_choice, btn['label'])}"
        follow_up_text, follow_up_card = _dispatch_decider_choice(settings, session_id, intent_choice, raw_text)
        if not follow_up_text and follow_up_card is None:
            follow_up_text = "好的，你可以直接补充更多细节。"
    elif action == "reject_clarified_intent":
        raw_text = str(server_payload.get("raw_text") or "")
        outcome = "好的，按普通对话回答"
        if raw_text:
            _set_pending_state(settings, session_id, "skip_decider_once", {"text": raw_text})
            client_action = {"type": "normal_chat", "text": raw_text}
    elif action == "confirm_start_timed_goal":
        outcome, follow_up_text, follow_up_card = _start_timed_goal_from_action(
            server,
            settings,
            session_id,
            server_payload,
            enable_check_script=True,
        )
    elif action == "confirm_start_timed_goal_manual":
        outcome, follow_up_text, follow_up_card = _start_timed_goal_from_action(
            server,
            settings,
            session_id,
            server_payload,
            enable_check_script=False,
        )
    elif action == "edit_timed_goal":
        outcome = "已转到「项目 › 目标」修改"
        client_action = {"type": "edit_timed_goal", "payload": client_payload}
    elif action == "request_merge_worktree":
        worktree_id = str(server_payload.get("worktree_id") or "")
        repo_id = str(server_payload.get("repo_id") or "")
        branch_display, target_display = _resolve_merge_branches(
            settings,
            worktree_id,
            str(server_payload.get("source_branch") or ""),
            str(server_payload.get("target_branch") or ""),
        )
        outcome = f"准备把 {branch_display} 合并到 {target_display}"
        follow_up_text, follow_up_card = _build_merge_confirmation_card(
            settings,
            session_id,
            worktree_id=worktree_id,
            repo_id=repo_id,
            source_branch=branch_display,
            target_branch=target_display,
        )
    elif action == "confirm_merge_worktree":
        worktree_id = str(server_payload.get("worktree_id") or "")
        source_branch = str(server_payload.get("source_branch") or "当前分支")
        target_branch = str(server_payload.get("target_branch") or "main")
        try:
            merge_res = merge_mod.merge_worktree(settings, worktree_id, {"confirm": True})
        except svc.SupervisorServiceError as exc:
            err_msg = str(exc.message or "合并失败，请到「项目」页面检查后再试。")
            if isinstance(exc, merge_mod.SupervisorMergeError) and exc.extra.get("conflicts"):
                conflicts = "、".join(str(p) for p in exc.extra["conflicts"][:5])
                err_msg = f"{err_msg}（冲突文件：{conflicts}）"
            outcome = f"合并失败：{exc.message}"
            follow_up_text = err_msg
        else:
            merged_target = str(merge_res.get("target_branch") or target_branch)
            files_changed = int(merge_res.get("files_changed") or 0)
            outcome = f"已把 {source_branch} 合并到 {merged_target}"
            follow_up_text = (
                f"已经把 {source_branch} 合并到 {merged_target}（改了 {files_changed} 个文件）。"
                if files_changed > 0
                else f"已经把 {source_branch} 合并到 {merged_target}。"
            )
    elif action == "rerun_goal_one_hour":
        goal_id = str(server_payload.get("goal_id") or "").strip()
        rerun_payload = dict(server_payload)
        rerun_payload["duration_minutes"] = 60
        if goal_id:
            try:
                stored_goal = goals_mod._get_goal_row(settings, goal_id)
                if stored_goal.get("repo_id"):
                    rerun_payload["repo_id"] = str(stored_goal["repo_id"])
                if stored_goal.get("worktree_id"):
                    rerun_payload["worktree_id"] = str(stored_goal["worktree_id"])
                if stored_goal.get("outcome"):
                    rerun_payload["goal_text"] = str(stored_goal["outcome"])
            except Exception:
                pass
        outcome, follow_up_text, follow_up_card = _start_timed_goal_from_action(
            server,
            settings,
            session_id,
            rerun_payload,
            enable_check_script=False,
        )
    else:
        outcome = f"已执行「{btn['label']}」"

    return outcome, follow_up_text, follow_up_card, client_action, deferred_report_goal


def execute_action(
    server: Any,
    settings: Any,
    action_id: str,
    *,
    msg: Any = None,
    mirror_transcript: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Atomically claim and execute a server-stored action button by ID.

    Only ``action_id`` from the client is trusted; all action routing and
    parameters come from ``chat_action_buttons`` in SQLite. Replays return 409.
    Navigation-only buttons never mark a card used and remain usable even after
    an action button on the same card has been claimed.
    """
    clean_id = (action_id or "").strip()
    if not clean_id:
        return HTTPStatus.BAD_REQUEST, {"error": "缺少操作编号", "error_code": "invalid_action_id"}

    current_card: dict[str, Any] | None = None
    conn = store._connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        btn = conn.execute(
            """SELECT b.id AS btn_id, b.card_id, b.label, b.action,
                      b.client_payload_json, b.server_payload_json,
                      c.session_id, c.used, c.outcome
               FROM chat_action_buttons b
               JOIN chat_action_cards c ON c.id = b.card_id
               WHERE b.id = ?""",
            (clean_id,),
        ).fetchone()
        if btn is None:
            conn.rollback()
            return HTTPStatus.NOT_FOUND, {"error": "找不到对应的操作，可能已过期", "error_code": "action_not_found"}

        card_id = str(btn["card_id"])
        session_id = str(btn["session_id"])
        action = str(btn["action"])
        is_nav_only = action in _NAVIGATION_ONLY_ACTIONS

        if is_nav_only:
            current_card = _row_to_card(conn, card_id)
            conn.rollback()
        else:
            if int(btn["used"]) != 0:
                conn.rollback()
                return HTTPStatus.CONFLICT, {
                    "error": "这个操作已经处理过了，不能重复使用",
                    "error_code": "action_already_used",
                }
            # Claim the whole card immediately inside transaction so concurrent requests cannot double-fire.
            cur = conn.execute(
                "UPDATE chat_action_cards SET used = 1, outcome = ? WHERE id = ? AND used = 0",
                (f"已选择「{btn['label']}」", card_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return HTTPStatus.CONFLICT, {
                    "error": "这个操作已经处理过了，不能重复使用",
                    "error_code": "action_already_used",
                }
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    client_payload = _decode_json_dict(btn["client_payload_json"])
    if is_nav_only:
        return HTTPStatus.OK, {
            "ok": True,
            "card_id": card_id,
            "outcome": str(btn["outcome"] or ""),
            "card": current_card,
            "client_action": {"type": action, "payload": client_payload},
        }

    server_payload = _decode_json_dict(btn["server_payload_json"])

    try:
        (
            outcome,
            follow_up_text,
            follow_up_card,
            client_action,
            deferred_report_goal,
        ) = _execute_claimed_action(
            server,
            settings,
            session_id,
            action,
            btn,
            server_payload,
            client_payload,
        )
    except sqlite3.OperationalError:
        # Keep the claim: part of the action may have happened, and a second press could start it twice.
        logger.exception("chat action hit a locked database; leaving the card claimed")
        outcome = "没有完成：数据库正忙"
        follow_up_text = "刚才数据库正忙，这一步可能没有完成。请到「项目」页看一下；如果没有，再跟我说一次就行。"
        follow_up_card = None
        client_action = None
        deferred_report_goal = None

    # Update final outcome string on the card.
    conn = store._connect(settings)
    try:
        conn.execute("UPDATE chat_action_cards SET outcome = ? WHERE id = ?", (outcome, card_id))
        conn.commit()
        updated_card = _row_to_card(conn, card_id)
    finally:
        conn.close()

    follow_up_msg = None
    if follow_up_text:
        # Phone passes msg and mirrors via record_side_turn; avoid writing a stray two-part session row.
        follow_up_msg = _persist_follow_up_message(
            settings,
            "" if msg is not None else session_id,
            follow_up_text,
            follow_up_card,
        )
    if deferred_report_goal is not None:
        goals_mod.post_finish_report(settings, deferred_report_goal)

    failed = (
        outcome.startswith(_FAILED_OUTCOME_PREFIXES)
        or (
            action == "create_hosted_project"
            and bool(str(server_payload.get("project_name") or "").strip())
            and follow_up_card is None
        )
    )
    recorded_follow_up = (
        card_context_text(follow_up_text, follow_up_card, msg.channel)
        if msg is not None
        else follow_up_text
    )
    _record_action_turn(
        server,
        settings,
        session_id,
        action=action,
        label=str(btn["label"]),
        outcome=outcome,
        follow_up_text=recorded_follow_up,
        transcript_text=follow_up_text if msg is not None else None,
        client_action=client_action,
        failed=failed,
        msg=msg,
        mirror_transcript=mirror_transcript,
    )

    resp: dict[str, Any] = {
        "ok": True,
        "card_id": card_id,
        "outcome": outcome,
        "card": updated_card,
    }
    if follow_up_msg is not None:
        resp["follow_up_message"] = follow_up_msg
    if client_action is not None:
        resp["client_action"] = client_action
    return HTTPStatus.OK, resp
