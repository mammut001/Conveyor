"""handlers/tools/confirm_request.py — request, audit, and relay a tool confirmation."""
from __future__ import annotations

import logging

from channel.types import InboundMessage, OutboundPort
from conveyor.core.config import Settings
from conveyor.core.tool_audit import audit_tool_event
from conveyor.core.tool_confirm import (
    create_pending,
    get_pending_for_context,
    pop_pending,
    PendingToolAction,
)
from conveyor.core.tool_registry import get_tool
from handlers.tools.tool_policy import _danger_label, _memory_blocked

logger = logging.getLogger("handlers.tools.runner")

CALLBACK_CONFIRM_PREFIX = "tool:confirm:"
CALLBACK_CANCEL_PREFIX = "tool:cancel:"


async def _request_confirmation(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
    tool_name: str,
    arg: str,
) -> None:
    if _memory_blocked(settings, msg, tool_name):
        from personal_tools.long_term_memory import GROUP_REFUSAL
        await port.reply(msg, GROUP_REFUSAL)
        return
    if tool_name == "memory.forget" and getattr(settings, "memory_v2_enabled", False):
        from personal_tools.long_term_memory import owner_for_chat
        from personal_tools.memory_v2 import prepare_forget
        try:
            who = owner_for_chat(settings, msg.operator_id, msg.channel, msg.chat_id)
            arg = prepare_forget(settings, who, arg)
        except ValueError as exc:
            await port.reply(msg, str(exc))
            return
    spec = get_tool(tool_name)
    from conveyor.agents import agent_messaging_v2
    from agent_coordination.agent_delegation import spec as delegation_spec
    from conveyor.agents import main_router
    mailbox_spec = (main_router.spec(settings) if tool_name == "main.route_delegate"
                    else delegation_spec(settings) if tool_name == "agent.delegate"
                    else agent_messaging_v2.spec(settings, tool_name))
    if mailbox_spec is not None:
        summary = mailbox_spec.summary
    elif spec is not None:
        summary = spec.summary
    elif tool_name.startswith("mcp."):
        from mcp_client import get_mcp_tool_spec
        mspec = get_mcp_tool_spec(settings, tool_name)
        summary = mspec.summary if mspec else tool_name
    else:
        from personal_tools.registry import get_personal_tool
        pspec = get_personal_tool(tool_name)
        summary = pspec.summary if pspec else tool_name
        if tool_name == "reminders.cancel":
            from personal_tools.reminders import cancel_summary
            summary = cancel_summary(settings, msg.operator_id, arg) or summary
    if tool_name == "browser.browse_site":
        from personal_tools.browser_approval_scope import summary as browser_summary
        try:
            summary = browser_summary(arg)
        except Exception:
            await port.reply(msg, "browser denied: invalid_or_unavailable")
            return
    from conveyor.browser import egress_taint
    if (egress_taint.requires_approval(settings, tool_name, operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)
            and not (getattr(settings, "approval_inbox_enabled", False) or getattr(settings, "draft_cards_enabled", False))):
        await port.reply(msg, "Outbound blocked: private-data session requires Approval Inbox or Draft Cards")
        return
    from conveyor.channels import outbound_draft_cards as cards
    is_outbound_draft = cards.enabled(settings) and cards.is_outbound(settings, tool_name)
    if is_outbound_draft:
        try:
            cards._parse(settings, tool_name, arg)
        except ValueError as exc:
            await port.reply(msg, f"Outbound draft blocked: {exc}")
            return
    if msg.channel == "telegram" and tool_name == "main.route_delegate":
        from agent_coordination import agent_telegram_presentation as tg_pres
        if not tg_pres.validate_route_target(settings, arg):
            await port.reply(msg, "无法转交任务：目标 Agent 不存在或已归档。")
            return
    if tool_name in ("pi.destructive_task", "reminders.cancel"):
        existing = get_pending_for_context(msg.operator_id, msg.chat_id, msg.channel)
        if existing is not None and existing.tool_name == tool_name and existing.arg == arg:
            # Replace instead of leaving a second open pending card for the same confirmation.
            pop_pending(existing.token)
            try:
                from conveyor.channels import approval_relay
                approval_relay.mark_local(settings, existing.token, "cancelled")
            except Exception:
                logger.debug("Failed to cancel replaced approval in relay", exc_info=True)
    pending = create_pending(
        tool_name=tool_name,
        arg=arg,
        operator_id=msg.operator_id,
        chat_id=msg.chat_id,
        channel=msg.channel,
    )
    if is_outbound_draft:
        from conveyor.core.tool_confirm import set_pending_ttl
        set_pending_ttl(pending.token, cards.expiry_seconds(settings))
        try:
            cards.register(settings, pending)
        except Exception:
            pop_pending(pending.token)
            await port.reply(msg, "Unable to save outbound draft; send blocked")
            return
    danger_label = ("external network access" if tool_name in ("browser.read_webpage", "browser.browse_site")
                    else _danger_label(tool_name, settings))
    source = "routine" if msg.chat_id.startswith("routine-") else "chat"
    published_to_relay = False
    try:
        from conveyor.channels import approval_relay
        published_to_relay = approval_relay.publish(
            settings,
            pending,
            summary=summary,
            danger=danger_label,
            source=source,
        )
    except Exception:
        logger.debug("Failed to publish to approval relay", exc_info=True)
    from conveyor.core.web_push import queue_notification
    if not published_to_relay:
        queue_notification(settings, pending.token, "draft" if is_outbound_draft else "approval")
    audit_tool_event(
        settings,
        operator_id=msg.operator_id,
        chat_id=msg.chat_id,
        channel=msg.channel,
        tool_name=tool_name,
        arg=arg,
        danger=danger_label,
        action="requested",
    )
    if msg.channel == "telegram" and tool_name == "main.route_delegate":
        from agent_coordination import agent_telegram_presentation as tg_pres
        text = tg_pres.format_route_confirmation_card(settings, arg)
    else:
        text = (
            f"⚠️ 危险操作需确认\n\n"
            f"工具: {tool_name}\n"
            f"说明: {summary}\n"
            f"风险: {danger_label}\n"
        )
        if is_outbound_draft:
            from conveyor.core.redaction import redact_text
            draft_preview = cards._parse(settings, tool_name, arg)
            for field, value in draft_preview.items():
                text += f"{field}: {redact_text(value)[:500]}\n"
            text += "Edit in Web Approval Inbox, or approve this exact original draft.\n"
        elif arg.strip():
            if tool_name == "service_restart":
                text += f"目标单元: {arg.strip()}\n"
            else:
                text += f"参数: {arg.strip()}\n"
        text += "\n确认执行？"
    if port.supports_inline_buttons:
        buttons = [[
            {"text": "✅ 确认", "callback_data": f"{CALLBACK_CONFIRM_PREFIX}{pending.token}"},
            {"text": "❌ 取消", "callback_data": f"{CALLBACK_CANCEL_PREFIX}{pending.token}"},
        ]]
        await port.reply_with_buttons(msg, text, buttons)
    elif msg.channel == "feishu" and hasattr(port, "send_card"):
        # Feishu confirmation: send a structured card with the
        # existing token. The callback handler feeds the token back
        # into the same confirmation binding, so the existing
        # operator + chat + channel + TTL checks still apply.
        try:
            from channel.feishu_cards import confirm_action_card
            card = confirm_action_card(
                token=pending.token,
                title="危险操作需确认",
                body=text,
                confirm_label="✅ 确认执行",
                cancel_label="❌ 取消",
            )
            await port.send_card(msg, card)
        except Exception:
            logger.debug("Feishu confirm_action_card send failed", exc_info=True)
            text += "\n\n回复「确认执行」执行，或「取消」放弃。"
            await port.reply(msg, text)
    else:
        text += "\n\n回复「确认执行」执行，或「取消」放弃。"
        await port.reply(msg, text)


def _audit_rejected(settings: Settings, action: PendingToolAction, msg: InboundMessage, *, reason: str = "context_mismatch") -> None:
    audit_tool_event(
        settings,
        operator_id=msg.operator_id,
        chat_id=msg.chat_id,
        channel=msg.channel,
        tool_name=action.tool_name,
        arg=action.arg,
        danger=_danger_label(action.tool_name, settings),
        action="rejected",
        error_preview=reason,
    )


async def _relay_gate_verdict(
    settings: Settings,
    action: PendingToolAction,
    msg: InboundMessage,
    port: OutboundPort,
    approve: bool,
) -> tuple[str, str]:
    """First-decision-wins check against the shared approval relay.

    Returns ``("ok", "")`` when the local resolution may proceed. Otherwise
    returns ``(status, reason)`` where ``status`` is ``"unavailable"`` (local
    action stays pending), ``"expired"``, or ``"already_decided"`` (dropped).
    """
    try:
        from conveyor.channels import approval_relay
        verdict = approval_relay.claim_local(settings, action.token, approve)
    except Exception:
        logger.exception("approval relay gate unavailable; blocking local action")
        verdict = "unavailable"
    if verdict == "ok":
        return "ok", ""
    if verdict == "unavailable":
        # Keep the local action pending so a recovered relay can decide it.
        # In particular, never bypass a shared approval DB outage.
        text = "审批状态暂时不可验证，操作已阻止。请稍后重试。"
        await port.reply(msg, text)
        return "unavailable", text
    pop_pending(action.token)
    label = {
        "approved": "已批准",
        "rejected": "已拒绝",
        "expired": "已过期",
        "done": "已执行",
        "failed": "执行失败",
        "cancelled": "已取消",
    }.get(verdict, verdict)
    text = f"该审批已在其他端处理（{label}），本次操作未执行。"
    await port.reply(msg, text)
    return ("expired" if verdict == "expired" else "already_decided"), text


async def _relay_gate(
    settings: Settings,
    action: PendingToolAction,
    msg: InboundMessage,
    port: OutboundPort,
    approve: bool,
) -> bool:
    status, _ = await _relay_gate_verdict(settings, action, msg, port, approve)
    return status == "ok"
