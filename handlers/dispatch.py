"""handlers/dispatch.py — single entry point for any channel.

Both bot.py and feishu_bot.py call dispatch() with the same handler-side
inputs. Telegram-specific UI (inline buttons for /onboard) lives in the
Telegram adapter and is opted-in via port.supports_inline_buttons.
"""
from __future__ import annotations

import logging

from channel.auth import is_allowed
from channel.types import InboundMessage, OutboundPort
from conveyor.core.config import Settings
from handlers.chat import (
    chat_enabled,
    chat_or_agent,
    handle_chat_clear,
    handle_deep,
    is_time_sensitive,
    host_edit_imperative,
    readonly_host_tool,
    routes_to_agent,
    web_evidence,
)
from handlers.commands import parse_command, parse_conversation_control, run_command
from handlers.context import detect_context_intent, handle_context_job, memo_text_with_quote
from handlers.intent import COMPUTER_STOP_TEXTS, RouteResult, desktop_followup_route, route_intent
from handlers.jobs import handle_codex_job
from handlers.memo import detect_memory_intent, handle_memo
from handlers.tools.runner import handle_hybrid, handle_route, try_resolve_confirmation
from conveyor.core.refinement_store import should_route_refinement
from runner import CodexRunner, JobMode

logger = logging.getLogger(__name__)

# Snapshot tools that must not swallow an edit/run/debug imperative.
# "debug the disk usage bug" matches the disk-usage pattern and would
# otherwise return df without starting Codex.
_SNAPSHOT_TOOLS = frozenset({"disk", "service_status"})


def _edit_overrides_snapshot(text: str, route: RouteResult) -> bool:
    if route.kind != "deterministic":
        return False
    tools = frozenset(route.tools or ())
    if not tools or not tools <= _SNAPSHOT_TOOLS:
        return False
    return host_edit_imperative(text)


from conveyor.agents.agent_context import scoped_inbound
from conveyor.agents.agent_conversations import scoped as scoped_conversation
from handlers.agent_emergency_stop import stop_before_identity


@stop_before_identity
@scoped_inbound
@scoped_conversation
async def dispatch(
    msg: InboundMessage,
    port: OutboundPort,
    settings: Settings,
    runner: CodexRunner,
) -> None:
    if not msg.text.strip() and msg.reply_to is None and not msg.attachments:
        return

    if not is_allowed(msg, settings):
        from agent_coordination import agent_channel_routing
        if agent_channel_routing.is_agent_command(settings, msg):
            return  # no Agent existence information leaks to nonowners
        await port.reply(msg, "Unauthorized.")
        return

    # The runtime kill control is a separate, owner-only command. It must
    # remain reachable even if Agent routing/context is disabled by kill.
    from conveyor.agents import agent_security_controls
    if await agent_security_controls.owner_command(settings, msg, port):
        return

    # Only authenticated owner DMs can select an Agent. Never intercept
    # emergency stop or /cancel, which retain their existing dispatch path.
    from agent_coordination import agent_channel_routing
    if await agent_channel_routing.maybe_command(settings, msg, port):
        return
    from conveyor.agents import agent_conversations
    if await agent_conversations.maybe_command(settings, msg, port):
        return
    if agent_channel_routing.authorized(settings, msg):
        agent_conversations.ensure_entry(settings, msg)
    port = agent_channel_routing.label_port(settings, msg, port)

    # Commands in a conversation act on that conversation's lane: /status,
    # /cancel, /diff and /apply in an agent's chat mean that agent's jobs.
    from conveyor.agents.agent_lanes import runner_for_chat
    runner = runner_for_chat(runner, settings, msg.channel, msg.chat_id)

    if await try_resolve_confirmation(msg, port, settings):
        return

    parsed = parse_command(msg.text)
    if parsed is None and msg.reply_to is None and not msg.attachments:
        parsed = parse_conversation_control(msg.text)
    if parsed is None and not msg.attachments:
        from handlers.reminder_cancel import handle_chat as handle_reminder_cancel
        if await handle_reminder_cancel(msg, port, settings, runner, msg.text):
            return
    if parsed is None:
        # Owner-only phone (Telegram/Feishu) chat intents, run exactly like the web
        # 对话 (patterns → decider → cards). No-op for groups and non-owners, so it
        # only intercepts when the owner drives Conveyor from a private chat.
        from handlers import chat_intents_phone
        if await chat_intents_phone.maybe_handle(msg, port, settings, msg.text):
            return
    if parsed is not None:
        cmd_name, arg = parsed
        if cmd_name == "memo":
            if not arg:
                await port.reply(msg, "用法：/memo <内容>")
                return
            await handle_memo(msg, port, runner, text=f"记 {arg}")
            return
        if cmd_name == "deep":
            await handle_deep(msg, port, runner, settings=settings)
            return
        if cmd_name == "chat_clear":
            from conveyor.agents import subagents
            if subagents.enabled(settings):
                subagents.cancel_parent(settings, operator_id=msg.operator_id,
                                        channel=msg.channel, chat_id=msg.chat_id)
            await handle_chat_clear(msg, port, settings)
            return
        if cmd_name in ("run", "fix"):
            if not arg:
                await port.reply(msg, f"用法：/{cmd_name} <prompt>")
                return
            mode = JobMode.FIX if cmd_name == "fix" else JobMode.RUN
            if getattr(runner, "name", "") == "pi":
                # Pi has no sandbox: /run and /fix go through the same
                # destructive-request approval as plain messages.
                from handlers.chat import destructive_approval_or_reply
                approval_arg, reply_text = destructive_approval_or_reply(msg, arg)
                if reply_text is not None:
                    await port.reply(msg, reply_text)
                    return
                if approval_arg is not None:
                    from handlers.tools.runner import _request_confirmation
                    await _request_confirmation(msg, port, settings, "pi.destructive_task", approval_arg)
                    return
            if msg.reply_to is not None or msg.attachments:
                await handle_context_job(
                    msg, port, settings, runner, question=arg, mode=mode,
                )
                return
            await handle_codex_job(msg, port, runner, mode=mode, prompt=arg)
            return
        if cmd_name == "cancel":
            from agent_coordination.agent_delegation_worker import cancel_all
            cancel_all(settings)
            from conveyor.agents import subagents
            if subagents.enabled(settings):
                subagents.cancel_parent(settings, operator_id=msg.operator_id,
                                        channel=msg.channel, chat_id=msg.chat_id)
        handled = await run_command(cmd_name, msg, port, runner, settings, arg)
        if handled:
            return
        await port.reply(msg, f"未知命令 /{cmd_name}。发送 /help 查看。")
        return

    text_clean = msg.text.strip().lower()
    if text_clean in COMPUTER_STOP_TEXTS:
        from handlers.tools.runner import run_tool
        from conveyor.agents import agent_context
        scope = (dict(operator_id=msg.operator_id, channel=msg.channel,
                      chat_id=msg.chat_id) if agent_context.enabled(settings) else {})
        text = await run_tool(settings, "computer.stop", "", **scope)
        await port.reply(msg, text)
        return

    if msg.attachments:
        if getattr(runner, "name", "") == "pi":
            # Same approval as a plain message; the caption is the request.
            from handlers.chat import destructive_approval_or_reply
            approval_arg, reply_text = destructive_approval_or_reply(msg, msg.text)
            if reply_text is not None:
                await port.reply(msg, reply_text)
                return
            if approval_arg is not None:
                from handlers.tools.runner import _request_confirmation
                await _request_confirmation(msg, port, settings, "pi.destructive_task", approval_arg)
                return
        await handle_context_job(msg, port, settings, runner)
        return

    from handlers.intent import project_progress_route
    progress = project_progress_route(msg.text)
    if progress is not None:
        await handle_route(msg, port, runner, settings, progress)
        return

    if getattr(runner, "name", "") == "pi":
        followed = desktop_followup_route(settings, msg.text)
        if followed is not None:
            await handle_route(msg, port, runner, settings, followed)
            return
        from handlers.chat import destructive_approval_or_reply
        approval_arg, reply_text = destructive_approval_or_reply(msg, msg.text)
        if reply_text is not None:
            await port.reply(msg, reply_text)
            return
        if approval_arg is not None:
            from handlers.tools.runner import _request_confirmation
            await _request_confirmation(msg, port, settings, "pi.destructive_task", approval_arg)
            return
        from handlers.busy_chat import answer_if_busy
        quick = await answer_if_busy(msg, settings, runner, msg.text)
        if quick is not None:
            await port.reply(msg, quick)
            from conveyor.agents.chat_session import append_turn
            append_turn(
                settings, msg, msg.text, quick, kind="chat",
                mirror_transcript=not getattr(port, "handles_transcript_directly", False),
            )
            return
        await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=msg.text)
        return

    # Owner-only main router: never intercept confirmations, commands, safety
    # stops or attachments. A decision does not authorize delegation.
    from conveyor.agents import main_router
    from handlers.tools.runner import _request_confirmation
    if await main_router.maybe_route(msg, port, settings, request_confirmation=_request_confirmation):
        return

    if (
        (getattr(settings, "long_term_memory_enabled", False) or getattr(settings, "memory_v2_enabled", False))
        and getattr(settings, "chat_tools_enabled", False)
    ):
        from personal_tools.long_term_memory import (
            GROUP_REFUSAL, allowed_for, classify_explicit, screen_write_arg,
        )
        if getattr(settings, "memory_v2_enabled", False):
            from personal_tools.memory_v2_bridge import screen_write_arg
        explicit = classify_explicit(msg.text)
        if explicit is not None:
            if not allowed_for(settings, msg):
                await port.reply(msg, GROUP_REFUSAL)
                return
            tool_name, raw_arg = explicit
            screened = screen_write_arg(tool_name, raw_arg)
            if screened.error:
                await port.reply(msg, screened.error)
                return
            from handlers.tools.runner import _request_confirmation
            await _request_confirmation(msg, port, settings, tool_name, screened.arg)
            return

    if detect_memory_intent(msg.text):
        if msg.reply_to is not None:
            await handle_memo(
                msg, port, runner,
                text=memo_text_with_quote(msg.text, msg.reply_to),
            )
            return
        await handle_memo(msg, port, runner)
        return

    route = route_intent(msg.text)
    if route.kind == "llm":
        followed = desktop_followup_route(settings, msg.text)
        if followed is not None:
            route = followed

    if msg.reply_to is not None and (
        detect_context_intent(msg.text) != "ask" or route.kind == "llm"
    ):
        await handle_context_job(msg, port, settings, runner)
        return

    if route.kind == "deterministic" and not _edit_overrides_snapshot(msg.text, route):
        await handle_route(msg, port, runner, settings, route)
        return
    if route.kind == "hybrid":
        await handle_hybrid(msg, port, runner, settings, route)
        return

    prompt = route.question or msg.text
    # Chat tools on: a read-only disk/service question that names the
    # operator machine is answered by the existing tool. That phrase does
    # not match the deterministic patterns above (no 看看/查/看), and it
    # must not fall through to a Codex job. Edit imperatives return no
    # tool and keep the Codex path below. Chat tools off: this is a no-op.
    host_tool = readonly_host_tool(msg.text, settings)
    if host_tool:
        await handle_route(
            msg, port, runner, settings,
            RouteResult(kind="deterministic", tools=(host_tool,)),
        )
        return
    # When the same stable session has an active (or still-pending first)
    # refinement chain, short edit feedback gets a conservative execution
    # route even if it contains no ordinary action keyword. Explanation and
    # question-shaped follow-ups are explicitly excluded by the helper. The
    # executed prompt remains the operator's own text — no model output is
    # ever converted into a new instruction.
    if chat_enabled(settings) and not routes_to_agent(msg.text, settings):
        if should_route_refinement(settings, msg, agent_conversations.refinement_id):
            await handle_codex_job(
                msg, port, runner, mode=JobMode.FIX, prompt=prompt,
            )
            return
        evidence = await web_evidence(settings, msg.text) if is_time_sensitive(msg.text) else ""
        await chat_or_agent(
            msg, port, settings, runner,
            question=msg.text, codex_prompt=prompt, evidence=evidence,
        )
        return


    await handle_codex_job(
        msg,
        port,
        runner,
        mode=JobMode.RUN,
        prompt=prompt,
    )
