"""Intent detection and server-backed action cards for the owner web chat (对话).

Handles two natural-language intents cleanly and safely:
- ``create_project``: create a Conveyor-hosted empty Git repository + worktree
- ``start_timed_goal``: confirm and start a continuous timed supervisor goal

Deterministic regex patterns run first; only ambiguous intent-like messages
fall back to the configured chat-tier model for strict JSON classification.
Every interactive button points to a server-stored action ID whose payload is
authoritative on the server and disabled after a single execution.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import intent_decider
from conveyor.agents import supervisor_goals as goals_mod
from conveyor.agents import supervisor_merge as merge_mod
from conveyor.agents import supervisor_service as svc
from conveyor.agents import supervisor_validation
from conveyor.agents.goal_notify import goal_status_label
from conveyor.core.transcript_store import get_transcript_store
from conveyor.agents.intents.cards import (
    _CLARIFY_ACTION_TEXT,
    _build_clarifying_card,
    _build_created_project_card,
    _build_duration_picker_card,
    _build_existing_project_card,
    _build_merge_confirmation_card,
    _build_pick_project_card,
    _build_timed_goal_confirmation_card,
)
from conveyor.agents.intents.classify import (
    _parse_model_json,
    classify_intent,
)
from conveyor.agents.intents.delivery import (
    DECIDER_NOTICE_INTERVAL_SECONDS,
    _compute_decider_notice,
    _emit_card_reply,
    _emit_decider_notice,
    _emit_plain_reply,
    _mark_decider_notice,
    _persist_follow_up_message,
    _should_emit_decider_notice,
)
from conveyor.agents.intents.detection import (
    MAX_DURATION_MINUTES,
    MAX_GOAL_TITLE_CHARS,
    MIN_DURATION_MINUTES,
    _AMBIGUOUS_INTENT_HINT_RE,
    _CLAUSE_SPLIT_RE,
    _CN_DIGITS,
    _CREATE_ART,
    _CREATE_PREFIX,
    _CREATE_VERB,
    _DURATION_PATTERN,
    _DURATION_VERB_RE,
    _EN_CREATE_RE,
    _EN_PAST_VERB_RE,
    _FILLER_AND_PUNCT_EDGE_CHARS,
    _GITHUB_RE,
    _HOUR_CN_TOKENS,
    _LEADING_CONNECTOR_RE,
    _NAME_INTRO,
    _NAME_TOKEN,
    _NEGATION_RE,
    _NEGATIVE_INTERROGATIVE_RE,
    _PAST_TIME_RE,
    _PAST_VERB_LE_RE,
    _PROJECT_IN_TIMED_RE,
    _QUESTION_ENDING_RE,
    _REPO_NOUN,
    _REQUEST_LEAD_RE,
    _STATUS_HOWTO_ZH_RE,
    _STATUS_PROGRESS_EN_RE,
    _STATUS_PROGRESS_NEGATION_RE,
    _STATUS_PROGRESS_ZH_RE,
    _STATUS_STOP_EN_RE,
    _STATUS_STOP_ZH_RE,
    _STOP_NAME_TOKENS,
    _TIMED_ACTION_EN,
    _TIMED_ACTION_ZH,
    _TIMED_VERB_DURATION_RE,
    _ZH_CREATE_NAME_BETWEEN_RE,
    _ZH_CREATE_NAMED_AFTER_NOUN_RE,
    _ZH_CREATE_NAMED_BEFORE_NOUN_RE,
    Intent,
    _clean_project_candidate,
    _extract_goal_text,
    _is_clear_negative,
    _is_word_char,
    _parse_duration_match,
    _short_goal_title,
    _strip_goal_edges,
    detect_intent,
    detect_status_intent,
)
from conveyor.agents.intents.formatting import (
    DEFAULT_TIMED_GOAL_OUTCOME,
    _EXECUTOR_ZH_LABELS,
    _duration_clamp_note,
    _executor_label,
    _format_duration_zh,
    _format_executors_summary,
    _format_remaining_zh,
    _normalize_deadline_iso,
    format_relative_deadline_zh,
)
from conveyor.agents.intents.goal_flow import (
    _ACTIVE_GOAL_STATES,
    _dispatch_decider_choice,
    _handle_decider_timed_goal_intent,
    _handle_progress_intent,
    _handle_resume_intent,
    _handle_stop_intent,
)
from conveyor.agents.intents.goal_reports import (
    post_goal_finish_report,
    post_goal_progress_digest,
)
from conveyor.agents.intents.repos import (
    _ensure_ready_worktree,
    _find_repo_by_id,
    _find_repo_by_name,
    _first_managed_worktree,
    _has_github_configured,
    _match_repo_mentioned_in_text,
    _repo_has_validation,
    _safe_list_repos,
    _summarize_roles_and_overrides,
)
from conveyor.agents.intents.start_flow import (
    GOAL_TIMEBOX_SUPPORTED,
    _execute_create_project_now,
    _handle_create_project_intent,
    _handle_start_timed_goal_intent,
    _start_timed_goal_from_action,
)
from conveyor.agents.intents.store import (
    PENDING_TTL_SECONDS,
    _DB_INIT_LOCK,
    _INITIALIZED_DBS,
    _SCHEMA_SQL,
    _clear_pending_state,
    _connect,
    _db_path,
    _decode_json_dict,
    _get_session_state,
    _has_active_pending,
    _row_to_card,
    _set_pending_state,
    _set_recent_repo,
    create_action_card,
    get_action_card,
    get_action_card_session,
    pop_pending_choice,
    store_pending_choice,
)

logger = logging.getLogger(__name__)



_NAVIGATION_ONLY_ACTIONS = frozenset({
    "open_project",
    "open_goal_progress",
    "open_workers",
    "open_code",
})

# ---------------------------------------------------------------------------
# Helpers for formatting, GitHub check, projects, worktrees, executors
# ---------------------------------------------------------------------------



































# ---------------------------------------------------------------------------
# Delivery helpers (SSE + TranscriptStore)
# ---------------------------------------------------------------------------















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








# ---------------------------------------------------------------------------
# Intent execution paths (chat message & server action endpoint)
# ---------------------------------------------------------------------------













DECIDER_CONFIDENCE_DIRECT = 0.8
DECIDER_CONFIDENCE_CLARIFY = 0.5

_DECIDER_QUESTION_END_RE = re.compile(r"(?:[?？]|[吗呢]\s*[?？。！!]?)\s*$")
_DECIDER_QUESTION_START_RE = re.compile(r"^\s*(?:怎么|如何|为什么|什么是)")




def _is_question_for_decider(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_DECIDER_QUESTION_END_RE.search(raw) or _DECIDER_QUESTION_START_RE.search(raw))


















def has_pending_skip_decider(settings: Any, session_id: str, text: str) -> bool:
    """Return True when the owner just rejected a clarifying card for this exact text."""
    try:
        pending = _has_active_pending(settings, session_id)
    except Exception:
        return False
    if pending is None or pending.get("pending_kind") != "skip_decider_once":
        return False
    expected = str((pending.get("pending_payload") or {}).get("text") or "").strip()
    return bool(expected and expected == (text or "").strip())


def has_pending_or_detected_intent(settings: Any, session_id: str, text: str) -> bool:
    """Return True if web chat can handle this message without requiring a chat model."""
    try:
        pending = _has_active_pending(settings, session_id)
        if pending is not None and pending.get("pending_kind") != "skip_decider_once":
            return True
    except Exception:
        logger.exception("chat intent state unavailable")
    return detect_intent(text) is not None


async def resolve_intent_turn(
    settings: Any,
    session_id: str,
    raw: str,
    *,
    model: Any = None,
) -> tuple[bool, str, dict[str, Any] | None, str]:
    """Resolve one chat turn to a reply; the single source shared by web & phone.

    Returns ``(handled, reply_text, card, notice_text)``. When ``handled`` is
    ``False`` the caller falls back to its normal chat path; ``notice_text``
    may still carry a one-off 理解指令-down notice to surface first. Running
    the same patterns → decider → cards here is what lets the phone bots answer
    exactly like the web 对话.
    """
    if not raw:
        return (False, "", None, "")

    # 1. Active pending follow-up state (awaiting project name, or skip_decider_once).
    pending = _has_active_pending(settings, session_id)
    if pending is not None and pending["pending_kind"] == "skip_decider_once":
        expected = str((pending.get("pending_payload") or {}).get("text") or "").strip()
        _clear_pending_state(settings, session_id)
        if expected == raw:
            return (False, "", None, "")
    elif pending is not None and pending["pending_kind"] == "awaiting_project_name":
        _clear_pending_state(settings, session_id)
        if raw in {"取消", "算了", "不用了", "不建了", "cancel"}:
            return (True, "好的，已取消创建项目。", None, "")
        candidate = raw.strip().strip("`\"'「『」』")
        reply_text, card = _execute_create_project_now(settings, session_id, candidate)
        return (True, reply_text, card, "")

    # 2. Deterministic pattern first (always wins).
    direct = detect_intent(raw)
    if direct is not None:
        if direct.kind == "create_project":
            reply_text, card = _handle_create_project_intent(settings, session_id, direct)
            return (True, reply_text, card, "")
        if direct.kind == "start_timed_goal":
            reply_text, card = _handle_start_timed_goal_intent(settings, session_id, direct, raw)
            return (True, reply_text, card, "")
        return (False, "", None, "")

    status = detect_status_intent(raw)
    if status is not None:
        reply_text, card = _dispatch_decider_choice(settings, session_id, status, raw)
        return (True, reply_text, card, "")

    # 3. Decision model (Gemini Decisions / Jev / custom) if configured.
    if not raw.startswith("/"):
        decider_configured = intent_decider.is_configured(settings)
        decision = await asyncio.to_thread(
            intent_decider.decide_intent,
            settings,
            raw,
            intent_decider.INTENT_OPTIONS,
        )
        if decision is not None:
            if decision.choice == "chat" or decision.confidence < DECIDER_CONFIDENCE_CLARIFY:
                return (False, "", None, "")
            if _is_question_for_decider(raw) or decision.confidence < DECIDER_CONFIDENCE_DIRECT:
                reply_text, card = _build_clarifying_card(settings, session_id, decision.choice, raw)
                return (True, reply_text, card, "")
            reply_text, card = _dispatch_decider_choice(settings, session_id, decision.choice, raw)
            if not reply_text and card is None:
                return (False, "", None, "")
            return (True, reply_text, card, "")
        if decider_configured:
            # Decider was configured and errored/timed out -> fall back to normal
            # chat, saying so once when it is really unhealthy.
            return (False, "", None, _compute_decider_notice(settings, session_id))

    # 4. Legacy optional chat-tier LLM fallback when no decider is configured.
    intent = await classify_intent(raw, settings, model=model)
    if intent is None:
        return (False, "", None, "")
    if intent.kind == "create_project":
        reply_text, card = _handle_create_project_intent(settings, session_id, intent)
        return (True, reply_text, card, "")
    if intent.kind == "start_timed_goal":
        reply_text, card = _handle_start_timed_goal_intent(settings, session_id, intent, raw)
        return (True, reply_text, card, "")
    return (False, "", None, "")


async def maybe_handle_web_chat(
    msg: Any,
    port: Any,
    settings: Any,
    prompt: str,
    *,
    model: Any = None,
) -> bool:
    """Intercept owner web-chat intents and pending follow-ups.

    Returns ``True`` when this module handled the turn and emitted the reply.
    """
    try:
        session_id = str(getattr(port, "durable_session_id", "") or "")
        raw = (prompt or "").strip()
        handled, reply_text, card, notice = await resolve_intent_turn(
            settings, session_id, raw, model=model,
        )
        if notice:
            _emit_decider_notice(port, msg, notice)
        if not handled:
            return False
        if card is not None:
            _emit_card_reply(port, msg, reply_text, card)
        else:
            _emit_plain_reply(port, msg, reply_text)
        return True
    except Exception:
        logger.exception("chat intent handling failed")
        return False


def execute_action(
    server: Any,
    settings: Any,
    action_id: str,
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
    conn = _connect(settings)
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
        if repo_id:
            _set_recent_repo(settings, session_id, repo_id)
        outcome = f"已准备在 {repo_name} 上设定定时任务" if repo_name else "已准备设定定时任务"
        prefix = f"在 {repo_name} 上持续改进 2 小时：" if repo_name else "持续改进 2 小时："
        client_action = {"type": "prefill_chat", "text": prefix}
    elif action == "create_hosted_project":
        pname = str(server_payload.get("project_name") or "").strip()
        if not pname:
            _set_pending_state(settings, session_id, "awaiting_project_name", {})
            outcome = "等待输入项目名称"
            follow_up_text = "项目叫什么名字？（英文字母、数字、短横线）"
        else:
            follow_up_text, follow_up_card = _execute_create_project_now(settings, session_id, pname)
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

    # Update final outcome string on the card.
    conn = _connect(settings)
    try:
        conn.execute("UPDATE chat_action_cards SET outcome = ? WHERE id = ?", (outcome, card_id))
        conn.commit()
        updated_card = _row_to_card(conn, card_id)
    finally:
        conn.close()

    follow_up_msg = None
    if follow_up_text:
        follow_up_msg = _persist_follow_up_message(settings, session_id, follow_up_text, follow_up_card)
    if deferred_report_goal is not None:
        goals_mod.post_finish_report(settings, deferred_report_goal)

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
