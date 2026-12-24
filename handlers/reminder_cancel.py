"""handlers/reminder_cancel.py — 「取消提醒 7」 and 「房租那个取消掉」 open the cancel card.

Cancelling always goes through the confirmation card (reminders.cancel is a
WRITE tool). Only the owner's pending reminders are matched. A text match is
used only when exactly one reminder fits; there is never a "latest" fallback.
"""
from __future__ import annotations

import re
import unicodedata

from conveyor.core.config import Settings
from personal_tools.reminders import _format_due, reminder_owner
from personal_tools.store import PersonalToolsStore

NO_OWNER_REPLY = "没有配置 TELEGRAM_ALLOWED_USER_ID，无法管理提醒。"

_VERB = "取消|删除|删掉|去掉|撤销"
_NUMBERED = (
    re.compile(rf"(?:帮我)?(?:把)?提醒\s*#?(?P<id>\d{{1,9}})\s*(?:{_VERB})掉?"),
    re.compile(rf"(?:{_VERB})提醒\s*#?(?P<id>\d{{1,9}})"),
    re.compile(rf"(?:{_VERB})\s*#?(?P<id>\d{{1,9}})\s*号提醒"),
    re.compile(r"(?:cancel|delete|remove) reminder\s*#?(?P<id>\d{1,9})", re.IGNORECASE),
)
_TEXT = (
    re.compile(r"把?(?P<x>.{2,20}?)(?:那个|那条|这个|这条)?的?提醒(?:那个|那条)?取消掉?"),
    re.compile(r"把?(?P<x>.{2,20}?)(?:那个|那条)取消掉?"),
    re.compile(r"取消(?P<x>.{2,20}?)(?:的提醒|那个|那条)"),
)
# Negations, questions and other times: never a plain request to cancel now.
_REJECT = (
    "不要", "别", "不用", "不能", "如果", "要是", "怎么", "如何", "为什么",
    "刚才", "昨天", "之前", "已经", "所有", "全部",
)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip().rstrip("。.!！").strip()


def resolve(settings: Settings, operator_id: str, text: str) -> tuple[int | None, str | None]:
    """Return (reminder_id, None) to open the card, (None, reply) to answer, or (None, None) to pass."""
    t = _normalize(text)
    if not t or "\n" in t or "\r" in t or len(t) > 40:
        return None, None
    if any(word in t for word in _REJECT):
        return None, None
    owner = reminder_owner(settings, operator_id)
    store = PersonalToolsStore(settings)

    for pattern in _NUMBERED:
        m = pattern.fullmatch(t)
        if m is None:
            continue
        if not owner:
            return None, NO_OWNER_REPLY
        reminder_id = int(m.group("id"))
        row = store.get_reminder(reminder_id)
        if row is None or row.operator_id != owner or row.status != "pending":
            return None, f"提醒 #{reminder_id} 不存在或已取消。"
        return reminder_id, None

    for pattern in _TEXT:
        m = pattern.fullmatch(t)
        if m is None:
            continue
        if not owner:
            return None, NO_OWNER_REPLY
        needle = m.group("x").strip()
        matches = [r for r in store.list_reminders(owner, limit=200, status="pending") if needle in r.text]
        if len(matches) == 1:
            return matches[0].id, None
        if not matches or "提醒" not in t:
            return None, None
        lines = [f"「{needle}」对应 {len(matches)} 条待办提醒，请选一条发送对应的命令："]
        for r in matches:
            preview = r.text.replace("\n", " ")
            if len(preview) > 40:
                preview = preview[:39] + "…"
            lines.append(f"#{r.id} · {_format_due(r.due_at, settings.user_timezone)} · {preview}：发送「取消提醒 {r.id}」")
        return None, "\n".join(lines)
    return None, None
