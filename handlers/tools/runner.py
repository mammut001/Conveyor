"""handlers/tools/runner.py — execute tools with safety policy and hybrid path.

- Safe (READ) tools run immediately.
- WRITE/DESTRUCTIVE tools require explicit confirmation.
- Hybrid path collects facts from multiple tools then passes them to Codex.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging

from channel.types import InboundMessage, OutboundPort
from conveyor.core.action_result import ActionResult, action_ok
from conveyor.core.config import Settings
from handlers.route_result import RouteResult
from handlers.jobs import handle_codex_job
from conveyor.core.tool_audit import audit_tool_event
from conveyor.core.tool_confirm import (
    get_pending,
    is_cancellation_text,
    is_confirmation_text,
    matches_context,
    pop_pending,
    get_pending_for_context,
)
from handlers.tools.diagnose import build_hybrid_prompt, diagnose_tool_items, normalize_diagnose_mode
from conveyor.core.tool_registry import get_tool
from handlers.tools.tool_policy import (
    _requires_confirmation,
    _should_audit_no_confirm,
    _danger_label,
    _memory_blocked,
)
from handlers.tools.confirm_request import (
    CALLBACK_CONFIRM_PREFIX,
    CALLBACK_CANCEL_PREFIX,
    _request_confirmation,
    _audit_rejected,
    _relay_gate,
    _relay_gate_verdict,
)
from runner import CodexRunner, JobMode


@dataclass(frozen=True)
class ConfirmationOutcome:
    """Explicit outcome of execute_confirmed / cancel_pending."""

    status: str
    executed: bool
    result: str = ""

logger = logging.getLogger(__name__)

_HYBRID_DEFAULT_TOOLS = ("load", "ps", "disk", "service_status")


async def run_tool(
    settings: Settings,
    tool_name: str,
    arg: str = "",
    *,
    operator_id: str = "",
    channel: str = "",
    chat_id: str = "",
    port: Any = None,
    msg: Any = None,
    config: Any = None,
    placeholder: str | None = None,
    egress_approved: bool = False,
) -> str:
    from conveyor.agents import agent_context
    from conveyor.agents.agent_security import killed
    if killed(settings) and (tool_name.startswith("agent.")
                     or tool_name == "main.route_delegate"):
        return ActionResult("agent tools disabled by emergency kill switch", ok=False)
    if killed(settings) and agent_context.enabled(settings):
        try:
            ctx = agent_context.for_request(settings, channel, chat_id, operator_id)
            if ctx.agent_id != "default":
                return ActionResult("agent tools disabled by emergency kill switch", ok=False)
        except agent_context.AgentContextDenied:
            return ActionResult("agent tool denied", ok=False)
    if agent_context.enabled(settings) and not (operator_id or channel or chat_id):
        bound = agent_context.current()
        if bound is not None:
            # Match a validated request binding, never invent a default agent.
            channel, operator_id = bound.origin_channel, bound.operator_identity
            chat_id = agent_context._chat_id(bound)
    from conveyor.agents import named_agents
    if not named_agents.tool_allowed(settings, channel, chat_id, tool_name,
                                     operator_id=operator_id):
        return ActionResult("agent tool denied", ok=False)
    from conveyor.browser import egress_taint
    if egress_taint.requires_approval(settings, tool_name, operator_id=operator_id, channel=channel, chat_id=chat_id) and not egress_approved:
        return ActionResult("Outbound blocked: private data was read; approval required", ok=False)
    egress_taint.mark_read(settings, tool_name, operator_id=operator_id, channel=channel, chat_id=chat_id)
    from conveyor.agents import agent_messaging_v2
    from agent_coordination import agent_delegation
    if agent_delegation.enabled(settings) and tool_name == "agent.delegate":
        return agent_delegation.enqueue(settings, arg, operator_id=operator_id,
                                        channel=channel, chat_id=chat_id, approved=egress_approved)
    if agent_messaging_v2.enabled(settings) and tool_name in ("agent.message", "agent.inbox", "agent.reply"):
        return agent_messaging_v2.run(settings, tool_name, arg, operator_id=operator_id,
                                      channel=channel, chat_id=chat_id, approved=egress_approved)
    if tool_name == "agent.message":
        return named_agents.send_message(settings, arg, channel=channel,
                                         chat_id=chat_id, operator_id=operator_id)
    if tool_name == "agents.parallel":
        from handlers.subagents import execute_parallel_subagents
        return await execute_parallel_subagents(
            settings,
            arg,
            operator_id=operator_id,
            channel=channel,
            chat_id=chat_id,
            port=port,
            msg=msg,
            config=config,
            placeholder=placeholder,
        )
    if tool_name.startswith("mcp."):
        from mcp_client import run_mcp_tool
        return await run_mcp_tool(
            settings,
            tool_name,
            arg,
            operator_id=operator_id,
            channel=channel,
            chat_id=chat_id,
        )
    from personal_tools.registry import execute_personal_tool, get_personal_tool

    if get_personal_tool(tool_name) is not None:
        return await execute_personal_tool(
            settings,
            tool_name,
            arg,
            operator_id=operator_id,
            channel=channel,
            chat_id=chat_id,
        )
    spec = get_tool(tool_name)
    if spec is None:
        return ActionResult(f"未知工具: {tool_name}", ok=False)
    try:
        if tool_name == "computer.task" and channel and chat_id:
            # The conversation decides which desktop the task runs on (an
            # agent's own, or the host's), so the task must know it.
            from handlers.tools.executors import exec_computer_task_for_chat
            return await exec_computer_task_for_chat(
                settings, arg, operator_id=operator_id, chat_id=chat_id, channel=channel,
            )
        if tool_name == "pi.destructive_task":
            from handlers.tools.executors import exec_pi_destructive_task
            return await exec_pi_destructive_task(
                settings, arg, operator_id=operator_id, chat_id=chat_id, channel=channel,
            )
        return await spec.executor(settings, arg)
    except Exception as exc:
        logger.exception("Tool %s failed", tool_name)
        return ActionResult(f"工具 {tool_name} 执行失败: {type(exc).__name__}", ok=False)


async def run_tools(settings: Settings, tool_names: tuple[str, ...], arg: str = "",
                    *, operator_id: str = "", channel: str = "",
                    chat_id: str = "") -> str:
    parts: list[str] = []
    for name in tool_names:
        result = await run_tool(settings, name, arg,
                                operator_id=operator_id, channel=channel, chat_id=chat_id)
        parts.append(f"## tool:{name}\n{result}")
    return "\n\n".join(parts)


async def run_tools_collected(
    settings: Settings,
    items: tuple[tuple[str, str], ...],
    *, operator_id: str = "", channel: str = "", chat_id: str = "",
) -> str:
    parts: list[str] = []
    for name, arg in items:
        result = await run_tool(settings, name, arg,
                                operator_id=operator_id, channel=channel, chat_id=chat_id)
        parts.append(f"## tool:{name}\n{result}")
    return "\n\n".join(parts)


async def _tainted_network_guard(msg, port, settings, items):
    """Check multi-tool routes before any network-reaching READ is executed."""
    from conveyor.browser import egress_taint
    for name, arg in items:
        if egress_taint.requires_approval(
                settings, name, operator_id=msg.operator_id,
                channel=msg.channel, chat_id=msg.chat_id):
            await _request_confirmation(msg, port, settings, name, arg)
            return True
    return False


async def handle_route(
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    settings: Settings,
    route: RouteResult,
) -> None:
    """Execute deterministic tool(s) from a route result."""
    if route.tool_items:
        if await _tainted_network_guard(msg, port, settings, route.tool_items):
            return
        combined = await run_tools_collected(settings, route.tool_items,
            operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)
        await port.reply(msg, combined)
        return
    if not route.tools:
        await port.reply(msg, "没有匹配的工具。")
        return
    if len(route.tools) == 1:
        await _invoke_tool(msg, port, settings, route.tools[0], route.arg, runner=runner)
        return
    if await _tainted_network_guard(msg, port, settings,
                                     ((name, route.arg) for name in route.tools)):
        return
    combined = await run_tools(settings, route.tools, route.arg,
        operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)
    await port.reply(msg, combined)


async def handle_hybrid(
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    settings: Settings,
    route: RouteResult,
) -> None:
    """Collect deterministic facts, then ask Codex to analyze."""
    candidates = (route.tool_items if route.tool_items else
                  tuple((n, route.arg) for n in (
                      route.tools or _HYBRID_DEFAULT_TOOLS)))
    if await _tainted_network_guard(msg, port, settings, candidates):
        return
    if route.tool_items:
        facts = await run_tools_collected(settings, route.tool_items,
            operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)
    elif route.tools:
        facts = await run_tools(settings, route.tools, route.arg,
            operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)
    else:
        facts = await run_tools(settings, _HYBRID_DEFAULT_TOOLS, route.arg,
            operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)
    question = route.question or msg.text.strip()
    prompt = build_hybrid_prompt(question, facts)
    await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt)


async def handle_hybrid_project(
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    settings: Settings,
    tool_name: str,
    arg: str,
) -> None:
    """Run a project analysis tool that returns [HYBRID_PROMPT], then send to Codex."""
    if await _tainted_network_guard(msg, port, settings, ((tool_name, arg),)):
        return
    result = await run_tool(settings, tool_name, arg,
        operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)
    if result.startswith("[HYBRID_PROMPT]"):
        prompt = result[len("[HYBRID_PROMPT]"):]
        await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt)
    else:
        await port.reply(msg, result)


async def handle_diagnose_command(
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    settings: Settings,
    arg: str,
) -> None:
    mode = normalize_diagnose_mode(arg)
    if not mode:
        await port.reply(
            msg,
            "用法: /diagnose [server|bot|logs|quick]\n"
            "默认 server。示例: /diagnose server",
        )
        return
    tool_items = diagnose_tool_items(mode)
    question = f"/diagnose {mode} — 请分析 bot 主机状态并给出诊断建议"
    route = RouteResult(
        kind="hybrid",
        tool_items=tool_items,
        question=question,
    )
    await handle_hybrid(msg, port, runner, settings, route)


async def _invoke_tool(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
    tool_name: str,
    arg: str,
    *,
    runner: CodexRunner | None = None,
) -> None:
    from personal_tools.registry import get_personal_tool

    spec = get_tool(tool_name)
    from conveyor.agents import agent_messaging_v2
    extra = agent_messaging_v2.spec(settings, tool_name)
    if tool_name == "main.route_delegate":
        from conveyor.agents import main_router
        extra = main_router.spec(settings)
    if tool_name == "agent.delegate":
        from agent_coordination.agent_delegation import spec as delegation_spec
        extra = delegation_spec(settings)
    if spec is None and get_personal_tool(tool_name) is None and extra is None and not tool_name.startswith("mcp."):
        await port.reply(msg, f"未知工具: {tool_name}")
        return
    from conveyor.agents import agent_context
    if agent_context.enabled(settings) and not agent_context.allowed(
            settings, tool_name, channel=msg.channel, chat_id=msg.chat_id,
            operator_id=msg.operator_id):
        await port.reply(msg, "agent tool denied")
        return
    if _memory_blocked(settings, msg, tool_name):
        from personal_tools.long_term_memory import GROUP_REFUSAL
        await port.reply(msg, GROUP_REFUSAL)
        return
    if tool_name in ("browser.read_webpage", "browser.browse_site"):
        if tool_name == "browser.browse_site":
            from personal_tools.browser_interact import approval_required
        else:
            from personal_tools.browser_read import approval_required
        try:
            needs_approval = approval_required(settings, arg, msg.operator_id)
        except Exception:
            await port.reply(msg, "browser denied: invalid_or_unavailable")
            return
        if needs_approval:
            await _request_confirmation(msg, port, settings, tool_name, arg)
            return
    from conveyor.browser import egress_taint
    if (_requires_confirmation(tool_name, settings) or
            egress_taint.requires_approval(settings, tool_name, operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id)):
        await _request_confirmation(msg, port, settings, tool_name, arg)
        return
    if tool_name == "desktop.observe.request":
        from handlers.tools.observe_tools import exec_desktop_observe_request
        result = await exec_desktop_observe_request(
            settings, msg, arg or msg.text.strip(),
            port=port,
        )
    elif tool_name == "desktop.observe.status":
        from handlers.tools.observe_tools import exec_desktop_observe_status
        result = await exec_desktop_observe_status(settings, arg)
    elif tool_name == "desktop.observe.cancel":
        from handlers.tools.observe_tools import exec_desktop_observe_cancel
        result = await exec_desktop_observe_cancel(settings, arg)
    elif tool_name == "desktop.upload.request":
        from handlers.tools.observe_tools import exec_desktop_upload_request
        result = await exec_desktop_upload_request(settings, msg, arg)
    elif tool_name == "desktop.upload.status":
        from handlers.tools.observe_tools import exec_desktop_upload_status
        result = await exec_desktop_upload_status(settings, arg, port=port, msg=msg)
    elif tool_name == "desktop.upload.resend":
        from handlers.tools.observe_tools import exec_desktop_upload_resend
        result = await exec_desktop_upload_resend(settings, arg, port=port, msg=msg)
    elif tool_name == "desktop.upload.cancel":
        from handlers.tools.observe_tools import exec_desktop_upload_cancel
        result = await exec_desktop_upload_cancel(settings, arg)
    elif tool_name == "desktop.upload.cleanup":
        from handlers.tools.observe_tools import exec_desktop_upload_cleanup
        result = await exec_desktop_upload_cleanup(settings, arg)
    else:
        result = await run_tool(
            settings, tool_name, arg,
            operator_id=msg.operator_id,
            channel=msg.channel,
            chat_id=msg.chat_id,
        )
    if _should_audit_no_confirm(tool_name):
        audit_tool_event(
            settings,
            operator_id=msg.operator_id,
            chat_id=msg.chat_id,
            channel=msg.channel,
            tool_name=tool_name,
            arg=arg,
            danger=_danger_label(tool_name),
            action="executed",
            result_preview=result,
        )
    # If tool returns [HYBRID_PROMPT], send to Codex synthesis instead of replying raw.
    if result.startswith("[HYBRID_PROMPT]") and runner is not None:
        prompt = result[len("[HYBRID_PROMPT]"):]
        await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt)
        return
    if msg.channel == "feishu" and hasattr(port, "send_card"):
        try:
            if tool_name == "desktop.observe.request":
                from channel.feishu_cards import desktop_observe_request_card
                await port.send_card(msg, desktop_observe_request_card(result))
            elif tool_name in (
                "desktop.observe.status",
                "desktop.screenshot.status",
            ):
                from channel.feishu_cards import desktop_observe_status_card
                await port.send_card(msg, desktop_observe_status_card(result))
            elif tool_name == "desktop.upload.request":
                from channel.feishu_cards import desktop_upload_request_card
                await port.send_card(msg, desktop_upload_request_card(result))
            elif tool_name == "desktop.upload.status":
                from channel.feishu_cards import desktop_upload_status_card
                await port.send_card(msg, desktop_upload_status_card(result))
        except Exception:
            pass
    await port.reply(msg, result)


async def execute_confirmed_result(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
    token: str,
) -> ConfirmationOutcome:
    """Run a previously confirmed dangerous tool and report whether it executed."""
    action = get_pending(token)
    if action is None:
        text = "确认已过期或无效，请重新发起。"
        await port.reply(msg, text)
        return ConfirmationOutcome("expired", executed=False, result=text)
    if not matches_context(action, msg.operator_id, msg.chat_id, msg.channel):
        _audit_rejected(settings, action, msg)
        await port.reply(msg, "Unauthorized.")
        return ConfirmationOutcome("unauthorized", executed=False, result="Unauthorized.")
    # Re-check at confirmation time, including browser tools that bypass
    # run_tool() below. Permissions may have changed since preview/approval.
    from conveyor.agents import named_agents
    if not named_agents.tool_allowed(settings, action.channel, action.chat_id,
                                     action.tool_name, operator_id=action.operator_id):
        pop_pending(token)
        _audit_rejected(settings, action, msg, reason="agent_allowlist_denied")
        try:
            from conveyor.channels import approval_relay
            approval_relay.mark_local(settings, token, "cancelled")
        except Exception:
            pass
        await port.reply(msg, "agent tool denied")
        return ConfirmationOutcome("accepted", executed=False, result="agent tool denied")
    if action.tool_name.startswith("browser."):
        from conveyor.browser.browser_g3_kill import refusal
        reason = refusal(settings, action.tool_name)
        if reason:
            await port.reply(msg, reason)
            return ConfirmationOutcome("kill_switch_on", executed=False, result=reason)
    if action.tool_name == "pi.destructive_task":
        # Checked before the relay claim and the pop: a busy lane leaves the approval pending.
        from handlers.tools.executors import PI_LANE_BUSY_TEXT, pi_lane_busy
        if pi_lane_busy(settings):
            await port.reply(msg, PI_LANE_BUSY_TEXT)
            return ConfirmationOutcome("lane_busy", executed=False, result=PI_LANE_BUSY_TEXT)
    from conveyor.channels import outbound_draft_cards as cards
    if cards.is_draft_token(settings, token):
        outcome = await cards.approve_original(settings, token)
        pop_pending(token)
        await port.reply(msg, outcome['result'])
        return ConfirmationOutcome(
            "accepted",
            executed=(outcome.get("status") == "sent"),
            result=outcome["result"],
        )
    if cards.enabled(settings) and cards.is_outbound(settings, action.tool_name):
        text = 'Outbound draft unavailable; send blocked'
        await port.reply(msg, text)
        return ConfirmationOutcome("unavailable", executed=False, result=text)
    gate_status, gate_text = await _relay_gate_verdict(settings, action, msg, port, approve=True)
    if gate_status != "ok":
        return ConfirmationOutcome(gate_status, executed=False, result=gate_text)
    action = pop_pending(token)
    if action is None:
        text = "确认已过期或无效，请重新发起。"
        await port.reply(msg, text)
        return ConfirmationOutcome("expired", executed=False, result=text)
    audit_tool_event(
        settings,
        operator_id=action.operator_id,
        chat_id=action.chat_id,
        channel=action.channel,
        tool_name=action.tool_name,
        arg=action.arg,
        danger=_danger_label(action.tool_name, settings),
        action="confirmed",
    )
    try:
        if action.tool_name == "browser.g3_dispatch":
            from personal_tools.browser_submit import approve_and_submit
            result = await approve_and_submit(settings, action.arg,
                                              operator_id=action.operator_id)
        elif action.tool_name == "browser.browse_site":
            from personal_tools.browser_interact import approve_and_browse
            result = await approve_and_browse(settings, action.arg,
                                              operator_id=action.operator_id)
        elif action.tool_name == "browser.read_webpage":
            from personal_tools.browser_read import approve_and_read
            result = await approve_and_read(settings, action.arg,
                                            operator_id=action.operator_id)
        elif action.tool_name == "main.route_delegate":
            from conveyor.agents import main_router
            result = main_router.confirm(settings, action, token)
        else:
            from conveyor.agents import agent_messaging_v2
            from agent_coordination import agent_delegation
            approved_arg = (agent_delegation.approval_arg(action.arg, token)
                            if action.tool_name == "agent.delegate" and agent_delegation.enabled(settings)
                            else agent_messaging_v2.approval_arg(action.tool_name, action.arg, token)
                            if agent_messaging_v2.enabled(settings) else action.arg)
            from contextlib import nullcontext
            scope = (agent_delegation.approved_token(token)
                     if action.tool_name == "agent.delegate" and agent_delegation.enabled(settings)
                     else nullcontext())
            with scope:
                result = await run_tool(
                    settings,
                    action.tool_name,
                    approved_arg,
                    operator_id=action.operator_id,
                    channel=action.channel,
                    chat_id=action.chat_id,
                    egress_approved=True,
                )
    except Exception as exc:
        audit_tool_event(
            settings,
            operator_id=action.operator_id,
            chat_id=action.chat_id,
            channel=action.channel,
            tool_name=action.tool_name,
            arg=action.arg,
            danger=_danger_label(action.tool_name, settings),
            action="executed",
            error_preview=str(exc),
        )
        try:
            from conveyor.channels import approval_relay
            approval_relay.mark_local(settings, token, "failed", result_preview=str(exc))
        except Exception:
            pass
        text = f"工具 {action.tool_name} 执行失败: {type(exc).__name__}"
        await port.reply(msg, text)
        return ConfirmationOutcome("accepted", executed=False, result=text)
    executed = action_ok(result)
    result_text = str(result)
    audit_tool_event(
        settings,
        operator_id=action.operator_id,
        chat_id=action.chat_id,
        channel=action.channel,
        tool_name=action.tool_name,
        arg=action.arg,
        danger=_danger_label(action.tool_name, settings),
        action="executed",
        result_preview=result_text,
    )
    try:
        from conveyor.channels import approval_relay
        approval_relay.mark_local(settings, token, "done" if executed else "failed", result_preview=result_text)
    except Exception:
        pass
    if msg.channel == "telegram" and action.tool_name == "main.route_delegate":
        from agent_coordination import agent_telegram_presentation as tg_pres
        ack_text, buttons = tg_pres.format_queue_ack(settings, msg, action, result_text)
        if buttons and getattr(port, "supports_inline_buttons", False):
            await port.reply_with_buttons(msg, ack_text, buttons)
        else:
            await port.reply(msg, ack_text)
    else:
        await port.reply(msg, result_text)
    if msg.channel == "telegram" and action.tool_name == "reminders.cancel":
        from handlers.reminder_cancel import remember_confirmed
        remember_confirmed(settings, msg, result_text)
    # A deletion that did not finish is a failure, not an approval that ran.
    status = "failed" if action.tool_name == "pi.destructive_task" and not executed else "accepted"
    return ConfirmationOutcome(status, executed=executed, result=result_text)


async def execute_confirmed(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
    token: str,
) -> bool:
    """Run a previously confirmed dangerous tool. Returns True if handled."""
    await execute_confirmed_result(msg, port, settings, token)
    return True


async def cancel_pending_result(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
    token: str,
) -> ConfirmationOutcome:
    action = get_pending(token)
    if action is None:
        text = "没有待确认的操作。"
        await port.reply(msg, text)
        return ConfirmationOutcome("expired", executed=False, result=text)
    if not matches_context(action, msg.operator_id, msg.chat_id, msg.channel):
        _audit_rejected(settings, action, msg)
        await port.reply(msg, "Unauthorized.")
        return ConfirmationOutcome("unauthorized", executed=False, result="Unauthorized.")
    from conveyor.channels import outbound_draft_cards as cards
    if cards.is_draft_token(settings, token):
        cards.deny(settings, token)
        pop_pending(token)
        try:
            from conveyor.channels import approval_relay
            approval_relay.mark_local(settings, token, 'cancelled')
        except Exception:
            pass
        text = 'Outbound draft denied'
        await port.reply(msg, text)
        return ConfirmationOutcome("rejected", executed=True, result=text)
    gate_status, gate_text = await _relay_gate_verdict(settings, action, msg, port, approve=False)
    if gate_status != "ok":
        return ConfirmationOutcome(gate_status, executed=False, result=gate_text)
    action = pop_pending(token)
    if action is None:
        text = "没有待确认的操作。"
        await port.reply(msg, text)
        return ConfirmationOutcome("expired", executed=False, result=text)
    audit_tool_event(
        settings,
        operator_id=action.operator_id,
        chat_id=action.chat_id,
        channel=action.channel,
        tool_name=action.tool_name,
        arg=action.arg,
        danger=_danger_label(action.tool_name),
        action="cancelled",
    )
    try:
        from conveyor.channels import approval_relay
        approval_relay.mark_local(settings, token, "cancelled")
    except Exception:
        pass
    label = action.arg.strip() or action.tool_name
    text = f"已取消: {action.tool_name} ({label})"
    await port.reply(msg, text)
    return ConfirmationOutcome("rejected", executed=True, result=text)


async def cancel_pending(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
    token: str,
) -> bool:
    await cancel_pending_result(msg, port, settings, token)
    return True


async def try_resolve_confirmation(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
) -> bool:
    """Text-based YES/NO fallback (Feishu and Telegram). Returns True if consumed."""
    pending = get_pending_for_context(msg.operator_id, msg.chat_id, msg.channel)
    if pending is None:
        return False
    if is_confirmation_text(msg.text):
        # A typed "确认" always meant the newest pending action, even when the
        # owner was answering an earlier card. With several open it is
        # ambiguous: ask for the card's own button instead of guessing.
        from conveyor.core.tool_confirm import count_pending_for_context
        open_count = count_pending_for_context(msg.operator_id, msg.chat_id, msg.channel)
        if open_count > 1:
            await port.reply(msg, f"现在有 {open_count} 个待确认操作，回复「确认」分不清是哪一个，"
                                  "请点对应卡片上的「确认执行」按钮。")
            return True
        return await execute_confirmed(msg, port, settings, pending.token)
    if is_cancellation_text(msg.text):
        return await cancel_pending(msg, port, settings, pending.token)
    return False


def parse_tool_callback(data: str) -> tuple[str, str] | None:
    """Return ('confirm'|'cancel', token) from callback_data."""
    if data.startswith(CALLBACK_CONFIRM_PREFIX):
        return "confirm", data[len(CALLBACK_CONFIRM_PREFIX):]
    if data.startswith(CALLBACK_CANCEL_PREFIX):
        return "cancel", data[len(CALLBACK_CANCEL_PREFIX):]
    return None
