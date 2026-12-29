"""web_chat_history.py — Transcript history and cards for the web chat view."""
from __future__ import annotations

import logging
import time
from typing import Any

from conveyor.core.tool_confirm import get_pending
from conveyor.core.redaction import redact_text, truncate

logger = logging.getLogger("conveyor.web_chat")

APPROVAL_PROMPT_PREFIX = "⚠️ 危险操作需确认"


def _card_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _card_text(value: Any, limit: int = 500) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _change_card_fields(meta: dict[str, Any]) -> dict[str, Any] | None:
    job_id = _card_text(meta.get("job_id"), 80)
    if not job_id:
        return None
    return {
        "job_id": job_id,
        "files": _card_int(meta.get("files")),
        "additions": _card_int(meta.get("additions")),
        "deletions": _card_int(meta.get("deletions")),
        "state": _card_text(meta.get("state"), 40),
        "outcome": _card_text(meta.get("outcome"), 200),
    }


def _delegation_card_fields(meta: dict[str, Any]) -> dict[str, Any] | None:
    from_agent = _card_text(meta.get("from_agent"), 80)
    to_agent = _card_text(meta.get("to_agent"), 80)
    if not from_agent and not to_agent and not meta.get("from_name") and not meta.get("to_name"):
        return None
    return {
        "id": _card_text(meta.get("id"), 80),
        "from_agent": from_agent,
        "to_agent": to_agent,
        "from_name": _card_text(meta.get("from_name"), 80),
        "to_name": _card_text(meta.get("to_name"), 80),
        "status": _card_text(meta.get("status"), 40),
        "result": _card_text(meta.get("result"), 500),
    }


def _when(value: Any) -> float | None:
    """Seconds since the epoch for a transcript, job or mailbox time, or None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _iso(seconds: float | None) -> str:
    if seconds is None:
        return ""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def _insert_by_time(out: list[dict[str, Any]], cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put each card before the first transcript row that is newer than it.

    Transcript rows keep their own order; a card with no readable time goes last.
    """
    if not cards:
        return out
    ordered = sorted(cards, key=lambda card: (_when(card.get("created_at")) is None,
                                              _when(card.get("created_at")) or 0.0))
    merged: list[dict[str, Any]] = []
    pending = list(ordered)
    for item in out:
        at = _when(item.get("created_at"))
        while pending and at is not None:
            card_at = _when(pending[0].get("created_at"))
            if card_at is None or card_at > at:
                break
            merged.append(pending.pop(0))
        merged.append(item)
    merged.extend(pending)
    return merged


def _job_decisions(settings: Any, job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Newest Apply/Discard approval per job, read-only. Missing data means no decision."""
    root = getattr(settings, "codex_memory_root", None) if settings is not None else None
    ids = [job_id for job_id in job_ids if job_id][:500]
    if not root or not ids:
        return {}
    import sqlite3
    from pathlib import Path

    path = Path(root) / "state" / "job_queue.sqlite3"
    if not path.exists():
        return {}
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
        try:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_approvals'"
            ).fetchone():
                return {}
            marks = ",".join("?" * len(ids))
            rows = connection.execute(
                f"SELECT job_id, action, status, created_at, expires_at, result FROM web_approvals "
                f"WHERE job_id IN ({marks}) ORDER BY created_at ASC, id ASC",
                ids,
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return {}
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        latest[str(row["job_id"])] = dict(row)
    return latest


_DECISION_OUTCOME = {
    ("pending", "apply"): "等你确认：在待处理里批准后才会写进项目。",
    ("pending", "discard"): "等你确认：在待处理里批准后才会丢掉这些改动。",
    ("applied", "apply"): "已经应用到项目里。",
    ("discarded", "discard"): "这些改动已经丢掉了。",
    ("rejected", "apply"): "你拒绝了这次应用，改动还在。",
    ("rejected", "discard"): "你拒绝了这次丢弃，改动还在。",
}


def _decision(row: dict[str, Any] | None) -> tuple[str, str, str]:
    """(decision, outcome sentence, technical detail) for one approval row."""
    if not row:
        return "", "", ""
    action = str(row.get("action") or "")
    status = str(row.get("status") or "")
    if status == "pending":
        try:
            live = float(row.get("expires_at") or 0) >= time.time()
        except (TypeError, ValueError):
            live = False
        decision = "pending" if live else ""
    elif status == "accepted":
        decision = "applied" if action == "apply" else "discarded" if action == "discard" else ""
    elif status == "rejected":
        decision = "rejected"
    else:
        decision = ""
    outcome = _DECISION_OUTCOME.get((decision, action), "")
    detail = ""
    if decision in ("applied", "discarded"):
        detail = truncate(redact_text(str(row.get("result") or "")), 1_000)
    return decision, outcome, detail


def _synthetic_change_cards(
    session: dict[str, Any] | None,
    existing: list[dict[str, Any]],
    settings: Any = None,
) -> list[dict[str, Any]]:
    """A code change shows up as a card even when nothing wrote a transcript card for it.

    A job counts while its worktree still has changes, or once an Apply/Discard
    was asked for, so an applied change keeps its card with the result on it.
    """
    known = {
        str((item.get("change_card") or {}).get("job_id") or "")
        for item in existing
        if item.get("kind") == "change_card"
    }
    jobs = [job for job in (session or {}).get("jobs") or [] if isinstance(job, dict)]
    decisions = _job_decisions(settings, [str(job.get("id") or "") for job in jobs])
    cards: list[dict[str, Any]] = []
    for job in jobs:
        job_id = str(job.get("id") or "")
        files = job.get("changed_files") if isinstance(job.get("changed_files"), list) else []
        decision, outcome, detail = _decision(decisions.get(job_id))
        if not job_id or job_id in known or (not files and decision not in ("pending", "applied", "discarded")):
            continue
        meta = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
        cards.append({
            "role": "assistant",
            "text": "",
            "created_at": job.get("finished_at") or job.get("updated_at") or job.get("created_at") or "",
            "kind": "change_card",
            "change_card": {
                "job_id": job_id,
                "files": len(files),
                "additions": _card_int(meta.get("additions")),
                "deletions": _card_int(meta.get("deletions")),
                "state": _card_text(job.get("state"), 40),
                "decision": decision,
                "outcome": outcome,
                "detail": detail,
            },
        })
    return cards


_OPEN_DELEGATION = ("queued", "leased", "failed")


def _delegation_cards(settings: Any, session_id: str) -> list[dict[str, Any]]:
    """Delegated tasks for the Agent whose main conversation this is. Read-only.

    Same rows the old 委派记录 view listed, now in the thread. The result text
    is another Agent's output: data to show, never an instruction.
    """
    if settings is None or not session_id:
        return []
    try:
        from conveyor.agents import agents
        from conveyor.web import web_agent_screens as screens

        if not agents.enabled(settings) or not screens.features(settings).get("tasks"):
            return []
        listed = agents.AgentStore(settings).list()
        owner = next((agent for agent in listed if agent.get("session_id") == session_id), None)
        if owner is None:
            return []
        tasks = screens.list_items(settings, owner["id"], "tasks")
        results = screens.task_results(settings, owner["id"], [str(task.get("id") or "") for task in tasks])
    except Exception:
        logger.debug("Delegation cards unavailable for %s", session_id, exc_info=True)
        return []
    names = {str(agent.get("id")): str(agent.get("name") or "") for agent in listed}
    cards: list[dict[str, Any]] = []
    for task in tasks:
        task_id = str(task.get("id") or "")
        if not task_id:
            continue
        status = _card_text(task.get("status"), 40)
        result = str(results.get(task_id) or "").strip()
        cards.append({
            "role": "assistant",
            "text": "",
            "created_at": _iso(_when(task.get("created_at"))),
            "kind": "delegation_card",
            "delegation_card": {
                "id": task_id,
                "agent_id": str(owner["id"]),
                "from_agent": _card_text(task.get("from_agent"), 80),
                "to_agent": _card_text(task.get("to_agent"), 80),
                "from_name": _card_text(names.get(str(task.get("from_agent") or "")), 80),
                "to_name": _card_text(names.get(str(task.get("to_agent") or "")), 80),
                "status": status,
                "result": result[:4000],
                "cancellable": status in _OPEN_DELEGATION,
            },
        })
    return cards


def build_history(
    session: dict[str, Any] | None,
    *,
    settings: Any = None,
    session_id: str = "",
) -> list[dict[str, Any]]:
    """Transcript messages for the chat view, with approval prompts resolved.

    An approval prompt is shown as pending only while its token is still live;
    otherwise it is resolved from the later decision record (approved/denied)
    or reported as expired, so reloading never shows a stale live prompt.
    """
    raw = list((session or {}).get("messages") or [])
    decisions: dict[str, str] = {}
    for m in raw:
        meta = m.get("metadata") or {}
        # 'not_run' (busy lane) leaves the approval open, so it is not a decision.
        if m.get("kind") == "tool_result" and meta.get("approval_id") and meta.get("decision") != "not_run":
            decisions[str(meta["approval_id"])] = str(meta.get("decision") or "")
    out: list[dict[str, Any]] = []
    for m in raw:
        meta = m.get("metadata") or {}
        item: dict[str, Any] = {
            "role": m.get("role"),
            "text": m.get("content") or "",
            "created_at": m.get("created_at") or "",
            "kind": m.get("kind") or "",
        }
        if meta.get("origin_channel") in ("web", "telegram", "feishu"):
            item["origin_channel"] = meta["origin_channel"]
        text = item["text"]
        if m.get("kind") == "action_card" and meta.get("card_id") and settings is not None:
            from conveyor.agents.chat_intents import get_action_card

            card = get_action_card(settings, str(meta["card_id"]))
            if card is not None:
                item["action_card"] = card
        if m.get("kind") == "task_suggestion" and isinstance(meta.get("prompt"), str):
            from conveyor.agents.supervisor_task_draft import task_suggestion_from_metadata

            item["task_suggestion"] = task_suggestion_from_metadata(
                meta, str((session or {}).get("id") or ""),
            )
        if m.get("kind") == "change_card":
            card = _change_card_fields(meta)
            if card is not None:
                item["change_card"] = card
        if m.get("kind") == "delegation_card":
            card = _delegation_card_fields(meta)
            if card is not None:
                item["delegation_card"] = card
        if m.get("kind") == "tool_approval" and meta.get("approval_id"):
            token = str(meta["approval_id"])
            pending = get_pending(token)
            status = decisions.get(token) or ("pending" if pending else "expired")
            item["approval"] = {
                "id": token,
                "tool_name": meta.get("tool_name") or "",
                "arg": meta.get("arg") or "",
                "status": status,
            }
            if meta.get("tool_name") == "reminders.cancel" and meta.get("summary"):
                item["approval"]["summary"] = str(meta["summary"])
            if pending is not None and status == "pending":
                item["approval"]["expires_in_seconds"] = max(
                    0, int(pending.expires_at - time.time())
                )
        elif m.get("role") == "assistant" and text.startswith(APPROVAL_PROMPT_PREFIX):
            # Legacy prompt without metadata: no longer decidable, outcome unknown.
            item["approval"] = {"id": "", "tool_name": "", "arg": "", "status": "closed"}
        out.append(item)
    cards = _synthetic_change_cards(session, out, settings)
    cards.extend(_delegation_cards(settings, str((session or {}).get("id") or session_id or "")))
    return _insert_by_time(out, cards)
