"""web_chat.py — Web console chat bridge with SSE streaming and tool approvals."""
from __future__ import annotations

import json
import logging
import queue
import time
import uuid
from typing import Any

from channel.types import InboundMessage, OutboundPort
from conveyor.core.tool_confirm import (
    PendingToolAction,
    _CONFIRM_TTL_SECONDS,
    get_pending,
    get_pending_for_context,
    is_confirmation_text,
)
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.transcript_store import get_transcript_store, session_identity
from conveyor.web.web_chat_history import (
    APPROVAL_PROMPT_PREFIX,
    _card_int,
    _card_text,
    _change_card_fields,
    _delegation_card_fields,
    _when,
    _iso,
    _insert_by_time,
    _job_decisions,
    _DECISION_OUTCOME,
    _decision,
    _synthetic_change_cards,
    _OPEN_DELEGATION,
    _delegation_cards,
    build_history,
)
from conveyor.web.web_chat_port import (
    _FAILURE_PREFIXES,
    _FAILURE_MARKER,
    is_failure_text,
    WebChatPort,
    CollectingPort,
)
from conveyor.web.web_chat_supervisor import (
    _supervisor_task_suggestion,
    _emit_prepared_suggestion,
    _emit_supervisor_task_suggestion,
    _run_supervisor_chat,
)

logger = logging.getLogger("conveyor.web_chat")


WEB_CHAT_PREFIX = "webchat-"


def resolve_or_create_session(
    control: Any,
    requested_session_id: str,
    *,
    new_prefix: str = "web-",
) -> tuple[str, str, str, str] | None:
    """Return (channel, operator_id, source_chat_id, durable_session_id) or None if invalid."""
    if requested_session_id:
        resolved = control.resolve_session_identity(requested_session_id)
        if resolved:
            channel, operator_id, source_chat_id = resolved
            from conveyor.agents import agent_context
            # A Web token must never adopt another physical channel's
            # transport identity through a supplied historic session ID.
            if agent_context.enabled(getattr(control, "settings", None)) and (
                    channel != "web" or operator_id != "web-console"):
                return None
            if channel == "web" and source_chat_id.startswith("topic-"):
                from conveyor.agents.agent_conversations import for_web_chat
                if not for_web_chat(getattr(control, "settings", None), source_chat_id):
                    return None
            if channel == "web" and source_chat_id.startswith("supwt-"):
                from conveyor.agents.supervisor_service import resolve_supervisor_chat_session
                if not resolve_supervisor_chat_session(getattr(control, "settings", None), source_chat_id):
                    return None
            return channel, operator_id, source_chat_id, requested_session_id
        # A durable web id handed out by a previous /api/chat call whose turn
        # has not been persisted yet: keep using it instead of rejecting it.
        durable_prefix = "web:web-console:"
        if requested_session_id.startswith(durable_prefix):
            requested_session_id = requested_session_id[len(durable_prefix):]
    source_chat_id = requested_session_id or f"{new_prefix}{uuid.uuid4().hex[:12]}"
    if len(source_chat_id) > 128 or not all(ch.isalnum() or ch in "-_" for ch in source_chat_id):
        return None
    channel, operator_id = "web", "web-console"
    if source_chat_id.startswith("topic-"):
        from conveyor.agents.agent_conversations import for_web_chat
        if not for_web_chat(getattr(control, "settings", None), source_chat_id):
            return None
    if source_chat_id.startswith("supwt-"):
        from conveyor.agents.supervisor_service import resolve_supervisor_chat_session
        if not resolve_supervisor_chat_session(getattr(control, "settings", None), source_chat_id):
            return None
    durable_session_id = session_identity(channel, source_chat_id, operator_id)
    return channel, operator_id, source_chat_id, durable_session_id


from conveyor.agents.agent_context import scoped_inbound
from conveyor.agents.agent_conversations import scoped as scoped_conversation


async def _job_done_outcome(port: WebChatPort) -> str:
    """Report a queued/running handoff so the console keeps the stop button."""
    if not port.job_id:
        return "answered"
    from handlers.job_queue import get_job_queue
    try:
        job = await get_job_queue().get_job(port.job_id)
    except Exception:
        return "answered"
    state = getattr(getattr(job, "state", None), "value", getattr(job, "state", None))
    if state == "queued":
        return "queued"
    if state == "running":
        return "background"
    return "answered"


def _record_console_turn(settings: Any, msg: InboundMessage, prompt: str, port: WebChatPort) -> None:
    """Bridge a console-answered web turn to the session file without duplicating TranscriptStore."""
    if str(msg.chat_id or "").startswith("supwt-"):
        return
    if getattr(port, "job_id", ""):
        return
    if not getattr(port, "_delivered_final", False):
        return
    text = getattr(port, "_final_text", "")
    kind = getattr(port, "_final_kind", "chat")
    if not text or kind in ("error", "notice", "status", "tool_approval"):
        return
    try:
        from conveyor.agents.chat_session import append_turn
        append_turn(settings, msg, prompt or msg.text, text, kind=kind, mirror_transcript=False)
    except Exception:
        logger.debug("Failed to bridge console web turn to session context", exc_info=True)


@scoped_inbound
@scoped_conversation
async def run_web_chat(
    msg: InboundMessage,
    port: WebChatPort,
    settings: Any,
    runner: Any,
    prompt: str,
) -> None:
    if msg.channel == "web" and str(msg.chat_id or "").startswith("supwt-"):
        try:
            await _run_supervisor_chat(msg, port, settings, prompt)
        except Exception:
            logger.exception("Error in _run_supervisor_chat")
            port.emit("error", {"error": "Internal error"})
            port.emit("done", {"outcome": "error"})
        return

    def _finish(outcome: str, *, record: bool = True) -> None:
        if record:
            _record_console_turn(settings, msg, prompt, port)
        port.emit("done", {"outcome": outcome})

    from handlers.chat import ask_chat, destructive_approval_or_reply, readonly_host_tool, routes_to_agent
    from handlers.intent import RouteResult, computer_chat_route
    from handlers.jobs import handle_codex_job
    from handlers.tools.runner import _request_confirmation, handle_route, try_resolve_confirmation
    from runner.types import JobMode
    # The question is stored before the model call: a failed call, a dropped
    # stream or a reload must not lose what the owner sent.
    from conveyor.agents import chat_intents
    if chat_intents.has_pending_skip_decider(settings, port.durable_session_id, prompt):
        port._user_persisted = True
    port.persist_request(msg)
    try:
        pending_before = get_pending_for_context(msg.operator_id, msg.chat_id, msg.channel)
        pi_confirmed = (
            pending_before is not None
            and pending_before.tool_name == "pi.destructive_task"
            and is_confirmation_text(msg.text)
        )
        if await try_resolve_confirmation(msg, port, settings):
            _finish("answered", record=not (pi_confirmed and get_pending(pending_before.token) is None))
            return
        from conveyor.automation import goal_loop
        goal_command = goal_loop.parse_goal_command(prompt)
        if goal_command is not None:
            await port.reply(msg, await goal_loop.handle_goal_command(
                msg, settings, goal_command, goal_loop_web_driver(msg, settings, runner, port)))
            _finish("answered")
            return
        from handlers.reminder_cancel import handle_chat as handle_reminder_cancel
        if await handle_reminder_cancel(msg, port, settings, runner, prompt):
            _finish("answered")
            return
        if await chat_intents.maybe_handle_web_chat(msg, port, settings, prompt):
            _finish("answered")
            return
        from conveyor.automation.overnight_chat import route as nightly_route
        nightly=nightly_route(prompt)
        if nightly is not None:
            await handle_route(msg,port,runner,settings,nightly)
            _finish('answered')
            return
        from handlers.intent import project_progress_route
        progress = project_progress_route(prompt)
        if progress is not None:
            await handle_route(msg, port, runner, settings, progress)
            _finish("answered")
            return
        if getattr(runner, "name", "") == "pi":
            desktop = computer_chat_route(prompt, settings)
            if desktop is not None:
                await handle_route(msg, port, runner, settings, desktop)
                _finish("answered")
                return
            approval_arg, reply_text = destructive_approval_or_reply(msg, prompt)
            if reply_text is not None:
                await port.reply(msg, reply_text)
                _finish("answered")
                return
            if approval_arg is not None:
                await _request_confirmation(msg, port, settings, "pi.destructive_task", approval_arg)
                _finish("answered")
                return
            from handlers.busy_chat import answer_if_busy
            quick = await answer_if_busy(msg, settings, runner, prompt)
            if quick is not None:
                await port.reply(msg, quick)
                _finish("answered")
                return
            port.emit("status", {"text": "⚡ Pi 正在执行任务…"})
            await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt, wait=True)
            _finish(await _job_done_outcome(port), record=False)
            return
        # /api/chat uses this bridge rather than handlers.dispatch. Route
        # through the same human approval card before the ordinary chat tier.
        from conveyor.agents import main_router
        if await main_router.maybe_route(msg, port, settings,
                                         request_confirmation=_request_confirmation):
            _finish("answered")
            return
        host_tool = readonly_host_tool(prompt, settings)
        if host_tool:
            await handle_route(
                msg, port, runner, settings,
                RouteResult(kind="deterministic", tools=(host_tool,)),
            )
            _finish("answered")
            return
        # Same natural-language desktop route the phone bots already run.
        # A chat answer must not swallow "打开计算器".
        desktop = computer_chat_route(prompt, settings)
        if desktop is not None:
            await handle_route(msg, port, runner, settings, desktop)
            _finish("answered")
            return
        # Delete/destructive requests require explicit operator confirmation.
        if runner is not None:
            approval_arg, reply_text = destructive_approval_or_reply(msg, prompt)
            if reply_text is not None:
                await port.reply(msg, reply_text)
                _finish("answered")
                return
            if approval_arg is not None:
                await _request_confirmation(msg, port, settings, "pi.destructive_task", approval_arg)
                _finish("answered")
                return
        # Clear non-destructive execution imperatives run automatically on Pi.
        if runner is not None and routes_to_agent(prompt, settings):
            port.emit("status", {"text": "⚡ Pi 正在执行任务…"})
            await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt, wait=True)
            _finish(await _job_done_outcome(port), record=False)
            return
        outcome, checked = await ask_chat(
            msg, port, settings, question=prompt, runner=runner,
        )
        if outcome == "error":
            # The chat provider failed: a Chinese error bubble, raw text under 详情, and no agent run.
            text = checked.body if checked is not None else "模型服务暂时不可用，可以稍后再试。"
            raw = checked.reason if checked is not None else ""
            port.emit("message", {"text": text, "failure": {"detail": raw}})
            port._persist_turn(msg, text, kind="error")
            _finish("error", record=False)
            return
        if outcome in {"escalate", "unavailable"}:
            if runner is not None:
                approval_arg, reply_text = destructive_approval_or_reply(msg, prompt)
                if reply_text is not None:
                    await port.reply(msg, reply_text)
                    _finish("answered")
                    return
                ran_job = approval_arg is None
                if approval_arg is not None:
                    await _request_confirmation(msg, port, settings, "pi.destructive_task", approval_arg)
                else:
                    port.emit("status", {"text": "⚡ Pi 正在执行任务…"})
                    await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt, wait=True)
                _finish(await _job_done_outcome(port), record=not ran_job)
                return
            msg_text = (
                "这个请求需要执行任务。可以将原请求带到任务页，检查后发送。"
                if outcome == "escalate" else
                "对话模型暂时不可用。可以将原请求带到任务页，交给执行模型处理。"
            )
            suggestion = {"prompt": prompt, "session_id": port.durable_session_id}
            port.emit("message", {"text": msg_text, "task_suggestion": suggestion})
            port._persist_turn(msg, msg_text, kind="task_suggestion", metadata={"prompt": prompt})
        _finish(outcome, record=(outcome in {"escalate", "unavailable"}))
    except Exception:
        logger.exception("Error in run_web_chat")
        port.emit("error", {"error": "Internal error"})
        port.emit("done", {"outcome": "error"})


# What the card in the conversation says afterwards. After any other outcome nothing was carried
# out, and the card goes by its token: still waiting, or expired.
_DECISIONS = {"accepted": "approved", "failed": "approved", "rejected": "denied"}


async def decide_tool_approval(
    pending: PendingToolAction,
    approve: bool,
    settings: Any,
) -> dict[str, Any]:
    from handlers.tools.runner import cancel_pending_result, execute_confirmed_result

    port = CollectingPort()
    msg = InboundMessage(
        channel=pending.channel,
        operator_id=pending.operator_id,
        chat_id=pending.chat_id,
        message_id=uuid.uuid4().hex,
        text="确认" if approve else "取消",
        chat_type="p2p",
    )

    token = pending.token
    # Re-check on the event loop: execute_confirmed pops the token without an
    # intervening await, so a concurrent second decision sees it as gone.
    if get_pending(token) is None:
        return {"id": token, "kind": "tool", "status": "expired", "result": "", "executed": False}
    if approve:
        outcome = await execute_confirmed_result(msg, port, settings, token)
    else:
        outcome = await cancel_pending_result(msg, port, settings, token)

    status = outcome.status
    executed = outcome.executed
    raw_result = port.result_text or outcome.result
    safe_result = truncate(redact_text(raw_result), 4_000)

    # Append the result to the session transcript as an assistant message
    try:
        durable_session_id = session_identity(pending.channel, pending.chat_id, pending.operator_id)
        transcript_store = get_transcript_store(settings)
        transcript_store.append(
            durable_session_id,
            "assistant",
            safe_result,
            channel=pending.channel,
            operator_id=pending.operator_id,
            source_chat_id=pending.chat_id,
            kind="tool_result",
            metadata={
                "approval_id": token,
                "tool_name": pending.tool_name,
                "decision": _DECISIONS.get(status, "not_run"),
            },
        )
    except Exception:
        logger.exception("Failed to append tool approval result to transcript store")

    # Bridge the decided approval to the session file. exec_pi_destructive_task records its own
    # turn whenever it ran or lost the lane race, and reports those as status "failed" or executed.
    already_recorded = (
        approve
        and pending.tool_name == "pi.destructive_task"
        and (executed or status == "failed")
        and bool(pending.arg.strip())
        and bool(pending.channel and pending.chat_id)
    )
    if (
        not already_recorded
        and not str(pending.chat_id or "").startswith("supwt-")
        and safe_result
        and status in ("accepted", "rejected")
    ):
        try:
            from conveyor.agents.chat_session import append_turn
            arg_text = pending.arg.strip()
            user_label = (
                f"{msg.text}：{pending.tool_name} {arg_text}"
                if arg_text
                else f"{msg.text}：{pending.tool_name}"
            )
            append_turn(settings, msg, user_label, safe_result, kind="tool_result", mirror_transcript=False)
        except Exception:
            logger.debug("Failed to bridge decided approval to session context", exc_info=True)

    if status in ("accepted", "rejected"):
        try:
            from conveyor.automation.routines import record_approval_decision
            decision_label = "approved" if approve else "denied"
            record_approval_decision(settings, token, decision_label, safe_result)
        except Exception:
            logger.debug("Failed to record routine approval decision", exc_info=True)

    return {
        "id": token,
        "kind": "tool",
        "status": status,
        "result": safe_result,
        "executed": executed,
    }


def _goal_web_driver(msg: InboundMessage, settings: Any, runner: Any) -> Any:
    """Queue-backed /goal driver whose iterations and progress land in this web session."""
    from conveyor.automation import goal_loop
    from conveyor.web.console.outbound import WebOutbound

    durable = session_identity(msg.channel, msg.chat_id, msg.operator_id)

    async def notify(text: str) -> None:
        # One port per notice so every round and the closing report are saved,
        # including repeated text, without re-saving the /goal user row.
        notifier = WebOutbound(settings, durable)
        notifier._user_persisted = True
        await notifier.reply(msg, text)

    def port_factory(prompt: str) -> Any:
        return WebOutbound(settings, durable, is_codex=True, prompt=prompt)

    return goal_loop.QueueDriver(msg, runner, settings, port_factory, notify)


def goal_loop_web_driver(msg: InboundMessage, settings: Any, runner: Any, _port: Any = None) -> Any:
    """driver_factory for goal_loop.handle_goal_command on the web channel."""
    return lambda _state: _goal_web_driver(msg, settings, runner)


def resume_goal_loops(settings: Any, runner: Any) -> int:
    """Continue /goal runs that were active when the web service last stopped."""
    from conveyor.automation import goal_loop

    def driver_for(state: Any) -> Any | None:
        ctx = state.ctx or {}
        if ctx.get("channel") != "web" or not ctx.get("chat_id"):
            return None  # other channels resume in their own process
        msg = InboundMessage(channel="web", operator_id=ctx.get("operator_id", "web-console"),
                             chat_id=ctx["chat_id"], message_id=None, text="", chat_type="p2p")
        return _goal_web_driver(msg, settings, runner)

    return goal_loop.resume_all(settings, driver_for)
