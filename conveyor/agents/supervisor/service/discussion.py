from __future__ import annotations

import hashlib
import json
import logging
from http import HTTPStatus
from typing import Any, Callable

from conveyor.core.redaction import redact_text, truncate
from conveyor.core.transcript_store import get_transcript_store, session_identity

from .common import (
    SupervisorServiceError,
    _utc_now,
)

log = logging.getLogger("conveyor.supervisor_service")

MAX_SNAPSHOT_TURNS = 8
MAX_SNAPSHOT_BYTES = 16 * 1024  # ~16 KiB serialized UTF-8
DISCUSSION_KINDS: tuple[str | None, ...] = (None, "chat", "task_suggestion")


def capture_discussion_snapshot(
    settings: Any,
    session_id: str,
    *,
    max_turns: int = MAX_SNAPSHOT_TURNS,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
    kinds: tuple[str | None, ...] | list[str | None] | set[str | None] | None = DISCUSSION_KINDS,
) -> dict[str, Any]:
    """Capture a frozen snapshot of recent discussion turns for a session.

    API-to-core contract:
      metadata.discussion_snapshot = {
        session_id: actual verified worktree chat session,
        captured_at: UTC ISO timestamp,
        messages: [{id: string, role: 'user'|'assistant', text: string}],
        sha256: SHA256 of json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(',',':')).encode('utf-8'),
        truncated: bool
      }
    """
    store = get_transcript_store(settings)
    allowed_roles = ("user", "assistant")

    try:
        total_count = store.count_messages(session_id, roles=allowed_roles, kinds=kinds)
        recent_rows = store.recent_messages(session_id, limit=max_turns, roles=allowed_roles, kinds=kinds)
    except Exception as exc:
        log.error("Failed to read discussion transcript for session %s: %s", session_id, exc)
        raise SupervisorServiceError(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"读不到这个会话的记录：{exc}",
            code="transcript_read_error",
        ) from exc

    truncated = total_count > len(recent_rows)
    formatted: list[dict[str, str]] = []
    for item in recent_rows:
        raw_text = str(item.get("content") or "")
        clean_text = redact_text(raw_text).strip()
        formatted.append({
            "id": str(item.get("id") or ""),
            "role": str(item.get("role") or ""),
            "text": clean_text,
        })

    def _serialize(msgs: list[dict[str, str]]) -> bytes:
        return json.dumps(
            msgs,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    # If serialized messages exceed byte budget, drop oldest turns first
    # to retain the most meaningful recent context.
    if len(_serialize(formatted)) > max_bytes:
        truncated = True
        while len(formatted) > 1 and len(_serialize(formatted)) > max_bytes:
            formatted.pop(0)

        # If a single message still exceeds max_bytes, truncate text to fit
        if len(formatted) == 1 and len(_serialize(formatted)) > max_bytes:
            single = formatted[0]
            overhead = len(_serialize([{"id": single["id"], "role": single["role"], "text": ""}]))
            avail = max(0, max_bytes - overhead)
            single["text"] = truncate(single["text"], avail)
            while len(_serialize(formatted)) > max_bytes and len(single["text"]) > 10:
                single["text"] = single["text"][:-50]

    serialized_final = _serialize(formatted)
    digest = hashlib.sha256(serialized_final).hexdigest()

    return {
        "session_id": session_id,
        "captured_at": _utc_now(),
        "messages": formatted,
        "sha256": digest,
        "truncated": bool(truncated),
    }
