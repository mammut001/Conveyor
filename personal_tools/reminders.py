"""personal_tools/reminders.py — local reminder tool implementations."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from conveyor.core.config import Settings
from conveyor.core.redaction import redact_text
from personal_tools.base import ToolResult
from personal_tools.reminder_parse import REMIND_USAGE, parse_reminder_text
from personal_tools.store import PersonalToolsStore


_WEEKDAYS = "一二三四五六日"


def _format_due(value, tz_name: str | None, *, now: datetime | None = None) -> str:
    """「11月23日 周一 10:00」 in the owner's timezone (year added when not this year)."""
    try:
        due = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:
        tz = timezone.utc
    local = due.astimezone(tz)
    current = (now or datetime.now(timezone.utc)).astimezone(tz)
    year = f"{local.year}年" if local.year != current.year else ""
    return f"{year}{local.month}月{local.day}日 周{_WEEKDAYS[local.weekday()]} {local:%H:%M}"


def _format_reminder(row, tz_name: str | None = None) -> str:
    flag = {"pending": "⏳ 待提醒", "cancelled": "❌ 已取消", "done": "✅ 已提醒"}.get(row.status, f"? {row.status}")
    delivery = ""
    if row.channel and row.chat_id:
        delivery = f" → {row.channel}"
    preview = row.text.replace("\n", " ")
    if len(preview) > 100:
        preview = preview[:97] + "..."
    return f"{flag} #{row.id} · {_format_due(row.due_at, tz_name)} · {preview}{delivery}"


async def reminders_create(
    settings: Settings,
    arg: str,
    *,
    operator_id: str,
    channel: str = "",
    chat_id: str = "",
) -> ToolResult:
    parsed = parse_reminder_text(arg, tz_name=settings.user_timezone)
    if parsed is None:
        return ToolResult(False, REMIND_USAGE)
    body, due_at = parsed
    if not body:
        return ToolResult(False, REMIND_USAGE)
    # A time already in the past (a typo'd year, "in 0m") used to be stored and
    # fire on the next tick as if it were due now.
    if due_at <= datetime.now(timezone.utc):
        return ToolResult(False, f"提醒时间 {_format_due(due_at, settings.user_timezone)} 已经过去，请给一个将来的时间。\n\n{REMIND_USAGE}")
    store = PersonalToolsStore(settings)
    row = store.create_reminder(operator_id, body, due_at, channel=channel, chat_id=chat_id)
    dest = f" → {channel}" if channel else ""
    return ToolResult(True, f"提醒已创建 #{row.id} · {_format_due(row.due_at, settings.user_timezone)} · {body}{dest}")


async def reminders_list(settings: Settings, arg: str, *, operator_id: str, **_kw) -> ToolResult:
    limit = 20
    raw = (arg or "").strip()
    if raw:
        try:
            limit = max(1, min(50, int(raw)))
        except ValueError:
            return ToolResult(False, "用法: /reminders [条数]")
    store = PersonalToolsStore(settings)
    rows = store.list_reminders(operator_id, limit=limit)
    if not rows:
        return ToolResult(True, "没有提醒。用 /remind 创建。")
    # The chat reads this text too: without the state in words it told the owner
    # that cancelled reminders were overdue and never sent.
    waiting = [r for r in rows if r.status == "pending"]
    ended = [r for r in rows if r.status != "pending"]
    lines = [f"待提醒 ({len(waiting)}):" if waiting else "现在没有待提醒的提醒。"]
    lines += [_format_reminder(r, settings.user_timezone) for r in waiting]
    if ended:
        lines += ["", f"已结束，不会再提醒 ({len(ended)}):"]
        lines += [_format_reminder(r, settings.user_timezone) for r in ended]
    return ToolResult(True, "\n".join(lines))


WEB_OPERATOR_ID = "web-console"


def reminder_owner(settings: Settings, operator_id: str) -> str:
    """The Telegram owner whose reminders this operator id acts on ("" if unset)."""
    if operator_id == WEB_OPERATOR_ID:
        owner = getattr(settings, "telegram_allowed_user_id", None)
        return str(owner) if owner else ""
    return operator_id


def cancel_summary(settings: Settings, operator_id: str, arg: str) -> str | None:
    """Card line 「取消提醒 #7 · 时间 · 内容」 for a pending reminder id, or None."""
    try:
        row = PersonalToolsStore(settings).get_reminder(int(arg))
    except ValueError:
        return None
    owner = reminder_owner(settings, operator_id)
    if row is None or not owner or row.operator_id != owner:
        return None
    preview = redact_text(row.text.replace("\n", " "))
    if len(preview) > 40:
        preview = preview[:39] + "…"
    return f"取消提醒 #{row.id} · {_format_due(row.due_at, settings.user_timezone)} · {preview}"


async def reminders_cancel(settings: Settings, arg: str, *, operator_id: str, **_kw) -> ToolResult:
    raw = (arg or "").strip()
    if not raw:
        return ToolResult(False, "用法: reminders.cancel <id>")
    try:
        reminder_id = int(raw)
    except ValueError:
        return ToolResult(False, f"无效提醒 id: {raw!r}")
    owner = reminder_owner(settings, operator_id)
    if not owner:
        return ToolResult(False, "没有配置 TELEGRAM_ALLOWED_USER_ID，无法取消提醒。")
    store = PersonalToolsStore(settings)
    if store.cancel_reminder(owner, reminder_id):
        return ToolResult(True, f"已取消提醒 #{reminder_id}")
    return ToolResult(False, f"提醒 #{reminder_id} 不存在或已取消。")


async def reminders_due(settings: Settings, arg: str, *, operator_id: str, **_kw) -> ToolResult:
    _ = arg
    store = PersonalToolsStore(settings)
    rows = store.list_due_reminders(operator_id)
    if not rows:
        return ToolResult(True, "当前没有到期的待办提醒。")
    lines = [f"到期提醒 ({len(rows)}):", *(_format_reminder(r, settings.user_timezone) for r in rows)]
    return ToolResult(True, "\n".join(lines))
