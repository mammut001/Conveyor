"""Routine approval lifecycle persistence, expiry, restoration, and decisions."""
from __future__ import annotations

import logging
from typing import Any

from conveyor.automation.routines_store import _connect, _run_status_for_decision, init_db
from conveyor.core.redaction import truncate

logger = logging.getLogger("conveyor.routines")

# Appended to a run's output once its approval is decided, e.g. "[已拒绝]".
DECISION_LABELS = {
    "approved": "已批准",
    "denied": "已拒绝",
    "expired": "批准已过期",
    "cancelled": "已取消",
}


def record_approval_decision(
    settings: Any,
    approval_id: str,
    decision: str,
    result_text: str = "",
) -> bool:
    """Record the decision on a routine run row when its pending approval is decided."""
    init_db(settings)
    conn = _connect(settings)
    try:
        with conn:
            conn.execute(
                "UPDATE routine_approvals SET status = ? WHERE token = ?",
                (decision, approval_id),
            )
            row = conn.execute(
                "SELECT id, output FROM routine_runs WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if not row:
                return False

            label = DECISION_LABELS.get(decision, decision.capitalize())
            extra = f"\n\n[{label}：{truncate(result_text, 1000)}]" if result_text else f"\n\n[{label}]"
            new_output = truncate(row["output"] + extra, 4_000)
            conn.execute(
                "UPDATE routine_runs SET approval_status = ?, output = ?, "
                "status = CASE WHEN status = 'approval_pending' THEN ? ELSE status END "
                "WHERE id = ?",
                (decision, new_output, _run_status_for_decision(decision), row["id"]),
            )
            try:
                from conveyor.channels import approval_relay
                approval_relay.mark_local(settings, approval_id, decision, result_preview=result_text)
            except Exception:
                pass
            return True
    finally:
        conn.close()


def approval_ttl_seconds(settings: Any) -> int:
    try:
        value = int(getattr(settings, "routines_approval_ttl_seconds", 86_400) or 86_400)
    except (TypeError, ValueError):
        value = 86_400
    return max(300, min(7 * 86_400, value))


def persist_routine_approval(settings: Any, token: str, routine_id: int) -> bool:
    """Extend a routine-generated pending approval's TTL and persist it to SQLite."""
    from conveyor.core.tool_confirm import set_pending_ttl

    action = set_pending_ttl(token, approval_ttl_seconds(settings))
    if action is None:
        return False
    init_db(settings)
    conn = _connect(settings)
    try:
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO routine_approvals (
                    token, routine_id, tool_name, arg, operator_id, chat_id,
                    channel, created_at, expires_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    action.token, int(routine_id), action.tool_name, action.arg,
                    action.operator_id, action.chat_id, action.channel,
                    float(action.created_at), float(action.expires_at),
                ),
            )
        return True
    finally:
        conn.close()


def update_routine_approval_arg(settings: Any, token: str, new_arg: str) -> bool:
    """Update the arg of a persisted pending routine approval."""
    try:
        init_db(settings)
        conn = _connect(settings)
        try:
            with conn:
                cursor = conn.execute(
                    "UPDATE routine_approvals SET arg = ? WHERE token = ? AND status = 'pending'",
                    (new_arg, token),
                )
                if cursor.rowcount > 0:
                    try:
                        from conveyor.channels import approval_relay
                        approval_relay.update_arg(settings, token, new_arg)
                    except Exception:
                        pass
                    return True
                return False
        finally:
            conn.close()
    except Exception:
        logger.debug("Failed to update routine approval arg in DB", exc_info=True)
        return False


def expire_routine_approvals(settings: Any, now: float | None = None) -> int:
    """Mark persisted routine approvals past their TTL as expired (DB + inbox)."""
    import time as _time
    from conveyor.core.tool_confirm import pop_pending

    now_ts = _time.time() if now is None else now
    init_db(settings)
    conn = _connect(settings)
    try:
        with conn:
            rows = conn.execute(
                "SELECT token FROM routine_approvals WHERE status = 'pending' AND expires_at <= ?",
                (now_ts,),
            ).fetchall()
            tokens = [r["token"] for r in rows]
            for token in tokens:
                pop_pending(token)
                conn.execute("UPDATE routine_approvals SET status = 'expired' WHERE token = ?", (token,))
                conn.execute(
                    "UPDATE routine_runs SET approval_status = 'expired', "
                    "status = CASE WHEN status = 'approval_pending' THEN 'expired' ELSE status END, "
                    "output = substr(output || char(10) || char(10) || ?, 1, 4000) "
                    "WHERE approval_id = ? AND (approval_status IS NULL OR approval_status = 'pending')",
                    (f"[{DECISION_LABELS['expired']}]", token),
                )
        try:
            from conveyor.channels import approval_relay
            for token in tokens:
                approval_relay.mark_local(settings, token, "expired")
        except Exception:
            pass
        return len(tokens)
    finally:
        conn.close()


def restore_routine_approvals(settings: Any, now: float | None = None) -> int:
    """Re-load pending routine approvals into the in-memory store after a restart."""
    from conveyor.core.tool_confirm import PendingToolAction, restore_pending

    expire_routine_approvals(settings, now=now)
    conn = _connect(settings)
    try:
        rows = conn.execute(
            "SELECT * FROM routine_approvals WHERE status = 'pending' ORDER BY created_at"
        ).fetchall()
    finally:
        conn.close()
    restored = 0
    for r in rows:
        action = PendingToolAction(
            token=r["token"], tool_name=r["tool_name"], arg=r["arg"],
            operator_id=r["operator_id"], chat_id=r["chat_id"], channel=r["channel"],
            created_at=float(r["created_at"]),
            ttl_seconds=float(r["expires_at"]) - float(r["created_at"]),
        )
        if restore_pending(action):
            restored += 1
            try:
                from conveyor.channels import approval_relay
                approval_relay.publish(
                    settings,
                    action,
                    summary=r["tool_name"],
                    danger="write",
                    source="routine",
                )
            except Exception:
                pass
    return restored
