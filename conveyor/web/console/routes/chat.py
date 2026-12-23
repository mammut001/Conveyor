"""Chat, chat history, tasks, and chat action routes for the Web Console."""
from __future__ import annotations

import os
import uuid
from http import HTTPStatus
from typing import Any

from channel.types import InboundMessage
from conveyor.web.console.outbound import WebOutbound
from runner import JobMode


def _get_chat_history(handler: Any, query: dict[str, list[str]]) -> None:
    session_id = str((query.get("session_id") or [""])[0]).strip()
    if not session_id:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "session_id is required"})
        return
    from conveyor.agents import supervisor_service as sup_svc
    if sup_svc.is_supervisor_session_id(session_id):
        settings = getattr(handler.server.control, "settings", None)
        if settings is None:
            from conveyor.core.config import load_runtime_settings
            try:
                settings = load_runtime_settings()
            except Exception:
                settings = None
        if not sup_svc.is_enabled(settings):
            handler._json(HTTPStatus.CONFLICT, {
                "error": "项目功能还没有打开（需要在服务端设置 CONVEYOR_AGENT_SUPERVISOR_ENABLED=true）",
                "code": "agent_supervisor_disabled",
            })
            return
        binding = sup_svc.resolve_supervisor_chat_session(settings, session_id)
        if binding is None:
            handler._json(HTTPStatus.NOT_FOUND, {
                "error": "找不到这个项目会话",
                "code": "session_not_found",
            })
            return
        session_id = binding["session_id"]
    from conveyor.web.web_chat import build_history
    # Unknown (e.g. brand-new, not yet persisted) sessions are simply empty.
    session = handler.server.control.get_session(session_id)
    hist_settings = getattr(handler.server.control, "settings", None)
    handler._json(HTTPStatus.OK, {
        "session_id": session_id,
        "messages": build_history(session, settings=hist_settings, session_id=session_id),
    })


def _post_chat(handler: Any, body: Any) -> None:
    raw_message = body.get("message")
    message = str(raw_message or "").strip() if isinstance(raw_message, str) else ""
    if not message or len(message) > 8_000:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "message must be 1-8000 characters"})
        return
    requested_session_id = str(body.get("session_id") or "")
    from conveyor.agents import supervisor_service as sup_svc
    is_sup_session = sup_svc.is_supervisor_session_id(requested_session_id)
    if is_sup_session:
        sup_settings = getattr(handler.server.control, "settings", None)
        if sup_settings is None:
            from conveyor.core.config import load_runtime_settings
            try:
                sup_settings = load_runtime_settings()
            except Exception:
                sup_settings = None
        if not sup_svc.is_enabled(sup_settings):
            handler._json(HTTPStatus.CONFLICT, {
                "error": "项目功能还没有打开（需要在服务端设置 CONVEYOR_AGENT_SUPERVISOR_ENABLED=true）",
                "code": "agent_supervisor_disabled",
            })
            return
    from conveyor.web.web_chat import WEB_CHAT_PREFIX, resolve_or_create_session
    session_info = resolve_or_create_session(
        handler.server.control, requested_session_id, new_prefix=WEB_CHAT_PREFIX,
    )
    if not session_info:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid session_id"})
        return
    channel, operator_id, source_chat_id, durable_session_id = session_info
    if channel != "web":
        # Tool confirmations from web chat are only decidable for
        # web-channel sessions; don't act as a Telegram/Feishu chat.
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "web chat only supports web sessions"})
        return

    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()

    from handlers.chat import chat_enabled
    if is_sup_session or source_chat_id.startswith("supwt-"):
        if not chat_enabled(settings):
            handler._feature_off("chat_disabled")
            return
    else:
        from conveyor.automation.overnight_chat import route as nightly_route
        nightly_control = os.getenv('CONVEYOR_NIGHTLY_CONTROL') == '1' and nightly_route(message) is not None
        from conveyor.agents import chat_intents, goal_loop
        chat_intent_hit = chat_intents.has_pending_or_detected_intent(
            settings, durable_session_id, message,
        )
        if (
            not chat_enabled(settings)
            and not nightly_control
            and not goal_loop.is_goal_command(message)
            and not chat_intent_hit
        ):
            handler._feature_off("chat_disabled")
            return

    msg = InboundMessage(
        channel=channel, operator_id=operator_id, chat_id=source_chat_id,
        message_id=uuid.uuid4().hex, text=message, chat_type="p2p",
    )
    handler._handle_chat_stream(msg, settings, durable_session_id, message)
    return


def _post_tasks(handler: Any, body: Any) -> None:
    prompt = str(body.get("prompt") or "").strip()
    if not prompt or len(prompt) > 8_000:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "prompt must be 1-8000 characters"})
        return
    requested_session_id = str(body.get("session_id") or "")
    from conveyor.agents import supervisor_service as sup_svc
    if sup_svc.is_supervisor_session_id(requested_session_id):
        sup_settings = getattr(handler.server.control, "settings", None)
        if sup_settings is None:
            from conveyor.core.config import load_runtime_settings
            try:
                sup_settings = load_runtime_settings()
            except Exception:
                sup_settings = None
        if not sup_svc.is_enabled(sup_settings):
            handler._json(HTTPStatus.CONFLICT, {
                "error": "项目功能还没有打开（需要在服务端设置 CONVEYOR_AGENT_SUPERVISOR_ENABLED=true）",
                "code": "agent_supervisor_disabled",
            })
            return
        handler._json(HTTPStatus.CONFLICT, {
            "error": "这是项目的工作目录，请在「项目」里派发任务",
            "code": "supervisor_session_read_only",
        })
        return
    from conveyor.web.web_chat import resolve_or_create_session
    session_info = resolve_or_create_session(handler.server.control, requested_session_id)
    if not session_info:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid session_id"})
        return
    channel, operator_id, source_chat_id, durable_session_id = session_info
    mode = JobMode.FIX if body.get("mode") == "fix" else JobMode.RUN
    msg = InboundMessage(
        channel=channel, operator_id=operator_id, chat_id=source_chat_id,
        message_id=uuid.uuid4().hex, text=prompt, chat_type="p2p",
    )
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    outbound = WebOutbound(
        settings, durable_session_id,
        is_codex=(mode == JobMode.FIX), prompt=prompt,
    )
    # Store the session and the owner's question before the model
    # call: a provider failure then leaves the question and the
    # Chinese reason in the transcript instead of a lost session.
    outbound.persist_request(msg)
    if body.get("execution_only") is True:
        # Explicit chat-to-task handoff: do not send the same request
        # through the chat model a second time.
        task_call = handler._submit_job(
            msg, outbound, handler.server.control.runner,
            mode=mode, prompt=prompt, wait=False,
        )
    else:
        task_call = handler._handle_task(
            msg, outbound, settings, handler.server.control.runner, mode, prompt,
        )
    ok, message, job = handler._await(task_call)
    handler._json(HTTPStatus.ACCEPTED if ok else HTTPStatus.CONFLICT, {
        "ok": ok, "message": message, "job_id": job.id if job else None,
        "session_id": durable_session_id,
    })


def _post_chat_actions(handler: Any, body: Any) -> None:
    # Only trust action_id from client; payload and execution live server-side.
    action_id = str(body.get("action_id") or "") if isinstance(body, dict) else ""
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    from conveyor.agents.chat_intents import execute_action
    status, payload = execute_action(handler.server, settings, action_id)
    handler._json(status, payload)


def handle_get(handler: Any, path: str, query: dict[str, list[str]]) -> bool:
    if path == "/api/chat/history":
        _get_chat_history(handler, query)
        return True
    return False


def handle_post(handler: Any, path: str, body: Any) -> bool:
    if path == "/api/chat":
        _post_chat(handler, body)
        return True
    if path == "/api/tasks":
        _post_tasks(handler, body)
        return True
    if path == "/api/chat/actions":
        _post_chat_actions(handler, body)
        return True
    return False
