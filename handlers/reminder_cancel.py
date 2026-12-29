"""handlers/reminder_cancel.py — 「取消提醒 7」 and 「房租那个取消掉」 open the cancel card.

Cancelling always goes through the confirmation card (reminders.cancel is a
WRITE tool). Only the owner's pending reminders are matched. A text match is
used only when exactly one reminder fits; there is never a "latest" fallback.
A text form without the word 提醒 counts only when the last turn mentioned it.
Cards exist only in the web console and the owner's Telegram private chat.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from channel.types import InboundMessage
from conveyor.core.config import Settings
from personal_tools.reminders import _format_due, cancel_summary, reminder_owner
from personal_tools.store import PersonalToolsStore

NO_OWNER_REPLY = "没有配置 TELEGRAM_ALLOWED_USER_ID，无法管理提醒。"
GROUP_REPLY = "取消提醒只能在网页对话或 Telegram 私聊里操作，请到那里发送「取消提醒 N」。"
AGENT_REPLY = "这个助手不能取消提醒，请在 Conveyor 主对话里发送「取消提醒 N」。"

# Every numbered and text form below is built from these shared parts.
_EDGE = "「」『』“”\"'`。.!！"
_PREFIX = r"(?:(?:请|麻烦)?帮我|请|麻烦)?\s*"
_END = r"(?:一下|吧|了|掉)?"
_VERB = r"(?:取消|删除|删掉|去掉|撤销)掉?"
_NOUN = "提醒"
_ID = r"(?:第\s*|#\s*)?\d{1,9}\s*(?:号|条)?"
_NEEDLE = r"(?P<x>(?:(?!提醒).){2,20}?)"
_CONNECT = r"(?:那个|那条|这个|这条)?的?"
_NUMBERED = re.compile(
    rf"{_PREFIX}(?:"
    rf"{_VERB}\s*{_NOUN}\s*[:：]?\s*{_ID}"          # 取消提醒 7 / 取消提醒：7
    rf"|{_VERB}\s*{_ID}\s*{_NOUN}"                  # 取消 7 号提醒 / 取消第 7 条提醒
    rf"|把?\s*{_NOUN}\s*[:：]?\s*{_ID}\s*{_VERB}"   # 把提醒 7 取消
    rf"|把?\s*{_ID}\s*{_NOUN}\s*{_VERB}"            # 把 7 号提醒取消掉
    rf"){_END}"
)
_ENGLISH = re.compile(r"(?:cancel|delete|remove) reminder\s*#?\s*\d{1,9}", re.IGNORECASE)
# (pattern, needs_reminder_turn); the flag is set when the sentence has no 提醒.
_TEXT = (
    (re.compile(rf"{_PREFIX}{_VERB}\s*{_NEEDLE}{_CONNECT}{_NOUN}(?:那个|那条)?{_END}"), False),
    (re.compile(rf"{_PREFIX}把?\s*{_NEEDLE}{_CONNECT}{_NOUN}(?:那个|那条)?\s*{_VERB}{_END}"), False),
    (re.compile(rf"{_PREFIX}把?\s*{_NEEDLE}(?:那个|那条)\s*{_VERB}{_END}"), True),
    (re.compile(rf"{_PREFIX}{_VERB}\s*{_NEEDLE}(?:那个|那条){_END}"), True),
)
# Negations, questions and other times: never a plain request to cancel now.
_REJECT = (
    "不要", "别", "不用", "不能", "如果", "要是", "怎么", "如何", "为什么",
    "刚才", "昨天", "之前", "已经", "所有", "全部",
)


def _parse(text: str) -> tuple[str, Any, bool] | None:
    """("id", n, False) for a numbered form, ("text", needle, needs_turn) for a name, or None."""
    t = unicodedata.normalize("NFKC", text or "").strip().strip(_EDGE).strip()
    if not t or "\n" in t or "\r" in t or len(t) > 40:
        return None
    if any(word in t for word in _REJECT):
        return None
    if _NUMBERED.fullmatch(t) or _ENGLISH.fullmatch(t):
        return "id", int(re.search(r"\d+", t).group()), False
    for pattern, needs_turn in _TEXT:
        m = pattern.fullmatch(t)
        if m:
            return "text", m.group("x").strip(), needs_turn
    return None


def _last_turn_mentions_reminder(settings: Settings, msg: InboundMessage) -> bool:
    from conveyor.agents.chat_session import get_recent_turns
    turns = get_recent_turns(settings, msg, n=1)
    return bool(turns) and any(_NOUN in str(turns[-1].get(k) or "") for k in ("user", "assistant"))


def _agent_may_cancel(settings: Settings, msg: InboundMessage) -> bool:
    from conveyor.agents import named_agents
    return named_agents.tool_allowed(settings, msg.channel, msg.chat_id, "reminders.cancel",
                                     operator_id=msg.operator_id)


def resolve(settings: Settings, operator_id: str, text: str,
            msg: InboundMessage | None = None) -> tuple[int | None, str | None]:
    """Return (reminder_id, None) to open the card, (None, reply) to answer, or (None, None) to pass."""
    parsed = _parse(text)
    if parsed is None:
        return None, None
    kind, value, needs_turn = parsed
    if needs_turn and (msg is None or not _last_turn_mentions_reminder(settings, msg)):
        return None, None
    owner = reminder_owner(settings, operator_id)
    if not owner:
        return None, NO_OWNER_REPLY
    if msg is not None and not _agent_may_cancel(settings, msg):
        return None, AGENT_REPLY
    store = PersonalToolsStore(settings)
    if kind == "id":
        row = store.get_reminder(value)
        if row is None or row.operator_id != owner or row.status != "pending":
            return None, f"提醒 #{value} 不存在或已取消。"
        return value, None
    matches = [r for r in store.list_reminders(owner, limit=200, status="pending") if value in r.text]
    if len(matches) == 1:
        return matches[0].id, None
    if not matches:
        return None, None
    lines = [f"「{value}」对应 {len(matches)} 条待办提醒，请选一条发送对应的命令："]
    for r in matches:
        preview = r.text.replace("\n", " ")
        if len(preview) > 40:
            preview = preview[:39] + "…"
        lines.append(f"#{r.id} · {_format_due(r.due_at, settings.user_timezone)} · {preview}：发送「取消提醒 {r.id}」")
    return None, "\n".join(lines)


def _is_owner(settings: Settings, msg: InboundMessage) -> bool:
    expected = getattr(settings, "telegram_allowed_user_id" if msg.channel == "telegram" else "lark_allowed_open_id", "")
    return bool(expected) and str(msg.operator_id) == str(expected)


def _remember(settings: Settings, msg: InboundMessage, text: str, *, user_text: str, kind: str) -> None:
    from conveyor.agents.chat_session import append_turn
    # Web writes its own transcript rows (run_web_chat), so only other channels mirror here.
    append_turn(settings, msg, user_text, text, kind=kind, mirror_transcript=msg.channel != "web")


async def _answer(msg: InboundMessage, port: Any, settings: Settings, text: str, user_text: str) -> None:
    await port.reply(msg, text)
    # Web answers are recorded by run_web_chat's _finish.
    if msg.channel != "web":
        _remember(settings, msg, text, user_text=user_text, kind="chat")


async def _open_card(msg: InboundMessage, port: Any, settings: Settings, runner: Any,
                     reminder_id: int, user_text: str) -> None:
    from conveyor.core.tool_confirm import get_pending_for_context
    from handlers.tools.runner import _invoke_tool
    arg = str(reminder_id)
    await _invoke_tool(msg, port, settings, "reminders.cancel", arg, runner=runner)
    pending = get_pending_for_context(msg.operator_id, msg.chat_id, msg.channel)
    summary = cancel_summary(settings, msg.operator_id, arg)
    if pending is None or pending.tool_name != "reminders.cancel" or pending.arg != arg or summary is None:
        return
    _remember(settings, msg, f"已弹出确认卡：{summary}（还没执行）", user_text=user_text, kind="tool_result")


def remember_confirmed(settings: Settings, msg: InboundMessage, result_text: str) -> None:
    """A Telegram confirm of a cancel card: its result goes to the session context."""
    _remember(settings, msg, result_text, user_text="确认", kind="tool_result")


async def handle_chat(msg: InboundMessage, port: Any, settings: Settings, runner: Any, text: str) -> bool:
    """Answer or open the cancel card for the owner's message. False: the message goes on as before."""
    from handlers import goal_commands
    if msg.channel == "web" or (msg.channel == "telegram" and goal_commands.owner_private(msg, settings)):
        reminder_id, reply = resolve(settings, msg.operator_id, text, msg=msg)
        if reply is not None:
            await _answer(msg, port, settings, reply, text)
            return True
        if reminder_id is not None:
            await _open_card(msg, port, settings, runner, reminder_id, text)
            return True
        return False
    # Feishu, groups and topics have no card: only the numbered form gets a reply.
    parsed = _parse(text)
    if parsed is not None and parsed[0] == "id" and _is_owner(settings, msg):
        await _answer(msg, port, settings, GROUP_REPLY, text)
        return True
    return False
