"""web_chat_supervisor.py — Read-only supervisor chat for a bound worktree."""
from __future__ import annotations

import logging
import time
from typing import Any

from channel.types import InboundMessage
from conveyor.core.redaction import redact_text
from conveyor.web.web_chat_port import WebChatPort

logger = logging.getLogger("conveyor.web_chat")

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
    turns_limit = int(getattr(settings, "chat_history_turns", 10))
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
        # The answer, whatever its first character: reply() would read a
        # leading 💭 or ⏳ as a status line and drop it.
        await port.deliver_final(msg, port.placeholder_id, visible)
    port.emit("done", {"outcome": "answered"})
