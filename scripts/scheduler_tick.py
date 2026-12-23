#!/usr/bin/env python3
"""scheduler_tick.py — deliver due reminders.

Run by conveyor-scheduler.timer every 60 seconds.
Supports --dry-run for smoke testing (no network, no DB writes).
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conveyor.core.config import load_settings
from conveyor.core.logging_setup import configure_logging
from personal_tools.store import PersonalToolsStore
from conveyor.core.redaction import redact_text

logger = logging.getLogger("scheduler_tick")

_MAX_TRANSIENT_AGE = timedelta(hours=24)
_LATE_NOTICE_AFTER = timedelta(minutes=10)


def _send_telegram(settings, chat_id: str, text: str) -> None:
    from personal_tools.briefing import telegram_base_chat
    from scripts.telegram_api import send_message
    send_message(settings, text, chat_id=telegram_base_chat(chat_id))


def _is_transient_reminder_error(exc: BaseException) -> bool:
    import urllib.error
    from personal_tools.sentry import is_transient_send_error

    if is_transient_send_error(exc):
        return True
    # HTTPError subclasses URLError/OSError; keep HTTP 4xx permanent.
    return isinstance(exc, OSError) and not isinstance(exc, urllib.error.HTTPError)


def _parse_due_at(due_at: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _late_notice(settings, due_dt: datetime | None, now: datetime) -> str:
    if due_dt is None or now - due_dt <= _LATE_NOTICE_AFTER:
        return ""
    tz_name = getattr(settings, "user_timezone", None)
    try:
        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:
        tz = timezone.utc
    local = due_dt.astimezone(tz)
    return f"（原定 {local:%m-%d %H:%M}，网络恢复后补发）"


def _deliver_attempt(settings, reminder, *, dry_run: bool, late_note: str = "") -> tuple[bool, str, bool]:
    """Attempt to deliver a single reminder. Returns (ok, error_or_ok, is_transient)."""
    channel = reminder.channel
    chat_id = reminder.chat_id
    suffix = f"\n{late_note}" if late_note else ""

    if dry_run:
        logger.info("[dry-run] would deliver #%d to %s:%s: %s",
                     reminder.id, channel, chat_id, redact_text(reminder.text))
        return True, "dry-run", False

    if channel == "telegram":
        text = f"⏰ 提醒 #{reminder.id}\n{reminder.text}{suffix}"
        try:
            _send_telegram(settings, chat_id, text)
            return True, "ok", False
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}", _is_transient_reminder_error(exc)
    # Web and Feishu cannot push a reminder from here. They used to fail three
    # times and then sit as failed forever without the owner ever hearing of
    # them; deliver them to the owner's Telegram DM instead when it exists.
    if getattr(settings, "telegram_bot_token", None) and getattr(settings, "telegram_allowed_user_id", None):
        try:
            from scripts.telegram_api import send_message
            send_message(settings, f"⏰ 提醒 #{reminder.id}（在 {channel} 创建）\n{reminder.text}{suffix}")
            return True, "ok", False
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}", _is_transient_reminder_error(exc)
    return False, f"undeliverable_channel:{channel}", False


def _deliver_one(settings, reminder, *, dry_run: bool) -> tuple[bool, str]:
    """Attempt to deliver a single reminder. Returns (ok, error_or_ok)."""
    ok, info, _ = _deliver_attempt(settings, reminder, dry_run=dry_run)
    return ok, info


def _deliver_due(settings, store, dry_run: bool) -> tuple[int, int]:
    """Deliver due pending reminders. Returns (delivered, failed)."""
    due = store.list_due_deliverable_reminders()
    if not due:
        logger.debug("No due deliverable reminders.")
        return 0, 0

    now = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now.isoformat()
    delivered = 0
    failed = 0

    for r in due:
        current = store.get_reminder(r.id)
        if current is None or current.status != "pending":
            logger.debug("reminder #%d skipped (status=%s)", r.id, None if current is None else current.status)
            continue
        due_dt = _parse_due_at(current.due_at)
        late_note = _late_notice(settings, due_dt, now)
        ok, err, transient = _deliver_attempt(settings, current, dry_run=dry_run, late_note=late_note)
        if ok:
            if not dry_run:
                store.mark_reminder_done(current.id, now_iso)
            delivered += 1
            logger.info("reminder #%d delivered (%s)", current.id, current.channel)
            continue

        failed += 1
        safe_err = redact_text(err)
        if not dry_run:
            if transient and due_dt is not None and now - due_dt > _MAX_TRANSIENT_AGE:
                store.mark_reminder_failed(current.id, safe_err, 3)
                logger.error(
                    "reminder #%d gave up after 24h of transient failures: %s",
                    current.id,
                    safe_err,
                )
                continue
            next_retry = current.retry_count if transient else current.retry_count + 1
            store.mark_reminder_failed(current.id, safe_err, next_retry)
        logger.warning("reminder #%d failed: %s", current.id, safe_err)

    return delivered, failed


def run_tick(*, dry_run: bool = False) -> tuple[int, int]:
    """Run one scheduler tick. Returns (delivered, failed).

    Also checks and sends daily briefings if enabled and due.
    """
    settings = load_settings()
    store = PersonalToolsStore(settings)
    delivered, failed = _deliver_due(settings, store, dry_run)

    # P3.5 Daily Briefing: check and send if enabled and due
    briefing_sent = 0
    if not dry_run:
        try:
            from personal_tools.briefing import briefing_check_and_send
            briefing_sent = briefing_check_and_send(settings)
            if briefing_sent > 0:
                logger.info("Sent %d daily briefing(s)", briefing_sent)
        except Exception as exc:
            logger.error("Briefing check failed: %s", exc)

    # Proactive Topic Watch: check and send if due
    try:
        from personal_tools.topic_watch import check_topic_watches_and_send
        watches_sent = check_topic_watches_and_send(settings, dry_run=dry_run)
        if watches_sent > 0:
            logger.info("Sent %d topic watch notification(s)", watches_sent)
    except Exception as exc:
        logger.error("Topic watch check failed: %s", exc)

    # Always-On Teammate & Proactive Sentry: run patrol if due
    try:
        from personal_tools.sentry import run_sentry_patrol, deliver_sentry_alerts
        alerts, _ = run_sentry_patrol(settings, check_due=True, dry_run=dry_run)
        if alerts:
            sent = deliver_sentry_alerts(settings, alerts, dry_run=dry_run)
            if sent > 0:
                logger.info("Sent %d proactive sentry alert(s)", sent)
    except Exception as exc:
        logger.error("Sentry patrol failed: %s", exc)

    return delivered, failed


def main() -> int:
    parser = argparse.ArgumentParser(description="Conveyor reminder scheduler tick")
    parser.add_argument("--dry-run", action="store_true", help="Log actions without sending or writing DB")
    parser.add_argument("--verbose", action="store_true", help="Debug logging")
    args = parser.parse_args()

    configure_logging(
        service_name="scheduler_tick",
        level=logging.DEBUG if args.verbose else logging.INFO,
        fmt="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    delivered, failed = run_tick(dry_run=args.dry_run)
    logger.info("tick complete: %d delivered, %d failed", delivered, failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
