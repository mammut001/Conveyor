"""web_chat.py — Web console chat bridge with SSE streaming and tool approvals."""
from __future__ import annotations

import json
import logging
import queue
import time
import uuid
from typing import Any

from channel.types import InboundMessage, OutboundPort
from handlers.tools.confirm import PendingToolAction, get_pending, _CONFIRM_TTL_SECONDS
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.transcript_store import get_transcript_store, session_identity

logger = logging.getLogger("conveyor.web_chat")


# Failed runs come back in a few fixed shapes: `出错了：…` (runner/operators/run.py),
# `[error] …` (handlers/jobs.py) and `<中文说明>\n原始信息：<raw>` (runner/pi_agent.py and the
# refinement guard). Those are stored and streamed as failures, not as ordinary answers.
_FAILURE_PREFIXES = ("出错了：", "[error]")
_FAILURE_MARKER = "\n原始信息："


def is_failure_text(text: str) -> bool:
    value = (text or "").strip()
    return value.startswith(_FAILURE_PREFIXES) or _FAILURE_MARKER in value


WEB_CHAT_PREFIX = "webchat-"
APPROVAL_PROMPT_PREFIX = "⚠️ 危险操作需确认"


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


class WebChatPort(OutboundPort):
    supports_inline_buttons = True
    supports_attachments = False
    handles_transcript_directly = True

    def __init__(
        self,
        event_queue: queue.Queue,
        settings: Any,
        durable_session_id: str,
        *,
        prompt: str = "",
    ) -> None:
        self.queue = event_queue
        self.settings = settings
        self.durable_session_id = durable_session_id
        self.prompt = prompt
        self._delivered_final = False
        self._user_persisted = False
        self.placeholder_id = "web-chat-placeholder"
        self._approval_emitted = False
        # Set when this turn handed the request to an agent job; the job can
        # outlive the HTTP stream, and its answer is still saved to history.
        self.job_id = ""

    def persist_request(self, msg: InboundMessage) -> None:
        """Store the session row and the owner's question before the model call.

        A failed model call (or a dropped stream) must not lose the question:
        the session exists from the moment the request is accepted.
        """
        if self._user_persisted or not self.settings or not self.durable_session_id:
            return
        user_text = self.prompt or msg.text
        if not user_text or not user_text.strip():
            return
        try:
            get_transcript_store(self.settings).append(
                self.durable_session_id, "user", user_text, kind="chat",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
            self._user_persisted = True
        except Exception:
            logger.exception("Failed to persist web chat request to TranscriptStore")

    def note_provider_failure(self, msg: InboundMessage, text: str) -> None:
        """Keep the question and the plain reason a model call failed.

        The SSE stream still emits the bubble (with the raw detail under 详情);
        storing it here means the session shows the failure after a reload.
        """
        self.persist_request(msg)
        if self._delivered_final or not self.settings or not self.durable_session_id or not text:
            return
        self._delivered_final = True
        try:
            get_transcript_store(self.settings).append(
                self.durable_session_id, "assistant", text, kind="error",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
        except Exception:
            logger.exception("Failed to persist web chat failure to TranscriptStore")

    def on_job_submitted(self, queued_job: Any) -> None:
        self.job_id = str(getattr(queued_job, "id", "") or "")
        # Record the request as soon as a job exists: if the phone loses the
        # stream, history shows the server has it, so the client does not
        # resend it and start a second job.
        if self._user_persisted or not self.settings or not self.durable_session_id:
            return
        try:
            get_transcript_store(self.settings).append(
                self.durable_session_id, "user", self.prompt or str(getattr(queued_job, "prompt", "")),
                kind="chat", channel=str(getattr(queued_job, "channel", "") or "web"),
                operator_id=str(getattr(queued_job, "operator_id", "") or ""),
                source_chat_id=str(getattr(queued_job, "chat_id", "") or ""),
            )
            self._user_persisted = True
        except Exception:
            logger.exception("Failed to persist web chat request to TranscriptStore")

    async def note_queued(self, msg: InboundMessage, text: str) -> None:
        """Show the queue notice without making it this turn's final answer.

        The job runs later through this same port; its answer must still be
        saved, which a final-marked notice used to prevent.
        """
        self.emit("message", {"text": text})
        self._persist_turn(msg, text, kind="status", final=False)

    def emit(self, event: str, data: dict[str, Any]) -> None:
        self.queue.put((event, data))

    def emit_subagent(self, data: dict[str, Any]) -> None:
        self.emit("subagent", data)

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        if text.startswith("⏳"):
            self.emit("status", {"text": text})
            return self.placeholder_id
        if text.startswith("💭"):
            return self.placeholder_id
        self._deliver(msg, text)
        return self.placeholder_id

    def _deliver(self, msg: InboundMessage, text: str) -> None:
        """Emit and store a final message, marking a failed run as one."""
        if is_failure_text(text):
            self.emit("message", {"text": text, "failure": {"detail": ""}})
            self._persist_turn(msg, text, kind="error")
            return
        self.emit("message", {"text": text})
        self._persist_turn(msg, text, kind="chat")

    async def send_failure(self, msg: InboundMessage, text: str) -> str | None:
        """A run ended with an error: always a failure card, whatever the text looks like."""
        self.emit("message", {"text": text, "failure": {"detail": ""}})
        self._persist_turn(msg, text, kind="error")
        return "web-chat-msg"

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        if self._is_redundant_note(text):
            return "web-chat-msg"
        if text.startswith("💭") or text.startswith("⏳"):
            return self.placeholder_id
        self._deliver(msg, text)
        return "web-chat-msg"

    def _is_redundant_note(self, text: str) -> bool:
        # ask_chat's default placeholder note after a confirmation request;
        # the approval card already says it.
        return self._approval_emitted and text.strip() == "已请求确认"

    async def edit_progress(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        if self._is_redundant_note(text):
            return True
        if text.endswith(" ▍"):
            clean = text[:-2]
            self.emit("delta", {"text": clean})
            return True
        if text.startswith(("🔎 搜索", "↪️", "🧩", "🔧", "💭", "⏳", "⚡")):
            self.emit("status", {"text": text})
            return True
        # Final answer delivered via edit_progress
        self._deliver(msg, text)
        return True

    async def reply_with_buttons(
        self, msg: InboundMessage, text: str, buttons: list[list[dict]]
    ) -> str | None:
        token = None
        for row in buttons:
            for btn in row:
                cb = btn.get("callback_data", "")
                if cb.startswith("tool:confirm:"):
                    token = cb[len("tool:confirm:"):]
                    break
            if token:
                break

        if token:
            pending = get_pending(token)
            tool_name = pending.tool_name if pending else ""
            arg = pending.arg if pending else ""
            summary = ""
            for line in text.splitlines():
                if line.startswith("说明:"):
                    summary = line[len("说明:"):].strip()
                    break
            if not summary and pending:
                from handlers.tools.registry import get_tool
                spec = get_tool(pending.tool_name)
                summary = spec.summary if spec else pending.tool_name

            expires_in = int(_CONFIRM_TTL_SECONDS)
            if pending:
                expires_in = max(0, int(pending.expires_at - time.time()))

            self._approval_emitted = True
            self.emit("approval", {
                "id": token,
                "tool_name": tool_name,
                "arg": arg,
                "summary": summary,
                "text": text,
                "expires_in_seconds": expires_in,
            })
            self._persist_turn(
                msg, text, kind="tool_approval",
                metadata={"approval_id": token, "tool_name": tool_name, "arg": arg},
            )
            return "web-chat-approval"

        self.emit("message", {"text": text})
        self._persist_turn(msg, text, kind="chat")
        return "web-chat-msg"

    async def fetch_attachment(self, msg: InboundMessage, attachment: Any) -> bytes | None:
        return None

    def _persist_turn(
        self,
        msg: InboundMessage,
        text: str,
        *,
        kind: str = "chat",
        metadata: dict[str, Any] | None = None,
        final: bool = True,
    ) -> None:
        if self._delivered_final or not self.settings or not self.durable_session_id:
            return
        if final:
            self._delivered_final = True
        user_text = self.prompt or msg.text
        ident = dict(channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id)
        try:
            store = get_transcript_store(self.settings)
            if self._user_persisted:
                # The request was stored when it was accepted; only the reply is new.
                store.append(
                    self.durable_session_id, "assistant", text, kind=kind, metadata=metadata, **ident,
                )
            else:
                store.append(self.durable_session_id, "user", user_text, kind="chat", **ident)
                self._user_persisted = True
                store.append(
                    self.durable_session_id, "assistant", text, kind=kind, metadata=metadata, **ident,
                )
        except Exception:
            logger.exception("Failed to persist web chat turn to TranscriptStore")


from conveyor.agents.agent_context import scoped_inbound
from conveyor.agents.agent_conversations import scoped as scoped_conversation


def _supervisor_task_suggestion(prompt: str, assistant_text: str, session_id: str) -> dict[str, Any] | None:
    from conveyor.agents.supervisor_task_draft import build_supervisor_task_suggestion

    return build_supervisor_task_suggestion(prompt, assistant_text, session_id)


def _emit_prepared_suggestion(port: WebChatPort, msg: InboundMessage, text: str, suggestion: dict[str, Any]) -> None:
    from conveyor.agents.supervisor_task_draft import suggestion_metadata

    port.emit("message", {"text": text, "task_suggestion": suggestion})
    port._persist_turn(msg, text, kind="task_suggestion", metadata=suggestion_metadata(suggestion))


def _emit_supervisor_task_suggestion(
    port: WebChatPort,
    msg: InboundMessage,
    text: str,
    prompt: str,
    assistant_text: str,
) -> None:
    """Attach a reviewable draft. Fall back to the operator's words only when that is not a refusal to execute."""
    suggestion = _supervisor_task_suggestion(prompt, assistant_text, port.durable_session_id)
    if suggestion is None:
        suggestion = {
            "prompt": prompt,
            "goal": prompt,
            "acceptance_criteria": "",
            "session_id": port.durable_session_id,
            "source": "operator_request",
            "execution_authorized": True,
        }
    _emit_prepared_suggestion(port, msg, text, suggestion)


async def _run_supervisor_chat(
    msg: InboundMessage,
    port: WebChatPort,
    settings: Any,
    prompt: str,
) -> None:
    """Read-only coordinator discussion bound to a verified repository + worktree.

    Never invokes Pi, Codex, desktop automation, workflows, /goal, or host/write
    tools. Uses only the configured main chat model with real repository/worktree
    context; code writes start exclusively via explicit supervisor task dispatch.
    """
    from handlers.chat import (
        chat_key,
        check_answer,
        deep_hint,
        finalize,
        history,
        remember,
        visible_partial,
    )
    from runner.chat_client import ChatError, config_from_settings, stream_chat
    from conveyor.agents.supervisor_service import (
        build_supervisor_chat_context,
        resolve_supervisor_chat_session,
    )

    binding = resolve_supervisor_chat_session(settings, msg.chat_id)
    if binding is None:
        port.emit("error", {"error": "Supervisor worktree session is invalid or no longer available."})
        port.emit("done", {"outcome": "error"})
        return

    config = config_from_settings(settings)
    if config is None:
        port.emit("error", {"error": "对话模型未配置或未启用，当前无法进行讨论。"})
        port.emit("done", {"outcome": "unavailable"})
        return

    # The question is stored before the model call, so a provider failure keeps
    # it in the transcript instead of losing the whole turn.
    port.persist_request(msg)
    ws_context = build_supervisor_chat_context(settings, binding)
    lang = getattr(settings, "operator_language", "zh-CN") or "zh-CN"
    system_prompt = (
        "You are Conveyor's read-only Code Supervisor Coordinator.\n"
        f"Reply concisely in {lang}.\n\n"
        f"{ws_context}\n\n"
        "Rules:\n"
        "1. This chat is strictly READ-ONLY discussion for the bound repository and worktree above.\n"
        "2. You cannot edit files, run commands, or start execution jobs from chat. "
        "Code execution only begins after the operator reviews the goal in the 「任务与结果」 view and clicks 「开始执行」.\n"
        "3. Never pretend to have modified files, created commits, or run tests.\n"
        "4. Help the operator clarify requirements, scope, edge cases, and concrete acceptance criteria for this branch/worktree.\n"
        "5. Do not output [[SEARCH: ...]] tokens. End answers with [[CONFIDENCE: high|medium|low]].\n"
        "6. When you have a concrete plan the operator could later run, end the reply with one fenced block and no other keys:\n"
        "```conveyor-task\n"
        "{\"goal\":\"<imperative goal for a later run>\",\"acceptance_criteria\":\"<checkable criteria>\"}\n"
        "```\n"
        "The goal must describe the change itself. If the operator said not to execute or not to change code yet, "
        "still put the future plan in that block and do not treat their message as permission to start. "
        "Do not mention a left panel; the views are named 「讨论」 and 「任务与结果」."
    )

    key = chat_key(msg, settings)
    turns_limit = int(getattr(settings, "chat_history_turns", 10) or 10)
    past = history(key, turns_limit, settings=settings)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        *past,
        {"role": "user", "content": prompt},
    ]

    buf_parts: list[str] = []
    last_emit = 0.0
    try:
        async for piece in stream_chat(config, messages):
            if not piece:
                continue
            buf_parts.append(piece)
            now = time.monotonic()
            if now - last_emit >= 0.06:
                from conveyor.agents.supervisor_task_draft import strip_task_draft_fence

                partial = strip_task_draft_fence(visible_partial("".join(buf_parts)))
                if partial:
                    port.emit("delta", {"text": partial})
                    last_emit = now
    except ChatError as exc:
        safe_err = redact_text(str(exc))
        logger.warning("Supervisor chat provider unavailable: %s", safe_err)
        from runner.chat_client import owner_chat_error_text
        reason = owner_chat_error_text(str(exc))
        port.note_provider_failure(msg, reason)
        port.emit("error", {"error": reason})
        port.emit("done", {"outcome": "unavailable"})
        return

    raw = "".join(buf_parts).strip()
    if not raw:
        port.emit("error", {"error": "对话模型未返回内容，请稍后重试或直接在「任务与结果」填写任务目标。"})
        port.emit("done", {"outcome": "unavailable"})
        return

    checked = check_answer(raw, set())
    if checked.escalate or not checked.body.strip():
        msg_text = (
            f"当前对话绑定在仓库 `{binding['repo_name']}` 分支 `{binding['branch']}`，仅用于只读需求讨论，不会自动修改代码。"
            "你可以将整理好的需求填入「任务与结果」里的「当前任务目标」，确认后点击「开始执行」。"
        )
        _emit_supervisor_task_suggestion(port, msg, msg_text, prompt, checked.body or "")
        port.emit("done", {"outcome": "escalate"})
        return

    deep = await deep_hint(msg.channel, settings) if checked.confidence == "low" else ""
    final_text = redact_text(finalize(checked, time_sensitive_unverified=False, deep=deep))
    from conveyor.agents.supervisor_task_draft import strip_task_draft_fence

    remember(key, prompt, strip_task_draft_fence(checked.body), turns_limit, settings=settings)
    visible = strip_task_draft_fence(final_text)
    suggestion = _supervisor_task_suggestion(prompt, final_text, port.durable_session_id)
    if suggestion is not None:
        _emit_prepared_suggestion(port, msg, visible, suggestion)
    else:
        await port.reply(msg, visible)
    port.emit("done", {"outcome": "answered"})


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

    from handlers.chat import ask_chat, is_destructive_request, readonly_host_tool, routes_to_agent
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
        if await try_resolve_confirmation(msg, port, settings):
            port.emit("done", {"outcome": "answered"})
            return
        from conveyor.agents import goal_loop
        goal_command = goal_loop.parse_goal_command(prompt)
        if goal_command is not None:
            await port.reply(msg, await goal_loop.handle_goal_command(
                msg, settings, goal_command, goal_loop_web_driver(msg, settings, runner, port)))
            port.emit("done", {"outcome": "answered"})
            return
        if await chat_intents.maybe_handle_web_chat(msg, port, settings, prompt):
            port.emit("done", {"outcome": "answered"})
            return
        from conveyor.automation.overnight_chat import route as nightly_route
        nightly=nightly_route(prompt)
        if nightly is not None:
            await handle_route(msg,port,runner,settings,nightly)
            port.emit('done',{'outcome':'answered'})
            return
        from handlers.intent import project_progress_route
        progress = project_progress_route(prompt)
        if progress is not None:
            await handle_route(msg, port, runner, settings, progress)
            port.emit("done", {"outcome": "answered"})
            return
        if getattr(runner, "name", "") == "pi":
            desktop = computer_chat_route(prompt, settings)
            if desktop is not None:
                await handle_route(msg, port, runner, settings, desktop)
                port.emit("done", {"outcome": "answered"})
                return
            if is_destructive_request(prompt):
                await _request_confirmation(msg, port, settings, "pi.destructive_task", prompt)
                port.emit("done", {"outcome": "answered"})
                return
            port.emit("status", {"text": "⚡ Pi 正在执行任务…"})
            await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt, wait=True)
            port.emit("done", {"outcome": "answered"})
            return
        # /api/chat uses this bridge rather than handlers.dispatch. Route
        # through the same human approval card before the ordinary chat tier.
        from conveyor.agents import main_router
        if await main_router.maybe_route(msg, port, settings):
            port.emit("done", {"outcome": "answered"})
            return
        host_tool = readonly_host_tool(prompt, settings)
        if host_tool:
            await handle_route(
                msg, port, runner, settings,
                RouteResult(kind="deterministic", tools=(host_tool,)),
            )
            port.emit("done", {"outcome": "answered"})
            return
        # Same natural-language desktop route the phone bots already run.
        # A chat answer must not swallow "打开计算器".
        desktop = computer_chat_route(prompt, settings)
        if desktop is not None:
            await handle_route(msg, port, runner, settings, desktop)
            port.emit("done", {"outcome": "answered"})
            return
        # Delete/destructive requests require explicit operator confirmation.
        if runner is not None and is_destructive_request(prompt):
            await _request_confirmation(msg, port, settings, "pi.destructive_task", prompt)
            port.emit("done", {"outcome": "answered"})
            return
        # Clear non-destructive execution imperatives run automatically on Pi.
        if runner is not None and routes_to_agent(prompt, settings):
            port.emit("status", {"text": "⚡ Pi 正在执行任务…"})
            await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt, wait=True)
            port.emit("done", {"outcome": "answered"})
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
            port.emit("done", {"outcome": "error"})
            return
        if outcome in {"escalate", "unavailable"}:
            if runner is not None:
                if is_destructive_request(prompt):
                    await _request_confirmation(msg, port, settings, "pi.destructive_task", prompt)
                else:
                    port.emit("status", {"text": "⚡ Pi 正在执行任务…"})
                    await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=prompt, wait=True)
                port.emit("done", {"outcome": "answered"})
                return
            msg_text = (
                "这个请求需要执行任务。可以将原请求带到任务页，检查后发送。"
                if outcome == "escalate" else
                "对话模型暂时不可用。可以将原请求带到任务页，交给执行模型处理。"
            )
            suggestion = {"prompt": prompt, "session_id": port.durable_session_id}
            port.emit("message", {"text": msg_text, "task_suggestion": suggestion})
            port._persist_turn(msg, msg_text, kind="task_suggestion", metadata={"prompt": prompt})
        port.emit("done", {"outcome": outcome})
    except Exception:
        logger.exception("Error in run_web_chat")
        port.emit("error", {"error": "Internal error"})
        port.emit("done", {"outcome": "error"})


class CollectingPort:
    supports_inline_buttons = False
    supports_attachments = False

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        self.replies.append(text)
        return "ok"

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        self.replies.append(text)
        return "ok"

    async def edit_progress(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        self.replies.append(text)
        return True

    @property
    def result_text(self) -> str:
        return "\n".join(self.replies).strip()


async def decide_tool_approval(
    pending: PendingToolAction,
    approve: bool,
    settings: Any,
) -> dict[str, Any]:
    from handlers.tools.runner import cancel_pending, execute_confirmed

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
        return {"id": token, "kind": "tool", "status": "expired", "result": ""}
    if approve:
        await execute_confirmed(msg, port, settings, token)
        status = "accepted"
    else:
        await cancel_pending(msg, port, settings, token)
        status = "rejected"

    raw_result = port.result_text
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
                "decision": "approved" if approve else "denied",
            },
        )
    except Exception:
        logger.exception("Failed to append tool approval result to transcript store")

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
    }


def _card_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _card_text(value: Any, limit: int = 500) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _change_card_fields(meta: dict[str, Any]) -> dict[str, Any] | None:
    job_id = _card_text(meta.get("job_id"), 80)
    if not job_id:
        return None
    return {
        "job_id": job_id,
        "files": _card_int(meta.get("files")),
        "additions": _card_int(meta.get("additions")),
        "deletions": _card_int(meta.get("deletions")),
        "state": _card_text(meta.get("state"), 40),
        "outcome": _card_text(meta.get("outcome"), 200),
    }


def _delegation_card_fields(meta: dict[str, Any]) -> dict[str, Any] | None:
    from_agent = _card_text(meta.get("from_agent"), 80)
    to_agent = _card_text(meta.get("to_agent"), 80)
    if not from_agent and not to_agent and not meta.get("from_name") and not meta.get("to_name"):
        return None
    return {
        "id": _card_text(meta.get("id"), 80),
        "from_agent": from_agent,
        "to_agent": to_agent,
        "from_name": _card_text(meta.get("from_name"), 80),
        "to_name": _card_text(meta.get("to_name"), 80),
        "status": _card_text(meta.get("status"), 40),
        "result": _card_text(meta.get("result"), 500),
    }


def _when(value: Any) -> float | None:
    """Seconds since the epoch for a transcript, job or mailbox time, or None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _iso(seconds: float | None) -> str:
    if seconds is None:
        return ""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def _insert_by_time(out: list[dict[str, Any]], cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put each card before the first transcript row that is newer than it.

    Transcript rows keep their own order; a card with no readable time goes last.
    """
    if not cards:
        return out
    ordered = sorted(cards, key=lambda card: (_when(card.get("created_at")) is None,
                                              _when(card.get("created_at")) or 0.0))
    merged: list[dict[str, Any]] = []
    pending = list(ordered)
    for item in out:
        at = _when(item.get("created_at"))
        while pending and at is not None:
            card_at = _when(pending[0].get("created_at"))
            if card_at is None or card_at > at:
                break
            merged.append(pending.pop(0))
        merged.append(item)
    merged.extend(pending)
    return merged


def _job_decisions(settings: Any, job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Newest Apply/Discard approval per job, read-only. Missing data means no decision."""
    root = getattr(settings, "codex_memory_root", None) if settings is not None else None
    ids = [job_id for job_id in job_ids if job_id][:500]
    if not root or not ids:
        return {}
    import sqlite3
    from pathlib import Path

    path = Path(root) / "state" / "job_queue.sqlite3"
    if not path.exists():
        return {}
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
        try:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_approvals'"
            ).fetchone():
                return {}
            marks = ",".join("?" * len(ids))
            rows = connection.execute(
                f"SELECT job_id, action, status, created_at, expires_at, result FROM web_approvals "
                f"WHERE job_id IN ({marks}) ORDER BY created_at ASC, id ASC",
                ids,
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return {}
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        latest[str(row["job_id"])] = dict(row)
    return latest


_DECISION_OUTCOME = {
    ("pending", "apply"): "等你确认：在待处理里批准后才会写进项目。",
    ("pending", "discard"): "等你确认：在待处理里批准后才会丢掉这些改动。",
    ("applied", "apply"): "已经应用到项目里。",
    ("discarded", "discard"): "这些改动已经丢掉了。",
    ("rejected", "apply"): "你拒绝了这次应用，改动还在。",
    ("rejected", "discard"): "你拒绝了这次丢弃，改动还在。",
}


def _decision(row: dict[str, Any] | None) -> tuple[str, str, str]:
    """(decision, outcome sentence, technical detail) for one approval row."""
    if not row:
        return "", "", ""
    action = str(row.get("action") or "")
    status = str(row.get("status") or "")
    if status == "pending":
        try:
            live = float(row.get("expires_at") or 0) >= time.time()
        except (TypeError, ValueError):
            live = False
        decision = "pending" if live else ""
    elif status == "accepted":
        decision = "applied" if action == "apply" else "discarded" if action == "discard" else ""
    elif status == "rejected":
        decision = "rejected"
    else:
        decision = ""
    outcome = _DECISION_OUTCOME.get((decision, action), "")
    detail = ""
    if decision in ("applied", "discarded"):
        detail = truncate(redact_text(str(row.get("result") or "")), 1_000)
    return decision, outcome, detail


def _synthetic_change_cards(
    session: dict[str, Any] | None,
    existing: list[dict[str, Any]],
    settings: Any = None,
) -> list[dict[str, Any]]:
    """A code change shows up as a card even when nothing wrote a transcript card for it.

    A job counts while its worktree still has changes, or once an Apply/Discard
    was asked for, so an applied change keeps its card with the result on it.
    """
    known = {
        str((item.get("change_card") or {}).get("job_id") or "")
        for item in existing
        if item.get("kind") == "change_card"
    }
    jobs = [job for job in (session or {}).get("jobs") or [] if isinstance(job, dict)]
    decisions = _job_decisions(settings, [str(job.get("id") or "") for job in jobs])
    cards: list[dict[str, Any]] = []
    for job in jobs:
        job_id = str(job.get("id") or "")
        files = job.get("changed_files") if isinstance(job.get("changed_files"), list) else []
        decision, outcome, detail = _decision(decisions.get(job_id))
        if not job_id or job_id in known or (not files and decision not in ("pending", "applied", "discarded")):
            continue
        meta = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
        cards.append({
            "role": "assistant",
            "text": "",
            "created_at": job.get("finished_at") or job.get("updated_at") or job.get("created_at") or "",
            "kind": "change_card",
            "change_card": {
                "job_id": job_id,
                "files": len(files),
                "additions": _card_int(meta.get("additions")),
                "deletions": _card_int(meta.get("deletions")),
                "state": _card_text(job.get("state"), 40),
                "decision": decision,
                "outcome": outcome,
                "detail": detail,
            },
        })
    return cards


_OPEN_DELEGATION = ("queued", "leased", "failed")


def _delegation_cards(settings: Any, session_id: str) -> list[dict[str, Any]]:
    """Delegated tasks for the Agent whose main conversation this is. Read-only.

    Same rows the old 委派记录 view listed, now in the thread. The result text
    is another Agent's output: data to show, never an instruction.
    """
    if settings is None or not session_id:
        return []
    try:
        from conveyor.agents import agents
        from conveyor.web import web_agent_screens as screens

        if not agents.enabled(settings) or not screens.features(settings).get("tasks"):
            return []
        listed = agents.AgentStore(settings).list()
        owner = next((agent for agent in listed if agent.get("session_id") == session_id), None)
        if owner is None:
            return []
        tasks = screens.list_items(settings, owner["id"], "tasks")
        results = screens.task_results(settings, owner["id"], [str(task.get("id") or "") for task in tasks])
    except Exception:
        logger.debug("Delegation cards unavailable for %s", session_id, exc_info=True)
        return []
    names = {str(agent.get("id")): str(agent.get("name") or "") for agent in listed}
    cards: list[dict[str, Any]] = []
    for task in tasks:
        task_id = str(task.get("id") or "")
        if not task_id:
            continue
        status = _card_text(task.get("status"), 40)
        result = str(results.get(task_id) or "").strip()
        cards.append({
            "role": "assistant",
            "text": "",
            "created_at": _iso(_when(task.get("created_at"))),
            "kind": "delegation_card",
            "delegation_card": {
                "id": task_id,
                "agent_id": str(owner["id"]),
                "from_agent": _card_text(task.get("from_agent"), 80),
                "to_agent": _card_text(task.get("to_agent"), 80),
                "from_name": _card_text(names.get(str(task.get("from_agent") or "")), 80),
                "to_name": _card_text(names.get(str(task.get("to_agent") or "")), 80),
                "status": status,
                "result": result[:4000],
                "cancellable": status in _OPEN_DELEGATION,
            },
        })
    return cards


def build_history(
    session: dict[str, Any] | None,
    *,
    settings: Any = None,
    session_id: str = "",
) -> list[dict[str, Any]]:
    """Transcript messages for the chat view, with approval prompts resolved.

    An approval prompt is shown as pending only while its token is still live;
    otherwise it is resolved from the later decision record (approved/denied)
    or reported as expired, so reloading never shows a stale live prompt.
    """
    raw = list((session or {}).get("messages") or [])
    decisions: dict[str, str] = {}
    for m in raw:
        meta = m.get("metadata") or {}
        if m.get("kind") == "tool_result" and meta.get("approval_id"):
            decisions[str(meta["approval_id"])] = str(meta.get("decision") or "")
    out: list[dict[str, Any]] = []
    for m in raw:
        meta = m.get("metadata") or {}
        item: dict[str, Any] = {
            "role": m.get("role"),
            "text": m.get("content") or "",
            "created_at": m.get("created_at") or "",
            "kind": m.get("kind") or "",
        }
        if meta.get("origin_channel") in ("web", "telegram", "feishu"):
            item["origin_channel"] = meta["origin_channel"]
        text = item["text"]
        if m.get("kind") == "action_card" and meta.get("card_id") and settings is not None:
            from conveyor.agents.chat_intents import get_action_card

            card = get_action_card(settings, str(meta["card_id"]))
            if card is not None:
                item["action_card"] = card
        if m.get("kind") == "task_suggestion" and isinstance(meta.get("prompt"), str):
            from conveyor.agents.supervisor_task_draft import task_suggestion_from_metadata

            item["task_suggestion"] = task_suggestion_from_metadata(
                meta, str((session or {}).get("id") or ""),
            )
        if m.get("kind") == "change_card":
            card = _change_card_fields(meta)
            if card is not None:
                item["change_card"] = card
        if m.get("kind") == "delegation_card":
            card = _delegation_card_fields(meta)
            if card is not None:
                item["delegation_card"] = card
        if m.get("kind") == "tool_approval" and meta.get("approval_id"):
            token = str(meta["approval_id"])
            pending = get_pending(token)
            status = decisions.get(token) or ("pending" if pending else "expired")
            item["approval"] = {
                "id": token,
                "tool_name": meta.get("tool_name") or "",
                "arg": meta.get("arg") or "",
                "status": status,
            }
            if pending is not None and status == "pending":
                item["approval"]["expires_in_seconds"] = max(
                    0, int(pending.expires_at - time.time())
                )
        elif m.get("role") == "assistant" and text.startswith(APPROVAL_PROMPT_PREFIX):
            # Legacy prompt without metadata: no longer decidable, outcome unknown.
            item["approval"] = {"id": "", "tool_name": "", "arg": "", "status": "closed"}
        out.append(item)
    cards = _synthetic_change_cards(session, out, settings)
    cards.extend(_delegation_cards(settings, str((session or {}).get("id") or session_id or "")))
    return _insert_by_time(out, cards)


def _goal_web_driver(msg: InboundMessage, settings: Any, runner: Any) -> Any:
    """Queue-backed /goal driver whose iterations and progress land in this web session."""
    from conveyor.agents import goal_loop
    from conveyor.entrypoints.web_console import WebOutbound

    durable = session_identity(msg.channel, msg.chat_id, msg.operator_id)
    notifier = WebOutbound(settings, durable)

    async def notify(text: str) -> None:
        await notifier.reply(msg, text)

    def port_factory(prompt: str) -> Any:
        return WebOutbound(settings, durable, is_codex=True, prompt=prompt)

    return goal_loop.QueueDriver(msg, runner, settings, port_factory, notify)


def goal_loop_web_driver(msg: InboundMessage, settings: Any, runner: Any, _port: Any = None) -> Any:
    """driver_factory for goal_loop.handle_goal_command on the web channel."""
    return lambda _state: _goal_web_driver(msg, settings, runner)


def resume_goal_loops(settings: Any, runner: Any) -> int:
    """Continue /goal runs that were active when the web service last stopped."""
    from conveyor.agents import goal_loop

    def driver_for(state: Any) -> Any | None:
        ctx = state.ctx or {}
        if ctx.get("channel") != "web" or not ctx.get("chat_id"):
            return None  # other channels resume in their own process
        msg = InboundMessage(channel="web", operator_id=ctx.get("operator_id", "web-console"),
                             chat_id=ctx["chat_id"], message_id=None, text="", chat_type="p2p")
        return _goal_web_driver(msg, settings, runner)

    return goal_loop.resume_all(settings, driver_for)
