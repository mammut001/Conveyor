"""handlers/chat.py — chat tier ("intent mode"): answer without Codex.

With ``CONVEYOR_CHAT_MODE=auto`` conversation, Q&A, quotes and images are
answered by a direct chat-model call (seconds, streamed, no tools). Work
that needs execution goes to the Codex agent, either by rule (clear
imperatives: fix / run / deploy …) or because the chat model answers with
``[[ESCALATE]]``.

Hallucination guards (the chat model has no way to check anything):
  * the system prompt forbids answering about the operator's systems,
    claiming actions, inventing facts or links, and demands escalation
    instead;
  * time-sensitive questions get a web evidence pack first when a search
    backend is configured, otherwise the answer is marked as unverified;
  * every URL in the answer must come from the evidence or the operator's
    own input — others are removed (a code check, not a model promise);
  * the model grades its own support ``[[CONFIDENCE: …]]``; low confidence
    is flagged and ``/deep`` (or the button) re-runs it on Codex.

Escalation safety: the Codex task is always built from the operator's own
words, never from model output. When the request carried untrusted content
(a quote or an image) the operator must confirm with ``/deep`` first, so
injected text cannot make the bot start an agent job on its own.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Literal

from channel.types import InboundMessage, OutboundPort, ReplyContext, port_defines
from handlers.chat_answer import (  # noqa: F401
    ESCALATE_TOKEN,
    SEARCH_TOKEN,
    MAX_SEARCH_QUERY_CHARS,
    DEEP_HINT,
    _CONFIDENCE_RE,
    _CONTROL_RE,
    _SEARCH_RE,
    _URL_RE,
    _URL_TRAIL,
    _clean_url,
    extract_urls,
    _allowed,
    Checked,
    check_answer,
    parse_search,
    _held_back,
    visible_partial,
    finalize,
)
from handlers.chat_rules import (  # noqa: F401
    _OWN_RE,
    _QUESTION_RE,
    _ACTION_RE,
    _DESTRUCTIVE_REQUEST_RE,
    _NEGATED_DESTRUCTIVE_SPAN_RE,
    _EXPLICIT_DESTRUCTIVE_RE,
    _DESTRUCTIVE_PHRASE_RE,
    _ZERO_WIDTH_RE,
    _normalize_request,
    AMBIGUOUS_DELETE_REPLY,
    destructive_approval_or_reply,
    is_bare_delete_confirmation,
    is_destructive_request,
    _TIME_SENSITIVE_RE,
    needs_agent,
    _READONLY_DISK_RE,
    _READONLY_SERVICE_RE,
    _EDIT_IMPERATIVE_RE,
    host_edit_imperative,
    readonly_host_tool,
    routes_to_agent,
    is_time_sensitive,
)
from handlers.chat_threads import (  # noqa: F401
    HISTORY_TTL_SECONDS,
    _Thread,
    LastRequest,
    _threads,
    _last,
    chat_key,
    history,
    remember,
    set_last,
    pop_last,
    reset,
)
from handlers.chat_prompt import (  # noqa: F401
    system_prompt,
    _image_parts,
    build_user_content,
)

if TYPE_CHECKING:
    from conveyor.core.config import Settings
    from runner import CodexRunner

logger = logging.getLogger(__name__)

#   answered    - the reply was delivered
#   escalate    - the model asked for the agent (Codex/Pi) to act
#   unavailable - no chat model is configured or the reply was unusable; the caller may hand over to an agent
#   error       - the chat provider failed (HTTP error, cut stream); the owner gets a Chinese error and
#                 NO agent run starts. Checked.body holds the Chinese sentence, Checked.reason the raw text.
ChatOutcome = Literal["answered", "escalate", "unavailable", "error"]

EDIT_INTERVAL_SECONDS = 1.2
# The web console has no slash commands: name the surface, not a command, and never
# promise a deeper check when no executor can actually run one.
WEB_DEEP_HINT = "想更深入地查证，可以让执行者再查一遍。"


async def _executor_can_run(settings: "Settings | None") -> bool:
    """Whether an executor is installed, logged in and usable right now."""
    if settings is None:
        return False
    try:
        from conveyor.core import workers

        payload = await workers.async_get_workers_payload(settings, stale_ok=True)
    except Exception:
        return False
    if not payload.get("enabled"):
        return False
    return any(
        worker.get("enabled") and worker.get("installed") and worker.get("runnable")
        and worker.get("auth") != "needs_login"
        and (worker.get("quota") or {}).get("state") != "cooling"
        for worker in payload.get("workers") or []
    )


_pending_hints: set["asyncio.Task[str]"] = set()


def _hint_done(task: "asyncio.Task[str]") -> None:
    _pending_hints.discard(task)
    if not task.cancelled():
        task.exception()  # consume it so nothing is logged as never retrieved


async def deep_hint(channel: str, settings: "Settings | None") -> str:
    """The "dig deeper" line for an answer, or "" when nobody can dig."""
    if not await _executor_can_run(settings):
        return ""
    return WEB_DEEP_HINT if channel == "web" else DEEP_HINT


# ---- the call --------------------------------------------------------------


def chat_enabled(settings: "Settings") -> bool:
    from runner.chat_client import config_from_settings

    return config_from_settings(settings) is not None


async def web_evidence(settings: "Settings", query: str) -> str:
    """Best-effort web evidence pack for grounding; "" when unavailable."""
    import asyncio

    from personal_tools.research import factcheck_evidence

    if getattr(settings, "web_search_backend", "disabled") == "disabled":
        return ""
    try:
        pack, err = await asyncio.to_thread(factcheck_evidence, settings, " ".join(query.split())[:200])
    except Exception:
        logger.warning("chat evidence collection failed", exc_info=True)
        return ""
    return "" if err else pack


def evidence_urls(evidence: str) -> set[str]:
    return extract_urls(evidence)


def _extract_skill_invocation(text: str) -> tuple[str, str, str, str] | None:
    raw = (text or "").strip()
    prefix = ""
    suffix = ""

    # Check for routine header prefix: [Scheduled routine ...] or [Routine ...]
    if raw.startswith("[") and "]\n\n" in raw:
        head, sep, rest = raw.partition("]\n\n")
        prefix = head + sep
        raw = rest.strip()

    # Check for webhook suffix: \n\n<webhook-event
    if "\n\n<webhook-event" in raw:
        cmd_part, sep, tail = raw.partition("\n\n<webhook-event")
        raw = cmd_part.strip()
        suffix = sep + tail

    # Check if raw starts with /skill
    if raw == "/skill" or raw.startswith("/skill ") or raw.startswith("/skill\t") or raw.startswith("/skill\n"):
        parts = raw.split(maxsplit=2)
        slug = parts[1].strip() if len(parts) >= 2 else ""
        remaining = parts[2].strip() if len(parts) >= 3 else ""
        return prefix, slug, remaining, suffix

    return None


def _provider_error_text(exc: Exception) -> str:
    """Text for a non-ChatError provider failure, redacted like a ChatError."""
    from conveyor.core.redaction import redact_text

    return redact_text(str(exc).strip())[:200] or type(exc).__name__


async def _deliver_final(port: OutboundPort, msg: InboundMessage, placeholder: str, text: str) -> bool:
    """Deliver the answer. Ports that must tell an answer from a status line
    get an explicit call; the rest edit the placeholder as before."""
    if port_defines(port, "deliver_final"):
        return await port.deliver_final(msg, placeholder, text)
    return await port.edit_progress(msg, placeholder, text)


async def _chat_tier_failed(
    msg: InboundMessage, port: OutboundPort, placeholder: str | None, exc: Exception,
) -> tuple[ChatOutcome, "Checked"]:
    """The chat provider failed: say so in Chinese and stop. No agent run is started behind the owner's back."""
    from runner.chat_client import owner_chat_error_text

    raw = str(exc)
    text = owner_chat_error_text(raw)
    logger.warning("chat tier failed (no agent fallback): %s", raw)
    # Ports that own their own transcript (web) keep the owner's question plus
    # this reason, so a failed model call is visible after a reload instead of
    # silently dropping the turn. Bot ports show the sentence in the placeholder.
    note_failure = getattr(port, "note_provider_failure", None)
    if note_failure is not None:
        note_failure(msg, text)
    elif placeholder and not getattr(port, "handles_transcript_directly", False):
        await port.edit_progress(msg, placeholder, text)
    return "error", Checked(body=text, confidence="low", removed_links=0, escalate=False, reason=raw)


async def ask_chat(
    msg: InboundMessage,
    port: OutboundPort,
    settings: "Settings",
    *,
    question: str,
    reply: ReplyContext | None = None,
    images: list[tuple[str, str]] | None = None,
    evidence: str = "",
    runner: "CodexRunner" | None = None,
) -> tuple[ChatOutcome, Checked | None]:
    """Stream a chat-model answer into the chat. Never raises."""
    from runner.chat_client import ChatError, config_from_settings, stream_chat

    active_skill_block = ""
    if getattr(settings, "skills_enabled", False):
        invoked = _extract_skill_invocation(question)
        if invoked is not None:
            prefix, slug, remaining, suffix = invoked
            from personal_tools import skills as skills_store
            skill = skills_store.get_skill(settings, slug) if slug else None
            if not skill or not skill["enabled"]:
                enabled_skills = skills_store.list_skills(settings, include_disabled=False)
                if enabled_skills:
                    slugs_str = ", ".join(s["slug"] for s in enabled_skills)
                    err_msg = f"Unknown or disabled skill '{slug}'. Available skills: {slugs_str}"
                else:
                    err_msg = f"Unknown skill '{slug}'. There are currently no enabled skills."
                await port.reply(msg, err_msg)
                return "answered", Checked(body=err_msg, confidence="high", removed_links=0, escalate=False, reason="")
            skills_store.mark_used(settings, slug)
            active_skill_block = skills_store.wrap_skill_body(skill["slug"], skill["body"])
            req_text = remaining.strip() or "Run this skill."
            question = f"{prefix}{req_text}{suffix}".strip()

    images = images or []
    config = config_from_settings(settings)
    if config is None or (images and not getattr(settings, "chat_vision", False)):
        return "unavailable", None
    key = chat_key(msg, settings)
    try:
        user_content = build_user_content(
            settings, question, reply=reply, images=images, evidence=evidence,
        )
    except OSError:
        return "unavailable", None
    use_tools = bool(getattr(settings, "chat_tools_enabled", False)) and not images
    can_search = not evidence and getattr(settings, "web_search_backend", "disabled") != "disabled" and not use_tools
    past = history(key, settings.chat_history_turns, settings=settings)
    if not past:
        from conveyor.agents import agent_context
        from conveyor.agents import agent_conversations
        if agent_context.enabled(settings):
            ctx = agent_context.for_request(settings, msg.channel, msg.chat_id, msg.operator_id)
            conversation = agent_conversations.current(settings, msg.channel, msg.chat_id,
                                                       msg.operator_id, ctx.agent_id)
            if conversation:
                past = agent_conversations.recent_history(settings, conversation, settings.chat_history_turns)

    worktree_info = ""
    if runner is not None:
        try:
            last = runner.last_text()
            if last and last != "No jobs yet.":
                worktree_info = last[:300]
        except Exception:
            pass

    from personal_tools.long_term_memory import allowed_for as _memory_allowed_for
    memory_allowed = _memory_allowed_for(settings, msg)

    from conveyor.agents.agents import instructions_for_chat
    agent_name, agent_instructions = instructions_for_chat(settings, msg.channel, msg.chat_id)
    from personal_tools.long_term_memory import owner_for_chat as _owner_for_chat
    _memory_owner = _owner_for_chat(settings, msg.operator_id, msg.channel, msg.chat_id)

    # Hermes-style agent notes: one snapshot per session, computed at its first
    # turn (no short-term history yet) and frozen for the turns after it.
    agent_notes_block = ""
    if memory_allowed:
        from conveyor.agents import agent_memory
        if agent_memory.enabled(settings):
            agent_notes_block = agent_memory.session_snapshot(settings, key, new_session=not past)

    def _messages(content, *, has_evidence: bool, may_search: bool) -> list[dict]:
        return (
            [{"role": "system", "content": system_prompt(
                settings,
                has_evidence=has_evidence,
                can_search=may_search,
                worktree_info=worktree_info,
                tools_enabled=use_tools,
                operator_id=_memory_owner,
                memory_query=question,
                memory_allowed=memory_allowed,
                active_skill=active_skill_block,
                agent_name=agent_name,
                agent_instructions=agent_instructions,
                agent_notes=agent_notes_block,
            )}]
            + past
            + [{"role": "user", "content": content}]
        )

    placeholder = await port.reply(msg, "💭 …")

    # A cold process probes every CLI. Start it now so it overlaps the model call.
    # An early return leaves it running (it never raises) and warms the cache.
    deep_task: asyncio.Task[str] | None = None
    if settings is not None and is_time_sensitive(question) and not evidence:
        from conveyor.core import workers
        if not workers.detections_cached():
            deep_task = asyncio.ensure_future(deep_hint(msg.channel, settings))
            _pending_hints.add(deep_task)
            deep_task.add_done_callback(_hint_done)

    tool_messages: list[dict] = []
    if use_tools:
        from handlers.chat_tools import run_tool_loop
        tool_messages = _messages(user_content, has_evidence=bool(evidence), may_search=False)
        try:
            loop_res = await run_tool_loop(msg, port, settings, tool_messages, config, placeholder=placeholder)
        except ChatError as exc:
            return await _chat_tier_failed(msg, port, placeholder, exc)
        except Exception as exc:  # a provider/library error is still a provider failure
            return await _chat_tier_failed(msg, port, placeholder, ChatError(_provider_error_text(exc)))

        if loop_res.confirmation_requested:
            note = loop_res.text.strip() or "已请求确认"
            if placeholder:
                delivered = await _deliver_final(port, msg, placeholder, note)
                if not delivered:
                    await port.send_new(msg, note)
            else:
                await port.send_new(msg, note)
            user_turn = question.strip() or "(sent without text)"
            if reply is not None:
                user_turn += f"\n[about a quoted message: {reply.text.strip()[:200]}]"
            # Short-term memory gets a factual record instead of the bare UI note:
            # remembering just "已请求确认" taught the model to answer later write
            # requests with that text and no tool call (seen live with DeepSeek).
            requested = ", ".join(loop_res.tools_called) or "a write tool"
            memory_note = (
                f"[Called {requested}; the operator must confirm it via the confirmation prompt. "
                "Nothing has executed yet.]"
            )
            if loop_res.text.strip():
                memory_note = f"{loop_res.text.strip()}\n{memory_note}"
            remember(key, user_turn, memory_note, settings.chat_history_turns, settings=settings)
            try:
                from conveyor.agents.chat_session import append_turn
                skip_transcript = getattr(port, "handles_transcript_directly", False)
                append_turn(
                    settings,
                    msg,
                    user_turn,
                    note,
                    kind="chat",
                    mirror_transcript=not skip_transcript,
                )
            except Exception:
                logger.debug("Failed to bridge chat turn to session context", exc_info=True)
            return "answered", None

        buf = loop_res.text
        searched = ""
        search_failed = False
    else:
        async def _stream(messages: list[dict]) -> str:
            buf = ""
            shown = ""
            last_edit = 0.0
            async for chunk in stream_chat(config, messages):
                buf += chunk
                if _held_back(buf.lstrip()):
                    continue  # might be an escalation / search request
                now = time.monotonic()
                view = visible_partial(buf)
                if placeholder and view and view != shown and now - last_edit >= EDIT_INTERVAL_SECONDS:
                    if await port.edit_progress(msg, placeholder, view + " ▍"):
                        shown = view
                    last_edit = now
            return buf

        try:
            buf = await _stream(_messages(user_content, has_evidence=bool(evidence), may_search=can_search))
        except ChatError as exc:
            return await _chat_tier_failed(msg, port, placeholder, exc)
        except Exception as exc:  # a provider/library error is still a provider failure
            return await _chat_tier_failed(msg, port, placeholder, ChatError(_provider_error_text(exc)))

        # One model-requested web search, then a second round with the results.
        searched = ""
        search_failed = False
        query = parse_search(buf) if can_search else None
        if query:
            searched = query
            if placeholder:
                await port.edit_progress(msg, placeholder, f"🔎 搜索：{query} …")
            evidence = await web_evidence(settings, query)
            search_failed = not evidence
            try:
                user_content = build_user_content(
                    settings, question, reply=reply, images=images, evidence=evidence,
                )
            except OSError:
                return "unavailable", None
            if search_failed and isinstance(user_content, str):
                user_content += (
                    "\n\n(Web search returned nothing usable. Answer from what you know and "
                    "say clearly that it is unverified.)"
                )
            try:
                buf = await _stream(_messages(user_content, has_evidence=bool(evidence), may_search=False))
            except ChatError as exc:
                return await _chat_tier_failed(msg, port, placeholder, exc)
            except Exception as exc:  # a provider/library error is still a provider failure
                return await _chat_tier_failed(msg, port, placeholder, ChatError(_provider_error_text(exc)))

    allowed = evidence_urls(evidence) | extract_urls(question)
    if reply is not None:
        allowed |= extract_urls(reply.text)
    tool_evidence = False
    if use_tools:
        all_tool_msgs = getattr(loop_res, "messages", None) or tool_messages
        for m in all_tool_msgs:
            if m.get("role") == "tool" and isinstance(m.get("content"), str):
                allowed |= extract_urls(m["content"])
                if m["content"].startswith("<tool-result"):
                    tool_evidence = True
    checked = check_answer(buf, allowed)
    if checked.escalate:
        if placeholder:
            note = f"（{checked.reason}）" if checked.reason else ""
            await port.edit_progress(msg, placeholder, f"↪️ 这需要动手执行{note}")
        return "escalate", checked
    if not checked.body:
        if placeholder:
            await port.edit_progress(msg, placeholder, "↪️ 没得到有效回答，转交 Codex…")
        return "unavailable", None

    # A READ tool result counts as evidence: the answer is grounded in live local data.
    unverified = (is_time_sensitive(question) and not evidence and not tool_evidence) or search_failed
    # One line per answer so the hallucination guards can be tracked from
    # the logs (how often confidence is low / links get removed).
    logger.info(
        "chat tier answered chat=%s confidence=%s removed_links=%d evidence=%s searched=%s chars=%d",
        key, checked.confidence, checked.removed_links, bool(evidence), bool(searched),
        len(checked.body),
    )
    # Only ask whether an executor can run when a note is actually going to be added.
    needs_deep = checked.confidence == "low" or unverified
    if deep_task is not None:
        if needs_deep:
            deep = await deep_task
        else:
            deep_task.cancel()
            deep = ""
    else:
        deep = await deep_hint(msg.channel, settings) if needs_deep else ""
    final = finalize(checked, time_sensitive_unverified=unverified, deep=deep)
    delivered = bool(placeholder) and await _deliver_final(port, msg, placeholder, final)
    if not delivered:
        await port.send_new(msg, final)
    user_turn = question.strip() or "(sent without text)"
    if reply is not None:
        user_turn += f"\n[about a quoted message: {reply.text.strip()[:200]}]"
    if images:
        user_turn += f"\n[{len(images)} image(s) attached]"
    remember(key, user_turn, checked.body, settings.chat_history_turns, settings=settings)
    try:
        from conveyor.agents.chat_session import append_turn
        skip_transcript = getattr(port, "handles_transcript_directly", False)
        append_turn(
            settings,
            msg,
            user_turn,
            checked.body,
            kind="chat",
            mirror_transcript=not skip_transcript,
        )
    except Exception:
        logger.debug("Failed to bridge chat turn to session context", exc_info=True)
    return "answered", checked


async def _offer_deep(msg: InboundMessage, port: OutboundPort, text: str) -> None:
    if getattr(port, "supports_inline_buttons", False):
        await port.reply_with_buttons(msg, text, [[{"text": "🔍 用 Codex 处理", "callback_data": "deep"}]])
    else:
        await port.reply(msg, text)


async def chat_or_agent(
    msg: InboundMessage,
    port: OutboundPort,
    settings: "Settings",
    runner: "CodexRunner",
    *,
    question: str,
    codex_prompt: str,
    reply: ReplyContext | None = None,
    images: list[tuple[str, str]] | None = None,
    evidence: str = "",
) -> None:
    """Answer on the chat tier when possible, else hand over to Codex."""
    from handlers.jobs import handle_codex_job
    from runner import JobMode

    untrusted = reply is not None or bool(images)
    key = chat_key(msg, settings)
    outcome, checked = await ask_chat(
        msg, port, settings, question=question, reply=reply, images=images, evidence=evidence, runner=runner,
    )
    if outcome == "answered":
        set_last(key, LastRequest(codex_prompt=codex_prompt, confirm=False), settings=settings)
        if checked is not None and checked.confidence == "low":
            await _offer_deep(msg, port, "要让 Codex 用工具深入查一下吗？")
        return
    if outcome == "error":
        # The chat provider failed and the owner has been told why; an agent run is not a silent retry.
        # Bot channels get a button so the owner can still hand the request to an agent on purpose.
        set_last(key, LastRequest(codex_prompt=codex_prompt, confirm=False), settings=settings)
        if getattr(port, "supports_inline_buttons", False):
            await _offer_deep(msg, port, "对话模型这次没回上来。要直接交给执行者处理吗？")
        return
    if outcome == "escalate" and untrusted:
        # The model read someone else's content; do not let that start an
        # agent job without the operator saying so.
        set_last(key, LastRequest(codex_prompt=codex_prompt, confirm=True), settings=settings)
        await _offer_deep(msg, port, "这件事需要在服务器上动手。确认交给 Codex 执行吗？发 /deep 确认。")
        return
    if is_destructive_request(codex_prompt):
        from handlers.tools.runner import _request_confirmation
        await _request_confirmation(msg, port, settings, "pi.destructive_task", codex_prompt)
        return
    await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=codex_prompt)


async def handle_deep(
    msg: InboundMessage,
    port: OutboundPort,
    runner: "CodexRunner",
    *,
    settings: "Settings" | None = None,
) -> None:
    """``/deep``: re-run the last chat-tier request on the Codex agent."""
    from handlers.jobs import handle_codex_job
    from runner import JobMode

    last = pop_last(chat_key(msg, settings), settings=settings)
    if last is None:
        await port.reply(msg, "没有可以深入的上一个问题。直接发问题，或用 /run <任务>。")
        return
    if is_destructive_request(last.codex_prompt):
        # /deep confirms handing the request to the agent, not a deletion.
        from handlers.tools.runner import _request_confirmation
        await _request_confirmation(
            msg, port, settings or runner.settings, "pi.destructive_task", last.codex_prompt)
        return
    await handle_codex_job(msg, port, runner, mode=JobMode.RUN, prompt=last.codex_prompt)


async def handle_chat_clear(
    msg: InboundMessage,
    port: OutboundPort,
    settings: "Settings",
) -> None:
    """``/chat_clear``: reset conversation history for this chat."""
    reset(chat_key(msg, settings), settings=settings)
    from conveyor.agents import agent_context
    from conveyor.agents import agent_conversations
    if agent_context.enabled(settings):
        ctx = agent_context.for_request(settings, msg.channel, msg.chat_id, msg.operator_id)
        conversation = agent_conversations.current(settings, msg.channel, msg.chat_id,
                                                   msg.operator_id, ctx.agent_id)
        if conversation:
            from conveyor.core.transcript_store import get_transcript_store
            from conveyor.agents.chat_session import clear_session
            clear_session(settings, msg)
            get_transcript_store(settings).append(
                agent_conversations.transcript_id(conversation), "assistant",
                "本会话上下文已清空。", kind="context_reset",
                channel="web", operator_id="web-console",
                source_chat_id=conversation["transport_chat_id"],
                metadata={"origin_channel": msg.channel},
            )
    await port.reply(msg, "🧹 本会话上下文已清空，历史记录保留。")
