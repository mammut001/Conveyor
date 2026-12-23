"""Delivery helpers (SSE, TranscriptStore, and intent-decider notices)."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

from conveyor.agents import intent_decider
from conveyor.core.transcript_store import get_transcript_store

from . import store

logger = logging.getLogger("conveyor.agents.chat_intents")

# One 「理解指令暂时用不了」 notice per chat session, not one per message.
DECIDER_NOTICE_INTERVAL_SECONDS = 6 * 60 * 60


def _emit_plain_reply(port: Any, msg: Any, text: str) -> None:
    port.emit("message", {"text": text})
    if hasattr(port, "_persist_turn"):
        port._persist_turn(msg, text, kind="chat")


def _emit_decider_notice(port: Any, msg: Any, text: str) -> None:
    """Post one system-style notice; it never becomes this turn's final answer."""
    port.emit("message", {"text": text, "kind": "notice"})
    if not hasattr(port, "_persist_turn"):
        return
    try:
        port._persist_turn(msg, text, kind="notice", final=False)
    except TypeError:
        # Ports that only know the plain signature still keep the notice in history.
        port._persist_turn(msg, text, kind="notice")


def _should_emit_decider_notice(settings: Any, session_id: str, kind: str = "") -> bool:
    """True at most once per 6 hours across all chats, unless the reason changed.

    The outage is the same in every conversation, so a new chat (or another
    assistant) does not repeat it; the console's top status keeps showing it.
    """
    if not session_id:
        return False
    conn = store._connect(settings)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS chat_decider_notices (
                   session_id TEXT PRIMARY KEY,
                   last_kind TEXT NOT NULL DEFAULT '',
                   last_notice_at REAL NOT NULL DEFAULT 0
               )"""
        )
        row = conn.execute(
            """SELECT last_kind, last_notice_at FROM chat_decider_notices
               ORDER BY last_notice_at DESC LIMIT 1"""
        ).fetchone()
        if row is None:
            return True
        if kind and str(row["last_kind"] or "") and str(row["last_kind"]) != kind:
            return True
        return (time.time() - float(row["last_notice_at"] or 0.0)) >= DECIDER_NOTICE_INTERVAL_SECONDS
    except Exception:
        logger.exception("Failed reading the intent decider notice state")
        return False
    finally:
        conn.close()


def _mark_decider_notice(settings: Any, session_id: str, kind: str) -> None:
    if not session_id:
        return
    conn = store._connect(settings)
    try:
        conn.execute(
            """INSERT INTO chat_decider_notices (session_id, last_kind, last_notice_at)
               VALUES (?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                   last_kind = excluded.last_kind,
                   last_notice_at = excluded.last_notice_at""",
            (session_id, kind or "", time.time()),
        )
        conn.commit()
    except Exception:
        logger.exception("Failed recording the intent decider notice")
    finally:
        conn.close()


def _compute_decider_notice(settings: Any, session_id: str) -> str:
    """Return (and record) the one-off 理解指令-down notice, or "" when none is due.

    Health is read first so a changed reason can be announced at once. Shared
    by the web and phone surfaces, so the outage is announced once per six
    hours across every chat without blocking the fallback answer.
    """
    if not session_id:
        return ""
    try:
        health = intent_decider.get_decider_health(settings)
    except Exception:
        logger.debug("intent decider health unavailable", exc_info=True)
        return ""
    if not health.get("unhealthy"):
        return ""
    if not _should_emit_decider_notice(settings, session_id, str(health.get("last_error_kind") or "")):
        return ""
    text = intent_decider.decider_fallback_notice(health)
    if not text:
        return ""
    _mark_decider_notice(settings, session_id, str(health.get("last_error_kind") or ""))
    return text


def _emit_card_reply(port: Any, msg: Any, text: str, card: dict[str, Any]) -> None:
    port.emit("message", {"text": text, "kind": "action_card", "action_card": card})
    if hasattr(port, "_persist_turn"):
        port._persist_turn(
            msg,
            text,
            kind="action_card",
            metadata={
                "card_id": card["id"],
                "card_title": card["title"],
                "card_text": card["text"],
            },
        )


def _persist_follow_up_message(
    settings: Any,
    session_id: str,
    text: str,
    card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    created_at = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    item: dict[str, Any] = {
        "role": "assistant",
        "text": text,
        "created_at": created_at,
        "kind": "action_card" if card else "chat",
    }
    if card is not None:
        item["action_card"] = card
    if not session_id:
        return item
    try:
        store = get_transcript_store(settings)
        metadata = None
        if card is not None:
            metadata = {
                "card_id": card["id"],
                "card_title": card["title"],
                "card_text": card["text"],
            }
        row = store.append(
            session_id,
            "assistant",
            text,
            kind=item["kind"],
            metadata=metadata,
            channel="web",
            operator_id="web-console",
        )
        row_created_at = getattr(row, "created_at", "")
        if row_created_at:
            item["created_at"] = row_created_at
    except Exception:
        logger.exception("Failed to persist chat intent follow-up message")
    return item
