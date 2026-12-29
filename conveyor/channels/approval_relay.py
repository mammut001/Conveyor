"""approval_relay.py — Shared cross-channel approval relay (roadmap P2-2).

Enables a single shared approval store across Web Console, Telegram, and Feishu.
First decision wins across all surfaces; execution happens in the owning process.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable
import uuid

from conveyor.core.tool_audit import audit_tool_event
from conveyor.core.tool_confirm import PendingToolAction
from conveyor.channels.approval_relay_consumer import (
    PrefixedOutboundPort,
    RelayConsumer,
    _RELAY_TASKS,
    start_relay_worker,
)
from conveyor.channels.approval_relay_db import (
    _HOUSEKEEPING_INTERVAL_SECONDS,
    _last_housekeeping,
    _housekeeping_lock,
    _schema_ready,
    _schema_lock,
    is_relay_enabled,
    db_path,
    _connect,
)
from conveyor.channels.approval_relay_notifiers import (
    NotificationRateLimiter,
    ApprovalNotificationRequest,
    ApprovalNotifier,
    TelegramRelayNotifier,
    FeishuRelayNotifier,
    FakeNotifier,
)
from conveyor.core.redaction import redact_text, truncate

logger = logging.getLogger("conveyor.approval_relay")

INSTANCE_ID: str = uuid.uuid4().hex[:12]
PID: int = os.getpid()


# Real notifiers do blocking HTTPS calls; run them on one background worker
# thread so they never stall the bot / web console event loops. When a test
# notifier factory is installed, notifications are dispatched synchronously.
# A job already queued for the real path must keep using real notifiers even
# if a test installs a factory while that job is waiting. Otherwise the
# background send lands on the test double and count assertions flake.
_notify_executor: Any = None
_notify_executor_lock = threading.Lock()
_real_notify = threading.local()


def _dispatch_notification(fn: Callable[..., None], *args: Any, **kwargs: Any) -> None:
    if _notifier_factory is not None:
        fn(*args, **kwargs)
        return
    global _notify_executor
    with _notify_executor_lock:
        if _notify_executor is None:
            from concurrent.futures import ThreadPoolExecutor
            _notify_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="approval-relay-notify")

    def _run() -> None:
        _real_notify.active = True
        try:
            fn(*args, **kwargs)
        finally:
            _real_notify.active = False

    _notify_executor.submit(_run)


_rate_limiter = NotificationRateLimiter()


_notifier_factory: Callable[[str, Any], ApprovalNotifier | None] | None = None


def set_notifier_factory(factory: Callable[[str, Any], ApprovalNotifier | None] | None) -> None:
    global _notifier_factory
    _notifier_factory = factory


def reset_notifier_factory() -> None:
    global _notifier_factory
    _notifier_factory = None


def get_notifier(channel: str, settings: Any) -> ApprovalNotifier | None:
    # A queued real-path job sets this on the worker thread. Do not let a
    # factory installed after submit redirect that job onto a test double.
    if _notifier_factory is not None and not getattr(_real_notify, "active", False):
        return _notifier_factory(channel, settings)
    if channel == "telegram":
        return TelegramRelayNotifier(settings)
    if channel == "feishu":
        return FeishuRelayNotifier(settings)
    return None


def _resolve_target(channel: str, settings: Any) -> str | None:
    if channel == "telegram":
        uid = getattr(settings, "telegram_allowed_user_id", None)
        token = getattr(settings, "telegram_bot_token", None)
        if uid and token:
            return str(uid)
        return None
    elif channel == "feishu":
        app_id = getattr(settings, "lark_app_id", None)
        app_secret = getattr(settings, "lark_app_secret", None)
        open_id = getattr(settings, "lark_allowed_open_id", None)
        if app_id and app_secret and open_id:
            return str(open_id)
        return None
    return None


def _record_notification(
    settings: Any,
    token: str,
    channel: str,
    target: str,
    external_id: str,
) -> None:
    try:
        conn = _connect(settings)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO relay_notifications (
                        token, channel, target, external_id, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (token, channel, target, external_id, time.time()),
                )
        finally:
            conn.close()
    except Exception:
        logger.debug("Failed to record notification for token %s", token, exc_info=True)


def _notify_publish(
    settings: Any,
    action: PendingToolAction,
    *,
    summary: str,
    danger: str,
    source: str,
) -> None:
    channels = getattr(settings, "approval_relay_channels", ()) or ()
    if not channels:
        return
    redacted_arg = truncate(redact_text(action.arg or ""), 500)
    from conveyor.channels import outbound_draft_cards as cards
    if cards.enabled(settings) and cards.is_draft_token(settings, action.token):
        draft = cards._parse(settings, action.tool_name, action.arg)
        redacted_arg = truncate(redact_text(" | ".join(f"{k}: {v}" for k, v in draft.items())), 500)
    for ch in channels:
        if ch == action.channel:
            continue
        if not _rate_limiter.allow(ch):
            logger.warning("Notification rate limit exceeded for relay channel %s, dropping notification", ch)
            continue
        notifier = get_notifier(ch, settings)
        if notifier is None:
            continue
        target = _resolve_target(ch, settings)
        if not target:
            continue
        req = ApprovalNotificationRequest(
            token=action.token,
            channel=ch,
            target=str(target),
            tool_name=action.tool_name,
            summary=summary or action.tool_name,
            danger=danger or "write",
            arg_preview=redacted_arg,
            source=source,
            expires_at=float(action.expires_at),
        )
        try:
            ext_id = notifier.send(req)
            if ext_id:
                _record_notification(settings, action.token, ch, str(target), ext_id)
        except Exception:
            logger.debug("Failed to send notification on channel %s", ch, exc_info=True)


def _notify_outcome(
    settings: Any,
    token: str,
    status: str,
    via: str | None = None,
    result_preview: str | None = None,
) -> None:
    try:
        conn = _connect(settings)
        try:
            rows = conn.execute(
                "SELECT channel, target, external_id FROM relay_notifications WHERE token = ?",
                (token,),
            ).fetchall()
        finally:
            conn.close()

        if not rows:
            return

        via_label = {
            "web": "Web",
            "telegram": "Telegram",
            "feishu": "飞书",
            "origin": "原渠道",
        }.get(via or "", via or "未知")

        if status in ("approved", "done", "executed", "accepted"):
            text = f"✅ 已批准（{via_label}）"
            if result_preview:
                safe_res = truncate(redact_text(result_preview), 200)
                text += f" · 结果: {safe_res}"
        elif status in ("rejected", "cancelled", "denied"):
            text = f"❌ 已拒绝（{via_label}）"
        elif status == "expired":
            text = "⌛ 已过期"
        elif status == "failed":
            text = f"⚠️ 执行失败（{via_label}）"
            if result_preview:
                safe_res = truncate(redact_text(result_preview), 200)
                text += f" · 错误: {safe_res}"
        else:
            text = f"ℹ️ 状态: {status}（{via_label}）"

        for row in rows:
            ch = row["channel"]
            notifier = get_notifier(ch, settings)
            if notifier:
                try:
                    notifier.update(row["external_id"], row["target"], text)
                except Exception:
                    logger.debug("Failed to update notification %s on channel %s", row["external_id"], ch, exc_info=True)
    except Exception:
        logger.debug("Failed to notify outcome for token %s", token, exc_info=True)


# -----------------------------------------------------------------------------
# Core Relay API
# -----------------------------------------------------------------------------

def publish(
    settings: Any,
    action: PendingToolAction,
    *,
    summary: str = "",
    danger: str = "",
    source: str = "chat",
    origin_instance: str | None = None,
) -> bool:
    """Upsert pending row and send cross-channel notifications."""
    if not is_relay_enabled(settings):
        return False
    try:
        inst = origin_instance or INSTANCE_ID
        conn = _connect(settings)
        try:
            redacted_arg = truncate(redact_text(action.arg or ""), 2000)
            with conn:
                conn.execute(
                    """
                    INSERT INTO relay_approvals (
                        token, origin_channel, origin_pid, origin_instance,
                        tool_name, summary, arg_preview, danger, source,
                        created_at, expires_at, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                    ON CONFLICT(token) DO UPDATE SET
                        tool_name=excluded.tool_name,
                        summary=excluded.summary,
                        arg_preview=excluded.arg_preview,
                        danger=excluded.danger,
                        source=excluded.source,
                        expires_at=excluded.expires_at
                    WHERE status='pending'
                    """,
                    (
                        action.token,
                        action.channel,
                        PID,
                        inst,
                        action.tool_name,
                        summary or action.tool_name,
                        redacted_arg,
                        danger or "write",
                        source,
                        float(action.created_at),
                        float(action.expires_at),
                    ),
                )
        finally:
            conn.close()

        _dispatch_notification(_notify_publish, settings, action, summary=summary, danger=danger, source=source)
        from conveyor.core.web_push import queue_notification
        queue_notification(settings, action.token, "draft" if action.tool_name in
                           ("email.send", "github.comment", "github.create_issue") else "approval")
        return True
    except Exception:
        logger.exception("Failed to publish approval %s to relay", action.token)
        return False


def update_arg(settings: Any, token: str, new_arg: str) -> bool:
    """Update arg_preview when draft is edited."""
    if not is_relay_enabled(settings):
        return False
    try:
        redacted = truncate(redact_text(new_arg or ""), 2000)
        conn = _connect(settings)
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE relay_approvals SET arg_preview = ? WHERE token = ? AND status = 'pending'",
                    (redacted, token),
                )
                return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        logger.debug("Failed to update arg in relay for token %s", token, exc_info=True)
        return False


def decide(
    settings: Any,
    token: str,
    approve: bool,
    *,
    via: str,
    decided_by: str,
) -> str:
    """Atomic compare-and-set decision across all surfaces.

    Returns: 'won' | 'already_decided' | 'expired' | 'unknown'
    """
    if not is_relay_enabled(settings):
        return "unknown"
    now = time.time()
    new_status = "approved" if approve else "rejected"
    clean_decided_by = truncate(redact_text(str(decided_by or "")), 200)

    try:
        conn = _connect(settings)
        try:
            with conn:
                row = conn.execute(
                    "SELECT status, expires_at, tool_name, arg_preview, danger, origin_channel FROM relay_approvals WHERE token = ?",
                    (token,),
                ).fetchone()
                if row is None:
                    return "unknown"
                if row["status"] != "pending":
                    return "already_decided"
                if float(row["expires_at"]) <= now:
                    cur = conn.execute(
                        "UPDATE relay_approvals SET status = 'expired' WHERE token = ? AND status = 'pending'",
                        (token,),
                    )
                    expired_now = cur.rowcount == 1
                    outcome = "expired"
                else:
                    expired_now = False
                    outcome = ""
                if outcome != "expired":
                    if approve and row["tool_name"].startswith("browser."):
                        from conveyor.browser.browser_g3_kill import refusal
                        if refusal(settings, row["tool_name"]):
                            return "kill_switch_on"
                    cur = conn.execute(
                        """
                        UPDATE relay_approvals
                        SET status = ?, decided_via = ?, decided_by = ?, decided_at = ?
                        WHERE token = ? AND status = 'pending' AND expires_at > ?
                        """,
                        (new_status, via, clean_decided_by, now, token, now),
                    )
                    if cur.rowcount == 1:
                        outcome = "won"
                    else:
                        row2 = conn.execute(
                            "SELECT status, expires_at FROM relay_approvals WHERE token = ?",
                            (token,),
                        ).fetchone()
                        if row2 and float(row2["expires_at"]) <= now:
                            outcome = "expired"
                        else:
                            outcome = "already_decided"
        finally:
            conn.close()

        if outcome == "expired":
            if expired_now:
                _dispatch_notification(_notify_outcome, settings, token, "expired", via="system")
            return outcome
        if outcome == "won":
            audit_tool_event(
                settings,
                operator_id=clean_decided_by,
                chat_id=via,
                channel=via,
                tool_name=row["tool_name"],
                arg=row["arg_preview"],
                danger=row["danger"],
                action="relay_decided",
                via=via,
                decided_by=clean_decided_by,
                outcome=new_status,
            )
            _dispatch_notification(_notify_outcome, settings, token, new_status, via=via)

        return outcome
    except Exception:
        logger.exception("Error in approval_relay.decide for token %s", token)
        return "unknown"


def lane_busy_text(settings: Any, tool_name: str) -> str:
    """Busy text when approving tool_name now would find the Pi lane taken, else ''."""
    if tool_name != "pi.destructive_task":
        return ""
    from handlers.tools.executors import PI_LANE_BUSY_TEXT, pi_lane_busy
    return PI_LANE_BUSY_TEXT if pi_lane_busy(settings) else ""


def release_claim(settings: Any, token: str, claimed_at: float) -> bool:
    """Undo a claim that did not run: the row goes back to pending so it can be decided again.

    Only the claim this consumer made (same claimed_at) is undone.
    """
    if not is_relay_enabled(settings):
        return False
    try:
        conn = _connect(settings)
        try:
            with conn:
                cur = conn.execute(
                    """
                    UPDATE relay_approvals
                    SET status = 'pending', decided_via = NULL, decided_by = NULL,
                        decided_at = NULL, claimed_at = NULL
                    WHERE token = ? AND status = 'approved' AND claimed_at = ?
                    """,
                    (token, claimed_at),
                )
                return cur.rowcount == 1
        finally:
            conn.close()
    except Exception:
        logger.exception("Failed to release claim for token %s", token)
        return False


def mark_local(
    settings: Any,
    token: str,
    status: str,
    result_preview: str | None = None,
) -> bool:
    """Mark an action resolved locally by its origin process."""
    if not is_relay_enabled(settings):
        return False
    try:
        now = time.time()
        safe_result = truncate(redact_text(result_preview), 2000) if result_preview is not None else None
        conn = _connect(settings)
        try:
            with conn:
                # Only the first local resolution of a still-open row counts;
                # later marks (e.g. routine bookkeeping after execute_confirmed)
                # are no-ops so other surfaces are updated exactly once.
                cur = conn.execute(
                    """
                    UPDATE relay_approvals
                    SET status = ?,
                        decided_via = COALESCE(decided_via, 'origin'),
                        decided_at = COALESCE(decided_at, ?),
                        result_preview = COALESCE(?, result_preview)
                    WHERE token = ? AND status IN ('pending', 'approved', 'rejected')
                    """,
                    (status, now, safe_result, token),
                )
                changed = cur.rowcount == 1
            row = conn.execute(
                "SELECT decided_via FROM relay_approvals WHERE token = ?",
                (token,),
            ).fetchone()
        finally:
            conn.close()

        if not changed:
            return False
        via = row["decided_via"] if (row and row["decided_via"]) else "origin"
        _dispatch_notification(_notify_outcome, settings, token, status, via=via, result_preview=safe_result)
        return True
    except Exception:
        logger.debug("Failed to mark_local in relay for token %s", token, exc_info=True)
        return False


def claim_local(settings: Any, token: str, approve: bool) -> str:
    """Gate a local (origin-process) resolution against the shared store.

    Called by ``execute_confirmed`` / ``cancel_pending`` before they act, so a
    local button press and a remote decision cannot both win. Returns
    ``"ok"`` when the local action may proceed (relay off, no row, the row was
    still pending and is now decided by the origin, or the row already carries
    the same decision, e.g. the consumer executing a remote approval).
    Otherwise returns the conflicting status (``"rejected"``, ``"approved"``,
    ``"expired"``, ``"done"``, ...).
    """
    if not is_relay_enabled(settings):
        return "ok"
    want = "approved" if approve else "rejected"
    try:
        now = time.time()
        conn = _connect(settings)
        try:
            with conn:
                cur = conn.execute(
                    """
                    UPDATE relay_approvals
                    SET status = ?, decided_via = 'origin', decided_by = 'origin',
                        decided_at = ?, claimed_at = ?
                    WHERE token = ? AND status = 'pending' AND expires_at > ?
                    """,
                    (want, now, now, token, now),
                )
                if cur.rowcount == 1:
                    won = True
                    current = want
                else:
                    won = False
                    row = conn.execute(
                        "SELECT status, expires_at FROM relay_approvals WHERE token = ?", (token,)
                    ).fetchone()
                    current = (
                        "expired" if row and row["status"] == "pending" and row["expires_at"] <= now
                        else row["status"] if row else None
                    )
        finally:
            conn.close()
        if won:
            return "ok"
        # A missing relay record is *not* permission to run a dangerous tool.
        # It can mean publish failed, the database is corrupted, or a replica
        # cannot see a decision. Preserve the local pending action for retry.
        if current is None:
            return "unavailable"
        if current == want:
            return "ok"
        return str(current)
    except Exception:
        logger.exception("claim_local failed for token %s; action blocked", token)
        return "unavailable"


def claim_decisions_for_instance(
    settings: Any,
    instance: str,
    local_tokens: list[str],
) -> list[dict[str, Any]]:
    """Atomically claim decided-but-unclaimed rows in local pending store."""
    if not is_relay_enabled(settings) or not local_tokens:
        return []
    try:
        now = time.time()
        conn = _connect(settings)
        claimed: list[dict[str, Any]] = []
        try:
            with conn:
                placeholders = ",".join("?" for _ in local_tokens)
                cur = conn.execute(
                    f"""
                    UPDATE relay_approvals
                    SET claimed_at = ?
                    WHERE token IN ({placeholders})
                      AND status IN ('approved', 'rejected')
                      AND claimed_at IS NULL
                    RETURNING *
                    """,
                    [now] + local_tokens,
                )
                claimed = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
        return claimed
    except Exception:
        logger.exception("Failed to claim decisions for instance %s", instance)
        return []


def list_pending(settings: Any) -> list[dict[str, Any]]:
    """Return non-expired pending rows with lazy expiry of stale rows."""
    if not is_relay_enabled(settings):
        return []
    now = time.time()
    try:
        conn = _connect(settings)
        try:
            with conn:
                stale_rows = conn.execute(
                    "SELECT token FROM relay_approvals WHERE status = 'pending' AND expires_at <= ?",
                    (now,),
                ).fetchall()
                if stale_rows:
                    conn.execute(
                        "UPDATE relay_approvals SET status = 'expired' WHERE status = 'pending' AND expires_at <= ?",
                        (now,),
                    )
                rows = conn.execute(
                    "SELECT * FROM relay_approvals WHERE status = 'pending' ORDER BY created_at DESC"
                ).fetchall()
                result = [dict(r) for r in rows]
        finally:
            conn.close()

        for s in stale_rows:
            _dispatch_notification(_notify_outcome, settings, s["token"], "expired", via="system")

        return result
    except Exception:
        logger.exception("Failed to list pending relay approvals")
        return []


def list_foreign_pending(
    settings: Any,
    current_instance: str | None = None,
    local_tokens: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return pending rows originating from another process instance."""
    if not is_relay_enabled(settings):
        return []
    inst = current_instance or INSTANCE_ID
    all_pending = list_pending(settings)
    local_set = local_tokens or set()
    return [
        row for row in all_pending
        if row["origin_instance"] != inst and row["token"] not in local_set
    ]


def get_relay_row(settings: Any, token: str) -> dict[str, Any] | None:
    """Retrieve row by token."""
    if not is_relay_enabled(settings):
        return None
    try:
        conn = _connect(settings)
        try:
            row = conn.execute("SELECT * FROM relay_approvals WHERE token = ?", (token,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception:
        logger.debug("Failed to get relay row %s", token, exc_info=True)
        return None


