"""Turn resolution and web-chat interception for chat intents."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from conveyor.agents import intent_decider

from .cards import _build_clarifying_card
from .classify import classify_intent
from .delivery import (
    _compute_decider_notice,
    _emit_card_reply,
    _emit_decider_notice,
    _emit_plain_reply,
)
from .detection import detect_intent, detect_status_intent, is_activity_question
from .goal_flow import (
    _dispatch_decider_choice,
    _handle_progress_intent,
    _has_running_goal,
)
from .start_flow import (
    _execute_create_project_now,
    _handle_create_project_intent,
    _handle_start_timed_goal_intent,
)
from .store import _clear_pending_state, _has_active_pending

logger = logging.getLogger("conveyor.agents.chat_intents")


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
        description = str((pending.get("pending_payload") or {}).get("description") or "").strip()
        reply_text, card = _execute_create_project_now(
            settings,
            session_id,
            candidate,
            description=description,
        )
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

    if is_activity_question(raw):
        if _has_running_goal(settings):
            reply_text, card = _handle_progress_intent(settings, session_id, raw)
            return (True, reply_text, card, "")
        return (False, "", None, "")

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
