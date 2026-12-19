#!/usr/bin/env python3
"""Authenticated lightweight HTTP/SSE server for the Conveyor Web Console."""
from __future__ import annotations

import argparse
import asyncio
import gzip
import hmac
import ipaddress
import json
import logging
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from channel.types import InboundMessage
from conveyor.core.config import load_runtime_settings
from handlers.job_queue import get_job_queue
from handlers.jobs import submit_codex_job
from conveyor.core.logging_setup import configure_logging
from conveyor.core.redaction import redact_text
from runner import CodexRunner, JobMode, create_runtime_runner
from conveyor.agents.agents import AgentError
from conveyor.desktop.live_screen import LiveScreen, LiveScreenError
from conveyor.web.web_control import WebControl
from conveyor.core.transcript_store import session_identity

logger = logging.getLogger("conveyor.web")
MAX_BODY_BYTES = 65_536


def _int_env_or(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Ignoring non-numeric %s=%r", name, raw)
        return default

# Newest messages returned by GET /api/sessions/<id> (polled by the page).
SESSION_DETAIL_MESSAGE_LIMIT = 200
STATIC_ROOT = Path(__file__).resolve().parents[2] / "web" / "dist"
_COMPRESSIBLE_CONTENT_TYPES = frozenset({
    "application/javascript",
    "application/json",
    "image/svg+xml",
    "application/manifest+json",
})
_STATIC_GZIP_CACHE_MAX = 64
_STATIC_GZIP_CACHE: dict[tuple[str, int], bytes] = {}
_STATIC_GZIP_LOCK = threading.Lock()


def _is_compressible_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type.startswith("text/") or media_type in _COMPRESSIBLE_CONTENT_TYPES

# 409 answers for features that are switched off in the configuration, by
# their machine-readable ``code``. Keep the ``error`` texts as they are: the
# web console still recognises them.
FEATURE_OFF_ERRORS = {
    "agents_disabled": "agents are disabled (set CONVEYOR_AGENTS_ENABLED=true)",
    "memory_disabled": "memory is disabled (set CONVEYOR_MEMORY_V2=1 or CONVEYOR_LONG_TERM_MEMORY=true)",
    "memory_v2_required": "memory editing requires CONVEYOR_MEMORY_V2=1",
    "skills_disabled": "skills are disabled (set CONVEYOR_SKILLS_ENABLED=true)",
    "mcp_disabled": "MCP connectors are disabled (set CONVEYOR_MCP_ENABLED=true)",
    "approval_inbox_disabled": "approval inbox is disabled (set CONVEYOR_APPROVAL_INBOX_ENABLED=true)",
    "routines_disabled": "routines are disabled (set CONVEYOR_ROUTINES_ENABLED=true)",
    "webhooks_disabled": "webhooks are disabled (set CONVEYOR_WEBHOOKS_ENABLED=true and CONVEYOR_ROUTINES_ENABLED=true)",
    "chat_disabled": "chat tier is disabled (set CONVEYOR_CHAT_MODE and CONVEYOR_CHAT_*)",
}


class WebOutbound:
    """Outbound port for Web Console requests.

    Routes replies to TranscriptStore (for browser chat UI persistence)
    and emits real-time events via emit_event.
    """

    supports_inline_buttons = False
    supports_attachments = False
    wait_for_job = False

    def __init__(
        self,
        settings: Any = None,
        durable_session_id: str = "",
        *,
        is_codex: bool = False,
        prompt: str = "",
    ) -> None:
        self.settings = settings
        self.durable_session_id = durable_session_id
        self.is_codex = is_codex
        self.prompt = prompt
        self.last_job: Any = None
        self.turn_id = uuid.uuid4().hex
        self._delivered_final = False
        self._user_persisted = False
        self.handles_transcript_directly = True

    def on_job_submitted(self, job: Any) -> None:
        self.last_job = job

    def persist_request(self, msg: InboundMessage, text: str | None = None) -> None:
        """Store the session row and the owner's message before any model call.

        A failed model call must not lose the owner's question: once the request
        is accepted the session exists, so the transcript keeps the question and
        the failure reason after a reload instead of 404-ing.
        """
        if self._user_persisted or not self.settings or not self.durable_session_id:
            return
        user_text = (text if text is not None else (self.prompt or msg.text)) or ""
        if not user_text.strip():
            return
        try:
            from conveyor.core.transcript_store import get_transcript_store
            get_transcript_store(self.settings).append(
                self.durable_session_id, "user", user_text, kind="chat",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
            self._user_persisted = True
        except Exception:
            logger.exception("Failed to persist web task request to TranscriptStore")

    def note_provider_failure(self, msg: InboundMessage, text: str) -> None:
        """Keep the question plus a plain-Chinese reason when the model call failed.

        The 提问 request is accepted (202) before the model answers, so the
        session detail must show what failed; otherwise the owner reloads into a
        session that does not exist and the question is gone.
        """
        if not self.settings or not self.durable_session_id:
            return
        self.persist_request(msg)
        if self._delivered_final or not text:
            return
        self._delivered_final = True
        try:
            from conveyor.core.transcript_store import get_transcript_store
            get_transcript_store(self.settings).append(
                self.durable_session_id, "assistant", text, kind="error",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
        except Exception:
            logger.exception("Failed to persist web task failure to TranscriptStore")

    def record_task_turn(self, msg: InboundMessage, job_id: str, user_text: str, assistant_text: str) -> None:
        """Keep a finished task run's request and final answer in the session transcript."""
        if not self.settings or not self.durable_session_id:
            return
        from conveyor.core.transcript_store import get_transcript_store
        store = get_transcript_store(self.settings)
        if self._user_persisted:
            # The request was stored when it was accepted; only the answer is new.
            store.append(
                self.durable_session_id, "assistant", assistant_text or "",
                job_id=job_id, kind="codex", channel=msg.channel,
                operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
            return
        store.append_turn(
            self.durable_session_id, user_text or "", assistant_text or "",
            job_id=job_id, kind="codex", channel=msg.channel,
            operator_id=msg.operator_id, source_chat_id=msg.chat_id,
        )

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        if text in ("💭 …", "⏳ 收到，处理中...", "⏳ 收到, 处理中..."):
            return "web-placeholder"
        if self.is_codex:
            return "web-reply"
        self._persist_turn(msg, text, kind="chat")
        return "web-reply"

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        if self.is_codex:
            return "web-event"
        self._persist_turn(msg, text, kind="chat")
        return "web-event"

    async def edit_progress(self, msg: InboundMessage, _placeholder_id: str, text: str) -> bool:
        if self.is_codex:
            return True
        # Streaming chunk: ends with " ▍" or is intermediate search status
        if text.endswith(" ▍") or text.startswith("🔎 搜索：") or text.startswith("↪️"):
            clean = text[:-2].strip() if text.endswith(" ▍") else text
            if self.settings:
                try:
                    from conveyor.agents.agent_events import emit_event
                    emit_event(
                        self.settings,
                        "assistant.delta",
                        self.turn_id,
                        {"text": clean},
                        session_id=msg.chat_id,
                    )
                except Exception:
                    logger.debug("Could not emit assistant.delta", exc_info=True)
            return True
        # Final answer delivered via edit_progress
        self._persist_turn(msg, text, kind="chat")
        return True

    async def reply_with_buttons(self, msg: InboundMessage, text: str, _buttons: list[list[dict]]) -> str | None:
        return await self.reply(msg, text)

    async def send_image(self, _chat_id: str, _image_path: str, *, caption: str | None = None) -> None:
        return None

    def _persist_turn(self, msg: InboundMessage, text: str, *, kind: str = "chat") -> None:
        if self._delivered_final or not self.settings or not self.durable_session_id:
            return
        self._delivered_final = True
        user_text = self.prompt or msg.text
        try:
            from conveyor.core.transcript_store import get_transcript_store
            store = get_transcript_store(self.settings)
            if self._user_persisted:
                store.append(
                    self.durable_session_id, "assistant", text, kind=kind,
                    channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
                )
            else:
                store.append_turn(
                    self.durable_session_id,
                    user_text,
                    text,
                    channel=msg.channel,
                    operator_id=msg.operator_id,
                    source_chat_id=msg.chat_id,
                    kind=kind,
                )
        except Exception:
            logger.exception("Failed to persist web turn to TranscriptStore")
        try:
            from conveyor.agents.agent_events import emit_event
            emit_event(
                self.settings,
                "assistant.completed",
                self.turn_id,
                {"text": text},
                session_id=msg.chat_id,
            )
        except Exception:
            logger.debug("Failed to emit assistant.completed", exc_info=True)


class AuthFailureLimiter:
    """Per-address limiter for failed bearer-token attempts.

    The console has one shared token and no per-user identity, so a wrong
    token is rejected immediately and repeated failures from one address are
    answered with 429 instead. Every failure is logged, which the previous
    gate did not do at all.
    """

    def __init__(self, *, max_failures: int = 20, window_seconds: float = 300.0) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_seconds = max(1.0, float(window_seconds))
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        kept = [t for t in self._failures.get(key, ()) if now - t < self.window_seconds]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)
        return kept

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return len(self._recent(key, now)) >= self.max_failures

    def record_failure(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            recent = self._recent(key, now)
            recent.append(now)
            self._failures[key] = recent
            return len(recent)

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class WebConsoleServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], *,
                 control: WebControl, loop: asyncio.AbstractEventLoop, token: str) -> None:
        super().__init__(address, handler)
        self.control = control
        self.loop = loop
        self.token = token
        self.auth_limiter = AuthFailureLimiter(
            max_failures=_int_env_or("CONVEYOR_WEB_AUTH_MAX_FAILURES", 20),
            window_seconds=_int_env_or("CONVEYOR_WEB_AUTH_WINDOW_SECONDS", 300),
        )
        # Controls without settings (tests, minimal embeds) get a disabled screen.
        self.live_screen = LiveScreen(getattr(control, "settings", None))
        # Screens of agents that have their own desktop, created on first use.
        self._agent_screens: dict[str, LiveScreen] = {}
        self._agent_screens_lock = threading.Lock()
        self._active_routine_runs: set[int] = set()
        self._hook_last_accepted: dict[str, float] = {}
        self._rate_limit_lock = threading.Lock()
        # Lazily initialize workflow schemas once per server, not on each UI poll.
        # Individual store operations still open per-request SQLite connections.
        self._workflow_store_lock = threading.Lock()
        self._workflow_store: Any | None = None
        # G4 startup sweep: orphaned credential-bearing profiles are deleted.
        if (__import__("os").environ.get("CONVEYOR_BROWSER_AUTH_SESSIONS") == "1"
                and getattr(control, "settings", None) is not None
                and getattr(control.settings, "codex_memory_root", None)):
            from conveyor.browser.browser_auth_sessions import manager_for
            manager_for(control.settings)

    def workflow_store(self) -> Any:
        with self._workflow_store_lock:
            if self._workflow_store is None:
                from conveyor.automation.durable_workflows import WorkflowStore
                self._workflow_store = WorkflowStore(self.control.settings)
            return self._workflow_store


    def screen_for(self, agent_id: str) -> LiveScreen | None:
        """The screen an agent's Computer tab shows; None for an unknown agent.

        An agent with its own desktop gets that display and its own takeover
        scope. Every other agent, and no agent at all, is the host's desktop.
        """
        from conveyor.agents import agents

        settings = getattr(self.control, "settings", None)
        if not agent_id or not agents.enabled(settings):
            return self.live_screen
        agent = agents.AgentStore(settings).get(agent_id)
        if agent is None or agent["archived"]:
            return None
        display = agent["display"]
        if display is None or not agents.desktops_enabled(settings):
            return self.live_screen
        key = f"{agent_id}:{display}"
        with self._agent_screens_lock:
            screen = self._agent_screens.get(key)
            if screen is None:
                screen = LiveScreen(
                    settings, display=f":{display}",
                    xauthority=str(agents.client_xauthority_path()),
                    scope=agents.takeover_scope(agent_id),
                )
                self._agent_screens[key] = screen
            return screen

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError)):
            logger.debug("Web client disconnected: %s", client_address[0])
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        try:
            from conveyor.agents import supervisor_service
            supervisor_service.stop_server_worker(self)
        except Exception:
            logger.debug("Supervisor worker stop during server_close failed", exc_info=True)
        super().server_close()


class WebConsoleHandler(BaseHTTPRequestHandler):
    server_version = "Conveyor"
    sys_version = ""
    server: WebConsoleServer
    protocol_version = "HTTP/1.1"

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        # Every open page polls the API every few seconds; logging each successful
        # read at INFO filled about 95% of this service's journal lines. Keep
        # writes, errors and page loads at INFO, push successful API reads to DEBUG.
        status = getattr(code, "value", code)
        path = getattr(self, "path", "")
        if (getattr(self, "command", "") in ("GET", "HEAD")
                and path.startswith("/api/")
                and str(status) in ("200", "204", "304")):
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug("%s \"%s\" %s %s", self.client_address[0],
                             self.requestline, status, size)
            return
        super().log_request(code, size)

    def log_message(self, fmt: str, *args: Any) -> None:
        # A live screen viewer polls several times a second; keep the journal usable.
        if getattr(self, "path", "").startswith(("/api/screen/frame", "/api/screen/input")):
            return
        logger.info("%s %s", self.client_address[0], fmt % args)

    def _headers(self, status: int, content_type: str, length: int | None = None,
                 extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_type.startswith("application/json"):
            cache_control = "no-store"
        elif content_type.startswith("text/html"):
            # The HTML points at hashed assets. Revalidate it on every reload
            # so a production rollout cannot leave the operator on an old UI.
            cache_control = "no-cache"
        else:
            cache_control = "public, max-age=31536000, immutable"
        if any(k.lower() == "cache-control" for k, _ in extra_headers or []):
            cache_control = ""
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        if length is not None:
            self.send_header("Content-Length", str(length))
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()

    def _accepts_gzip(self) -> bool:
        headers = getattr(self, "headers", None)
        if headers is None:
            return False
        get_all = getattr(headers, "get_all", None)
        if callable(get_all):
            values = get_all("Accept-Encoding") or []
        else:
            values = [
                str(v)
                for k, v in headers.items()
                if str(k).lower() == "accept-encoding" and v
            ]
        for item in ",".join(values).split(","):
            parts = [p.strip() for p in item.split(";") if p.strip()]
            if not parts or parts[0].lower() != "gzip":
                continue
            q = 1.0
            for param in parts[1:]:
                if "=" in param:
                    key, val = param.split("=", 1)
                    if key.strip().lower() == "q":
                        try:
                            q = float(val.strip())
                        except ValueError:
                            q = 0.0
            return q > 0.0
        return False

    def _json(self, status: int, value: Any, extra_headers: list[tuple[str, str]] | None = None) -> None:
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = list(extra_headers) if extra_headers else None
        if len(data) >= 1024 and self._accepts_gzip():
            data = gzip.compress(data, compresslevel=5, mtime=0)
            headers = [*(headers or []), ("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")]
        self._headers(status, "application/json; charset=utf-8", len(data), extra_headers=headers)
        self.wfile.write(data)

    def _feature_off(self, code: str) -> None:
        """Answer 409 for a feature that is switched off in the configuration."""
        self._json(HTTPStatus.CONFLICT, {"error": FEATURE_OFF_ERRORS[code], "code": code})

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        prefix = "Bearer "
        supplied = header[len(prefix):] if header.startswith(prefix) else ""
        return bool(supplied) and hmac.compare_digest(supplied, self.server.token)

    def _drain_body(self) -> None:
        if "Transfer-Encoding" in self.headers:
            self.close_connection = True
            return
        cl_header = self.headers.get("Content-Length")
        if cl_header is None:
            return
        try:
            length = int(cl_header.strip())
        except ValueError:
            self.close_connection = True
            return
        if length == 0:
            return
        if 1 <= length <= MAX_BODY_BYTES:
            try:
                data = self.rfile.read(length)
                if len(data) < length:
                    self.close_connection = True
            except Exception:
                self.close_connection = True
        else:
            self.close_connection = True

    def _require_auth(self) -> bool:
        client = self.client_address[0] if self.client_address else "unknown"
        limiter = getattr(self.server, "auth_limiter", None)
        if limiter is not None and limiter.blocked(client):
            self._drain_body()
            logger.warning("auth blocked: too many failed attempts client=%s path=%s", client, self.path)
            self._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "too many failed attempts"},
                extra_headers=[("Retry-After", str(int(limiter.window_seconds)))],
            )
            return False
        if self._authorized():
            if limiter is not None:
                limiter.clear(client)
            return True
        self._drain_body()
        attempts = limiter.record_failure(client) if limiter is not None else 0
        logger.warning("auth failed client=%s path=%s attempts=%d", client, self.path, attempts)
        self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        return False

    def _body(self) -> dict[str, Any] | None:
        if "Transfer-Encoding" in self.headers:
            self.close_connection = True
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid content length"})
            return None
        cl_header = self.headers.get("Content-Length")
        if cl_header is None or not cl_header.strip():
            # Bodiless POST (e.g. fetch without body, curl -X POST): treat as {}.
            return {}
        try:
            length = int(cl_header.strip())
        except ValueError:
            self.close_connection = True
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid content length"})
            return None
        if length == 0:
            return {}
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid request body size"})
            return None
        try:
            value = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
            return None
        if not isinstance(value, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "json object required"})
            return None
        return value

    def _await(self, coro: Any, timeout: float = 30.0) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self.server.loop)
        return future.result(timeout=timeout)

    @staticmethod
    def _segments(path: str) -> list[str]:
        return [unquote(part) for part in path.strip("/").split("/") if part]

    @classmethod
    def _is_api_path(cls, path: str) -> bool:
        """True for anything the router will treat as an /api/ route.

        Routing matches on decoded segments, so the auth gate must too:
        "/%61pi/jobs/q1" and "//api/jobs/q1" reach the same handlers as
        "/api/jobs/q1" but slipped past a raw ``startswith("/api/")`` check.
        """
        if path.startswith("/api/"):
            return True
        parts = cls._segments(path)
        return bool(parts) and parts[0].lower() == "api"

    def _memory_owner(self, settings: Any, agent_id: str) -> str | None:
        """Whose memory a console request is about; answers 404 for an unknown agent.

        No agent, or the default one, is the operator's own store.
        """
        from conveyor.agents import agents
        from personal_tools import long_term_memory as ltm

        # Omitted selection is the authenticated console's default agent.
        # Nondefault agents still require an explicit, verified agent ID.
        if not agent_id or agent_id == agents.DEFAULT_AGENT_ID or not agents.enabled(settings):
            return ltm.WEB_OPERATOR
        agent = agents.AgentStore(settings).get(agent_id)
        if agent is None or agent["archived"]:
            self._json(HTTPStatus.NOT_FOUND, {"error": "agent not found"})
            return None
        return ltm.agent_owner(agent_id)

    def _agents_on(self) -> bool:
        """True when agents are enabled; otherwise answer 409."""
        from conveyor.agents import agents
        if agents.enabled(getattr(self.server.control, "settings", None)):
            return True
        self._feature_off("agents_disabled")
        return False

    def _memory_settings(self) -> Any:
        """Settings when long-term memory is on; otherwise answer 409 and return None."""
        settings = getattr(self.server.control, "settings", None)
        if settings is None:
            from conveyor.core.config import load_runtime_settings
            settings = load_runtime_settings()
        if not (getattr(settings, "long_term_memory_enabled", False) or getattr(settings, "memory_v2_enabled", False)):
            self._feature_off("memory_disabled")
            return None
        return settings

    def _agent_notes_route(self, method: str, parts: list[str], query: dict[str, list[str]],
                           body: dict[str, Any] | None = None) -> bool:
        """/api/memory/notes[/<id>]: the owner's view of the agent's own notes.

        Returns False when the path is not a notes route. Every error the owner
        can see is Chinese and carries a machine-readable ``code``.
        """
        if parts[:3] != ["api", "memory", "notes"] or len(parts) > 4:
            return False
        from conveyor.agents import agent_memory
        settings = getattr(self.server.control, "settings", None)
        if settings is None:
            from conveyor.core.config import load_runtime_settings
            settings = load_runtime_settings()
        if not agent_memory.enabled(settings):
            self._json(HTTPStatus.CONFLICT, {"error": agent_memory.MESSAGES["disabled"],
                                             "code": "agent_notes_disabled"})
            return True
        body = body or {}
        status_for = {"not_found": HTTPStatus.NOT_FOUND, "notes_full": HTTPStatus.CONFLICT,
                      "duplicate": HTTPStatus.CONFLICT}
        try:
            if len(parts) == 3 and method == "GET":
                scope = (query.get("scope") or [agent_memory.GLOBAL_SCOPE])[0]
                self._json(HTTPStatus.OK, agent_memory.api_list(settings, scope))
            elif len(parts) == 3 and method == "POST":
                scope = body.get("scope", agent_memory.GLOBAL_SCOPE)
                note = agent_memory.add_note(settings, scope, body.get("text"), "owner")
                self._json(HTTPStatus.CREATED, {"ok": True, "note": note})
            elif len(parts) == 4 and method in ("PUT", "DELETE"):
                if not parts[3].isdigit():
                    raise agent_memory.AgentMemoryError("invalid_id")
                if method == "PUT":
                    note = agent_memory.replace_note(settings, int(parts[3]), body.get("text"), "owner")
                    self._json(HTTPStatus.OK, {"ok": True, "note": note})
                elif agent_memory.remove_note(settings, int(parts[3])):
                    self._json(HTTPStatus.OK, {"ok": True, "deleted": int(parts[3])})
                else:
                    raise agent_memory.AgentMemoryError("not_found")
            else:
                self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "不支持这个操作", "code": "method_not_allowed"})
        except agent_memory.AgentMemoryError as exc:
            self._json(status_for.get(exc.code, HTTPStatus.BAD_REQUEST),
                       {"error": exc.message_zh, "code": exc.code})
        except (OSError, sqlite3.Error):
            logger.warning("agent notes API failed", exc_info=True)
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "笔记暂时读写不了，请稍后再试",
                                                        "code": "storage_unavailable"})
        return True

    def _skills_settings(self) -> Any:
        """Settings when skills library is on; otherwise answer 409 and return None."""
        settings = getattr(self.server.control, "settings", None)
        if settings is None:
            from conveyor.core.config import load_runtime_settings
            settings = load_runtime_settings()
        if not getattr(settings, "skills_enabled", False):
            self._feature_off("skills_disabled")
            return None
        return settings

    def _mcp_settings(self) -> Any:
        """Settings when MCP connectors are on; otherwise answer 409 and return None."""
        settings = getattr(self.server.control, "settings", None)
        if settings is None:
            from conveyor.core.config import load_runtime_settings
            settings = load_runtime_settings()
        if not getattr(settings, "mcp_enabled", False):
            self._feature_off("mcp_disabled")
            return None
        return settings

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/health":
            self._json(HTTPStatus.OK, {"ok": True, "service": "conveyor-web", "schema_version": 1})
            return
        if path == "/manifest.webmanifest":
            self._manifest()
            return
        if path == "/sw.js":
            from conveyor.web.web_push import enabled as pwa_enabled
            if not pwa_enabled(getattr(self.server.control, "settings", None)):
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
        if self._is_api_path(path) and not self._require_auth():
            return
        if path == "/api/conversations":
            from conveyor.web.web_agent_conversations_api import list_recent
            list_recent(self)
            return
        if path == "/api/agent-conversations":
            from conveyor.web.web_agent_conversations_api import get
            get(self, parse_qs(parsed.query))
            return
        if path.startswith("/api/agent-screens"):
            from conveyor.web import web_agent_screens_api
            if web_agent_screens_api.get(self, path, parse_qs(parsed.query)):
                return
        if path == "/api/push/config":
            from conveyor.web.web_push import api_get
            api_get(self)
            return
        if path == "/api/subagents":
            from conveyor.agents import subagents_api
            if subagents_api.get(self, path):
                return
        if path == "/api/egress":
            from conveyor.browser.egress_proxy import status
            self._json(HTTPStatus.OK, status(getattr(self.server.control, "settings", None)))
            return
        if path == "/api/secrets":
            from conveyor.web.web_secrets_api import dispatch
            if dispatch(self, "GET", path):
                return
        if path == "/api/hooks" or path.startswith("/api/hooks/"):
            from conveyor.automation import event_triggers
            if event_triggers.api_get(self, path):
                return
        query = parse_qs(parsed.query)
        parts = self._segments(path)
        try:
            if path.startswith("/api/browser/"):
                from conveyor.browser import browser_g5_api
                if browser_g5_api.get(self, path):
                    return
                if __import__("os").environ.get("CONVEYOR_BROWSER_AUTH_SESSIONS") == "1":
                    from conveyor.browser import browser_auth_api
                    if browser_auth_api.get(self, path):
                        return
                if __import__("os").environ.get("CONVEYOR_BROWSER_AUTOFILL_LOGIN") == "1":
                    from conveyor.browser import browser_login_api
                    if browser_login_api.get(self, path):
                        return
                from conveyor.browser import browser_approvals_admin
                if browser_approvals_admin.get(self, path, query):
                    return
            if path == "/api/workflows" or (len(parts) == 3 and parts[:2] == ["api", "workflows"]):
                settings = self.server.control.settings
                if not getattr(settings, "workflows_enabled", False):
                    self._json(HTTPStatus.CONFLICT, {"error": "workflows are disabled"})
                    return
                from conveyor.automation.durable_workflows import WorkflowNotFound
                store = self.server.workflow_store()
                if path == "/api/workflows":
                    self._json(HTTPStatus.OK, {"items": store.list()})
                else:
                    try:
                        self._json(HTTPStatus.OK, store.get(parts[2]))
                    except WorkflowNotFound:
                        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            elif path == "/api/system/status":
                self._json(HTTPStatus.OK, self.server.control.system_status())
            elif path == "/api/config/provider":
                self._json(HTTPStatus.OK, self.server.control.provider_config())
            elif path == "/api/config/intent-decider":
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                from conveyor.agents.intent_decider import get_intent_decider_config
                self._json(HTTPStatus.OK, get_intent_decider_config(settings))
            elif path == "/api/config/provider/models":
                from conveyor.core.provider_config import fetch_provider_models, ProviderModelsError
                try:
                    models = fetch_provider_models(self.server.control.settings)
                    self._json(HTTPStatus.OK, {"models": models})
                except ProviderModelsError as exc:
                    self._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": str(exc)})
                except Exception as exc:
                    logger.exception("Failed to fetch provider models")
                    self._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": "获取模型列表失败"})
            elif path == "/api/sessions":
                self._json(HTTPStatus.OK, {"sessions": self.server.control.list_sessions()})
            elif len(parts) == 3 and parts[:2] == ["api", "sessions"]:
                # The page polls this; a long session would otherwise grow every poll forever.
                item = self.server.control.get_session(parts[2], message_limit=SESSION_DETAIL_MESSAGE_LIMIT)
                self._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})
            elif path == "/api/jobs":
                limit = int((query.get("limit") or ["100"])[0])
                self._json(HTTPStatus.OK, {"jobs": self.server.control.list_jobs(limit)})
            elif len(parts) == 3 and parts[:2] == ["api", "jobs"]:
                item = self.server.control.get_job(parts[2])
                self._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "events":
                after = int((query.get("after") or ["0"])[0])
                self._json(HTTPStatus.OK, {"events": self.server.control.events(parts[2], after)})
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "diff":
                item = self._await(self.server.control.diff(parts[2]))
                self._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})
            elif path == "/api/approvals":
                self._json(HTTPStatus.OK, {"approvals": self.server.control.list_approvals()})
            elif path == "/api/approval-inbox":
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "approval_inbox_enabled", False):
                    self._feature_off("approval_inbox_disabled")
                    return
                from conveyor.channels import approval_inbox
                items = approval_inbox.list_items(settings, self.server.control)
                counts = {
                    "total": len(items),
                    "chat": sum(1 for it in items if it.get("source") == "chat"),
                    "routine": sum(1 for it in items if it.get("source") == "routine"),
                    "webhook": sum(1 for it in items if it.get("source") == "webhook"),
                    "job": sum(1 for it in items if it.get("source") == "job"),
                }
                if getattr(settings, "approval_relay_enabled", False):
                    counts["telegram"] = sum(1 for it in items if it.get("origin_channel") == "telegram" or it.get("source") == "telegram")
                    counts["feishu"] = sum(1 for it in items if it.get("origin_channel") == "feishu" or it.get("source") == "feishu")
                self._json(HTTPStatus.OK, {"items": items, "counts": counts})
            elif self._agent_notes_route("GET", parts, query):
                pass
            elif path == "/api/memory/sessions/search":
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                raw_q = (query.get("q") or [""])[0].strip()
                if not raw_q:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "请输入搜索关键词（1 到 200 个字）。"})
                    return
                if len(raw_q) > 200:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "搜索关键词不能超过 200 个字。"})
                    return
                raw_limit = (query.get("limit") or [""])[0].strip()
                if not raw_limit:
                    limit = 20
                else:
                    try:
                        limit = int(raw_limit)
                    except ValueError:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "返回数量必须在 1 到 50 之间。"})
                        return
                    if limit < 1 or limit > 50:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "返回数量必须在 1 到 50 之间。"})
                        return
                channel = (query.get("channel") or [""])[0].strip() or None
                include_archived = (query.get("include_archived") or [""])[0].strip().lower() in ("1", "true", "yes")
                from conveyor.core.transcript_store import get_transcript_store
                results = get_transcript_store(settings).search(
                    raw_q,
                    limit=limit,
                    channel=channel,
                    include_archived=include_archived,
                )
                self._json(HTTPStatus.OK, {"results": results, "query": raw_q})
            elif path == "/api/memory":
                settings = self._memory_settings()
                if settings is None:
                    return
                from personal_tools import long_term_memory as ltm
                if getattr(settings, "memory_v2_enabled", False):
                    from personal_tools import memory_v2 as ltm
                kind = (query.get("kind") or [""])[0].strip() or None
                kinds = (None, "profile", "facts", "log") if getattr(settings, "memory_v2_enabled", False) else (None, "profile", "log")
                if kind not in kinds:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid memory tier"})
                    return
                q = (query.get("q") or [""])[0].strip()
                try:
                    limit = max(1, min(500, int((query.get("limit") or ["200"])[0])))
                except ValueError:
                    limit = 200
                owner = self._memory_owner(settings, str((query.get("agent") or [""])[0]))
                if owner is None:
                    return
                self._json(HTTPStatus.OK, ltm.api_list(settings, q=q, kind=kind, limit=limit, owner=owner))
            elif len(parts) == 4 and parts[:2] == ["api", "skills"] and parts[3] == "export":
                settings = self._skills_settings()
                if settings is None:
                    return
                slug = parts[2]
                from personal_tools import skills
                item = skills.get_skill(settings, slug)
                if item is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": f"skill '{slug}' not found"})
                    return
                exported = skills.export_markdown(item).encode("utf-8")
                self._headers(HTTPStatus.OK, "text/markdown; charset=utf-8", len(exported))
                self.wfile.write(exported)
            elif len(parts) == 3 and parts[:2] == ["api", "skills"]:
                settings = self._skills_settings()
                if settings is None:
                    return
                slug = parts[2]
                from personal_tools import skills
                item = skills.get_skill(settings, slug)
                if item is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": f"skill '{slug}' not found"})
                    return
                self._json(HTTPStatus.OK, item)
            elif path == "/api/skills":
                settings = self._skills_settings()
                if settings is None:
                    return
                from personal_tools import skills
                items = skills.list_skills(settings, include_disabled=True)
                self._json(HTTPStatus.OK, {"items": items, "count": len(items)})
            elif path == "/api/mcp/servers":
                settings = self._mcp_settings()
                if settings is None:
                    return
                from mcp_client import get_mcp_manager
                manager = get_mcp_manager()
                # Discover tools of enabled servers whose cached list is missing or stale
                # (same TTL as the chat loop), so the panel shows real status on first load.
                try:
                    self._await(manager.ensure_fresh(settings), timeout=60.0)
                except Exception:
                    logger.warning("MCP discovery for status failed", exc_info=True)
                result = manager.get_servers_status(settings)
                self._json(HTTPStatus.OK, result)
            elif parts[:2] == ["api", "workers"]:
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "workers_enabled", False):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                from conveyor.agents import workers
                if len(parts) == 2:
                    payload = workers.get_workers_payload(settings)
                    self._json(HTTPStatus.OK, payload)
                    return
                if len(parts) == 4 and parts[3] == "models":
                    worker_id = parts[2]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    try:
                        models, cached_at = workers.get_worker_models(worker_id, settings=settings)
                        self._json(HTTPStatus.OK, {"models": models, "cached_at": cached_at})
                    except workers.ModelsUnsupportedError:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "该执行者不支持选择模型", "code": "models_unsupported"})
                    except workers.ModelsFetchError as exc:
                        self._json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "code": "models_fetch_failed"})
                    return
                if len(parts) == 5 and parts[3] == "login":
                    worker_id = parts[2]
                    session_id = parts[4]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    from conveyor.agents import workers_login
                    try:
                        session_info = workers_login.get_login_session(settings, worker_id, session_id)
                        self._json(HTTPStatus.OK, session_info)
                    except workers_login.SessionNotFoundError:
                        self._json(HTTPStatus.NOT_FOUND, {"error": workers_login.SESSION_NOT_FOUND_MESSAGE, "code": "session_not_found"})
                    return
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            elif path == "/api/reminders" or parts == ["api", "reminders"]:
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                owner_id = getattr(settings, "telegram_allowed_user_id", None)
                if not owner_id:
                    self._json(HTTPStatus.OK, {"reminders": []})
                    return
                from personal_tools.store import PersonalToolsStore
                rows = PersonalToolsStore(settings).list_reminders(
                    str(owner_id), limit=50, status="pending",
                )
                self._json(HTTPStatus.OK, {
                    "reminders": [
                        {
                            "id": r.id,
                            "text": r.text,
                            "due_at": r.due_at,
                            "channel": r.channel,
                        }
                        for r in rows
                    ],
                })
            elif path == "/api/routines" or path.startswith("/api/routines"):
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "routines_enabled", False):
                    self._feature_off("routines_disabled")
                    return
                from conveyor.automation import routines
                self._json(HTTPStatus.OK, {
                    "routines": routines.list_routines(settings),
                    "timezone": getattr(settings, "user_timezone", "America/Toronto") or "America/Toronto",
                })
            elif path == "/api/inbox" or path.startswith("/api/inbox"):
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "routines_enabled", False):
                    self._feature_off("routines_disabled")
                    return
                limit = int((query.get("limit") or ["50"])[0])
                from conveyor.automation import routines
                items, unread = routines.list_inbox(settings, limit=limit)
                self._json(HTTPStatus.OK, {"items": items, "unread": unread})
            elif path == "/api/takeover/status":
                # Plain web console has no takeover routes (see web_console_takeover.py);
                # answer explicitly so the panel stops polling instead of hitting 404s.
                self._json(HTTPStatus.OK, {"available": False, "enabled": False})
            elif path == "/api/chat/history":
                session_id = str((query.get("session_id") or [""])[0]).strip()
                if not session_id:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "session_id is required"})
                    return
                from conveyor.agents import supervisor_service as sup_svc
                if sup_svc.is_supervisor_session_id(session_id):
                    settings = getattr(self.server.control, "settings", None)
                    if settings is None:
                        from conveyor.core.config import load_runtime_settings
                        try:
                            settings = load_runtime_settings()
                        except Exception:
                            settings = None
                    if not sup_svc.is_enabled(settings):
                        self._json(HTTPStatus.CONFLICT, {
                            "error": "项目功能还没有打开（需要在服务端设置 CONVEYOR_AGENT_SUPERVISOR_ENABLED=true）",
                            "code": "agent_supervisor_disabled",
                        })
                        return
                    binding = sup_svc.resolve_supervisor_chat_session(settings, session_id)
                    if binding is None:
                        self._json(HTTPStatus.NOT_FOUND, {
                            "error": "找不到这个项目会话",
                            "code": "session_not_found",
                        })
                        return
                    session_id = binding["session_id"]
                from conveyor.web.web_chat import build_history
                # Unknown (e.g. brand-new, not yet persisted) sessions are simply empty.
                session = self.server.control.get_session(session_id)
                hist_settings = getattr(self.server.control, "settings", None)
                self._json(HTTPStatus.OK, {
                    "session_id": session_id,
                    "messages": build_history(session, settings=hist_settings, session_id=session_id),
                })
            elif path == "/api/nodes":
                self._json(HTTPStatus.OK, {"nodes": self.server.control.nodes()})
            elif path == "/api/computer/status":
                self._json(HTTPStatus.OK, self.server.control.computer_status())
            elif path == "/api/teammate/status":
                self._json(HTTPStatus.OK, self.server.control.teammate_status())
            elif path == "/api/supervisor" or path.startswith("/api/supervisor/"):
                from conveyor.web import web_supervisor_api
                web_supervisor_api.handle_get(self, path, parts, query)
            elif path == "/api/agents":
                self._json(HTTPStatus.OK, self.server.control.list_agents())
            elif len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "library":
                library = self.server.control.agent_library(parts[2])
                self._json(HTTPStatus.OK if library else HTTPStatus.NOT_FOUND, library or {"error": "not found"})
            elif len(parts) == 5 and parts[:2] == ["api", "agents"] and parts[3] == "screenshots":
                png = self.server.control.agent_screenshot_path(parts[2], parts[4])
                if png is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                else:
                    data = png.read_bytes()
                    self._headers(HTTPStatus.OK, "image/png", len(data), extra_headers=[("Cache-Control", "no-store")])
                    self.wfile.write(data)
            elif path == "/api/screen/status":
                screen = self._screen(str((query.get("agent") or [""])[0]))
                if screen is not None:
                    self._json(HTTPStatus.OK, screen.status())
            elif path == "/api/screen/frame":
                self._screen_frame(query)
            elif len(parts) == 3 and parts[:2] == ["api", "artifacts"]:
                self._artifact(parts[2])
            elif len(parts) == 3 and parts[:2] == ["api", "nodes"]:
                item = next((node for node in self.server.control.nodes() if node["id"] == parts[2]), None)
                self._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})
            elif path == "/api/events/stream":
                self._stream_events(query)
            elif path.startswith("/api/"):
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            else:
                self._static(path)
        except (ValueError, TimeoutError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": redact_text(str(exc))})
        except Exception:
            logger.exception("GET request failed")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})

    async def _handle_task(
        self,
        msg: InboundMessage,
        outbound: WebOutbound,
        settings: Any,
        runner: Any,
        mode: JobMode,
        prompt: str,
    ) -> tuple[bool, str, Any]:
        if mode == JobMode.FIX:
            return await submit_codex_job(
                msg, outbound, runner, mode=mode, prompt=prompt, wait=False,
            )

        from handlers.commands import parse_command
        from handlers.memo import detect_memory_intent
        from handlers.chat import chat_enabled, readonly_host_tool, routes_to_agent

        parsed = parse_command(msg.text)
        is_cmd = parsed is not None
        cmd_name = parsed[0] if parsed else ""
        if cmd_name in ("run", "fix"):
            job_mode = JobMode.FIX if cmd_name == "fix" else JobMode.RUN
            job_prompt = parsed[1] if parsed else prompt
            return await submit_codex_job(
                msg, outbound, runner, mode=job_mode, prompt=job_prompt, wait=False,
            )

        can_chat = chat_enabled(settings) and not routes_to_agent(msg.text, settings)
        # A read-only host question is a direct tool call. It does not need
        # the chat model, and it must not be submitted as a Codex task.
        if readonly_host_tool(msg.text, settings) or can_chat or is_cmd or detect_memory_intent(msg.text):
            from handlers.dispatch import dispatch
            await dispatch(msg, outbound, settings, runner)
            job = outbound.last_job
            return True, "task queued" if job else "ok", job

        # Default fallback to Codex job when execution is needed or chat tier is off
        return await submit_codex_job(
            msg, outbound, runner, mode=JobMode.RUN, prompt=prompt, wait=False,
        )

    def _audit_webhook(self, hook_id: str, status_code: int, event_type: str) -> None:
        prefix = hook_id[:8] if len(hook_id) >= 8 else hook_id
        logger.info("webhook delivery [%s] status=%d event=%s", prefix, status_code, event_type)

    def _handle_webhook(self, hook_id: str) -> None:
        raw_event = self.headers.get("X-GitHub-Event") or self.headers.get("X-Conveyor-Event") or "webhook"
        event_type = re.sub(r"[^A-Za-z0-9_.-]", "", str(raw_event))[:64] or "webhook"

        settings = getattr(self.server.control, "settings", None)
        if settings is None:
            settings = load_runtime_settings()

        from conveyor.automation import routines

        # 1. Flag off or unknown hook_id -> 404 {"error": "not found"} (drain body).
        webhooks_on = bool(getattr(settings, "webhooks_enabled", False))
        routines_on = bool(getattr(settings, "routines_enabled", False))
        if not (webhooks_on and routines_on):
            self._drain_body()
            self._audit_webhook(hook_id, HTTPStatus.NOT_FOUND, event_type)
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return

        hook = routines.get_hook_by_id(settings, hook_id)
        if hook is None:
            self._drain_body()
            self._audit_webhook(hook_id, HTTPStatus.NOT_FOUND, event_type)
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return

        # 2. Content-Length required, <= 65536 (existing MAX_BODY_BYTES) else 413; read raw bytes exactly once.
        if "Transfer-Encoding" in self.headers:
            self.close_connection = True
            self._audit_webhook(hook_id, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, event_type)
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "invalid content length"})
            return

        cl_header = self.headers.get("Content-Length")
        if cl_header is None or not cl_header.strip():
            self._drain_body()
            self._audit_webhook(hook_id, HTTPStatus.LENGTH_REQUIRED, event_type)
            self._json(HTTPStatus.LENGTH_REQUIRED, {"error": "content-length required"})
            return

        try:
            length = int(cl_header.strip())
        except ValueError:
            self.close_connection = True
            self._audit_webhook(hook_id, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, event_type)
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "invalid content length"})
            return

        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            self._audit_webhook(hook_id, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, event_type)
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload too large"})
            return

        raw_body = self.rfile.read(length)
        if len(raw_body) < length:
            self.close_connection = True
            self._audit_webhook(hook_id, HTTPStatus.BAD_REQUEST, event_type)
            self._json(HTTPStatus.BAD_REQUEST, {"error": "incomplete body"})
            return

        # 3. Signature header X-Conveyor-Signature or GitHub's X-Hub-Signature-256
        sig_header = self.headers.get("X-Conveyor-Signature") or self.headers.get("X-Hub-Signature-256") or ""
        if not sig_header or not routines.verify_signature(hook["secret"], raw_body, sig_header):
            self._audit_webhook(hook_id, HTTPStatus.UNAUTHORIZED, event_type)
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "invalid signature"})
            return

        # 4. Delivery id from X-Conveyor-Delivery or X-GitHub-Delivery (optional; max 200 chars).
        delivery_id = self.headers.get("X-Conveyor-Delivery") or self.headers.get("X-GitHub-Delivery")
        if delivery_id:
            delivery_id = delivery_id.strip()[:200]
            # Read-only here: a delivery rejected below (paused / busy) must stay
            # retryable with the same id. It is recorded only once accepted.
            if routines.delivery_seen(settings, hook_id, delivery_id):
                self._audit_webhook(hook_id, HTTPStatus.OK, event_type)
                self._json(HTTPStatus.OK, {"ok": True, "duplicate": True})
                return

        # 5. Routine paused (enabled=0) -> 409 {"error": "routine is paused"}.
        routine = routines.get_routine(settings, hook["routine_id"])
        if routine is None:
            self._audit_webhook(hook_id, HTTPStatus.NOT_FOUND, event_type)
            self._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
            return

        if not routine.get("enabled", True):
            self._audit_webhook(hook_id, HTTPStatus.CONFLICT, event_type)
            self._json(HTTPStatus.CONFLICT, {"error": "routine is paused"})
            return

        # 6. Rate limit: at most one run in flight per routine and at most one accepted delivery per 10 seconds per hook -> 429 {"error": "busy"} with Retry-After.
        now = time.time()
        routine_id = int(routine["id"])
        with getattr(self.server, "_rate_limit_lock", threading.Lock()):
            active = getattr(self.server, "_active_routine_runs", None)
            if active is None:
                self.server._active_routine_runs = set()
                active = self.server._active_routine_runs
            last_accepted_map = getattr(self.server, "_hook_last_accepted", None)
            if last_accepted_map is None:
                self.server._hook_last_accepted = {}
                last_accepted_map = self.server._hook_last_accepted

            if routine_id in active:
                self._audit_webhook(hook_id, HTTPStatus.TOO_MANY_REQUESTS, event_type)
                self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "busy"}, extra_headers=[("Retry-After", "10")])
                return

            last_time = last_accepted_map.get(hook_id, 0.0)
            elapsed = now - last_time
            if elapsed < 10.0:
                retry_after = max(1, int(10.0 - elapsed + 0.999))
                self._audit_webhook(hook_id, HTTPStatus.TOO_MANY_REQUESTS, event_type)
                self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "busy"}, extra_headers=[("Retry-After", str(retry_after))])
                return

            if delivery_id and not routines.record_delivery(settings, hook_id, delivery_id):
                self._audit_webhook(hook_id, HTTPStatus.OK, event_type)
                self._json(HTTPStatus.OK, {"ok": True, "duplicate": True})
                return
            last_accepted_map[hook_id] = now
            active.add(routine_id)

        routines.record_hook_fired(settings, hook_id)

        # 7. Accept: 202 {"ok": true, "accepted": true} immediately; schedule the run on console loop
        formatted_payload = routines.format_webhook_payload(raw_body)
        event_dict = {"type": event_type, "payload": formatted_payload}

        runner = getattr(self.server.control, "runner", None)

        async def _do_run():
            try:
                await routines.run_single_routine(
                    settings, runner, routine, trigger="webhook", event=event_dict
                )
            except Exception:
                logger.exception("Webhook routine execution failed for routine #%d", routine_id)
            finally:
                with getattr(self.server, "_rate_limit_lock", threading.Lock()):
                    getattr(self.server, "_active_routine_runs", set()).discard(routine_id)

        asyncio.run_coroutine_threadsafe(_do_run(), self.server.loop)

        self._audit_webhook(hook_id, HTTPStatus.ACCEPTED, event_type)
        self._json(HTTPStatus.ACCEPTED, {"ok": True, "accepted": True})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        parts = self._segments(parsed.path)

        # Webhook receiver: POST /hooks/<hook_id> (handled before /api/ auth check)
        if len(parts) == 2 and parts[0] == "hooks":
            from conveyor.automation import event_triggers
            if event_triggers.enabled(getattr(self.server.control, "settings", None)):
                event_triggers.receive(self, parts[1])
            else:
                self._handle_webhook(parts[1])
            return

        if not self._require_auth():
            return

        if parsed.path == "/api/agents/kill":
            from conveyor.agents import agent_security_controls
            if not agent_security_controls.available(self.server.control.settings):
                self._drain_body()
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            body = self._body()
            if body is not None:
                agent_security_controls.web_post(self, parsed.path, body)
            return

        if parsed.path in (
            "/api/agent-conversations/new",
            "/api/agent-conversations/archive",
            "/api/agent-conversations/unarchive",
        ):
            body = self._body()
            if body is not None:
                from conveyor.web import web_agent_conversations_api as conversations_api
                if parsed.path.endswith("/new"):
                    conversations_api.post(self, body)
                elif parsed.path.endswith("/unarchive"):
                    conversations_api.unarchive(self, body)
                else:
                    conversations_api.archive(self, body)
            return
        if parsed.path == "/api/agent-screens/cancel":
            body = self._body()
            if body is not None:
                from conveyor.web import web_agent_screens_api
                web_agent_screens_api.post(self, parsed.path, body)
            return

        if parsed.path == "/api/hooks" or parsed.path.startswith("/api/hooks/"):
            from conveyor.automation import event_triggers
            if event_triggers.api_post(self, parsed.path):
                return

        if not parsed.path.startswith("/api/"):
            self._drain_body()
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return

        if parsed.path == "/api/chat/voice":
            from conveyor.channels.voice_web import handle_voice_post
            handle_voice_post(self)
            return
        body = self._body()
        if body is None:
            return
        if parsed.path == "/api/push/subscribe":
            from conveyor.web.web_push import api_post
            api_post(self, body)
            return
        if parts[:2] == ["api", "subagents"]:
            from conveyor.agents import subagents_api
            if subagents_api.post(self, parts):
                return
        if parsed.path == "/api/secrets":
            from conveyor.web.web_secrets_api import dispatch
            if dispatch(self, "POST", parsed.path, body):
                return
        try:
            from conveyor.browser import browser_g5_api
            if browser_g5_api.post(self, parsed.path, body):
                return
            if (parsed.path == "/api/browser/auth-sessions" or
                    parsed.path.startswith("/api/browser/auth-sessions/")):
                if __import__("os").environ.get("CONVEYOR_BROWSER_AUTH_SESSIONS") == "1":
                    from conveyor.browser import browser_auth_api
                    if browser_auth_api.post(self, parsed.path, body):
                        return
            if (parsed.path == "/api/browser/logins" and
                    __import__("os").environ.get("CONVEYOR_BROWSER_AUTOFILL_LOGIN") == "1"):
                from conveyor.browser import browser_login_api
                if browser_login_api.post(self, parsed.path, body):
                    return
            if parsed.path == "/api/browser/kill":
                from conveyor.browser import browser_approvals_admin
                if browser_approvals_admin.post(self, parsed.path, body):
                    return
            if parsed.path == "/api/workflows" or (
                len(parts) == 4 and parts[:2] == ["api", "workflows"] and parts[3] == "action"
            ):
                settings = self.server.control.settings
                if not getattr(settings, "workflows_enabled", False):
                    self._json(HTTPStatus.CONFLICT, {"error": "workflows are disabled"})
                    return
                from conveyor.automation.durable_workflows import WorkflowConflict, WorkflowNotFound
                store = self.server.workflow_store()
                try:
                    if parsed.path == "/api/workflows":
                        result = store.create(
                            title=body.get("title"), steps=body.get("steps"),
                            request_id=body.get("request_id"),
                        )
                        self._json(HTTPStatus.CREATED, result)
                    else:
                        result = store.transition(
                            parts[2], action=body.get("action"),
                            expected_revision=body.get("expected_revision"),
                            request_id=body.get("request_id"),
                        )
                        self._json(HTTPStatus.OK, result)
                except WorkflowNotFound:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                except WorkflowConflict as exc:
                    self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if self._agent_notes_route("POST", self._segments(parsed.path), parse_qs(parsed.query), body):
                return

            if parsed.path == "/api/memory":
                settings = self._memory_settings()
                if settings is None:
                    return
                from personal_tools import long_term_memory as ltm
                if getattr(settings, "memory_v2_enabled", False):
                    from personal_tools import memory_v2 as ltm
                raw_text = body.get("text", body.get("content"))
                if not isinstance(raw_text, str):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "text is required"})
                    return
                try:
                    # Same filter as chat writes: one sentence, length cap, secrets refused.
                    owner = self._memory_owner(settings, str(body.get("agent") or ""))
                    if owner is None:
                        return
                    if getattr(settings, "memory_v2_enabled", False):
                        tier = body.get("tier", "facts")
                        if not isinstance(tier, str):
                            raise ValueError("tier must be a string")
                        row = ltm.remember_fact(settings, owner, raw_text, tier=tier, source="manual", source_channel="web")
                    else:
                        row = ltm.remember_fact(settings, owner, raw_text, source_channel="web")
                except ValueError as exc:
                    self._json(HTTPStatus.OK, {"ok": False, "refused": True, "error": str(exc)})
                    return
                resp = {"ok": True}
                resp.update(ltm.api_item(settings, row))
                self._json(HTTPStatus.CREATED, resp)
                return

            if parsed.path == "/api/skills":
                settings = self._skills_settings()
                if settings is None:
                    return
                from personal_tools import skills
                try:
                    if "markdown" in body:
                        md_text = body.get("markdown")
                        if not isinstance(md_text, str):
                            self._json(HTTPStatus.BAD_REQUEST, {"error": "markdown must be a string"})
                            return
                        parsed_fields = skills.parse_markdown(md_text)
                        item = skills.create_skill(settings, **parsed_fields)
                    else:
                        name = body.get("name")
                        description = body.get("description")
                        skill_body = body.get("body")
                        if not isinstance(name, str) or not isinstance(description, str) or not isinstance(skill_body, str):
                            self._json(HTTPStatus.BAD_REQUEST, {"error": "name, description, and body are required strings"})
                            return
                        slug = body.get("slug") or ""
                        triggers = body.get("triggers") or ""
                        enabled = body.get("enabled", True)
                        if not isinstance(slug, str) or not isinstance(triggers, str) or not isinstance(enabled, bool):
                            self._json(HTTPStatus.BAD_REQUEST, {"error": "slug and triggers must be strings, enabled must be true or false"})
                            return
                        item = skills.create_skill(
                            settings,
                            name=name,
                            description=description,
                            body=skill_body,
                            slug=slug,
                            triggers=triggers,
                            enabled=enabled,
                        )
                    self._json(HTTPStatus.CREATED, item)
                except skills.SkillConflictError as exc:
                    self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            parts = self._segments(parsed.path)
            if len(parts) == 5 and parts[:3] == ["api", "mcp", "servers"] and parts[4] == "refresh":
                settings = self._mcp_settings()
                if settings is None:
                    return
                server_name = parts[3]
                from mcp_client import get_mcp_manager
                item, status = self._await(get_mcp_manager().refresh_server(settings, server_name), timeout=60.0)
                self._json(status, item)
                return

            if parts == ["api", "reminders"]:
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                owner_id = getattr(settings, "telegram_allowed_user_id", None)
                if not owner_id:
                    self._json(HTTPStatus.CONFLICT, {"error": "还没有配置 Telegram 用户 ID，暂时无法添加提醒"})
                    return
                raw_text = body.get("text")
                text = raw_text.strip() if isinstance(raw_text, str) else ""
                if not text:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "请写下提醒内容和时间"})
                    return
                if len(text) > 500:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "提醒内容不能超过 500 个字"})
                    return
                from personal_tools import reminders as reminders_mod
                from personal_tools.store import PersonalToolsStore

                result = self._await(
                    reminders_mod.reminders_create(
                        settings,
                        text,
                        operator_id=str(owner_id),
                        channel="telegram",
                        chat_id=str(owner_id),
                    ),
                )
                if not result.ok:
                    lines = [line.strip() for line in (result.text or "").splitlines() if line.strip()]
                    first_line = lines[0] if lines else ""
                    if not first_line or first_line.startswith("用法"):
                        # The parser found no time; the /remind usage text means little here.
                        first_line = "看不懂这个时间，试试「明天早上8点 开会」或「下周一上午10点 交报告」"
                    self._json(HTTPStatus.BAD_REQUEST, {"error": first_line})
                    return
                rows = PersonalToolsStore(settings).list_reminders(
                    str(owner_id), limit=200, status="pending",
                )
                created_row = None
                match = re.search(r"#(\d+)", result.text or "")
                if match:
                    target_id = int(match.group(1))
                    created_row = next((r for r in rows if r.id == target_id), None)
                if created_row is None and rows:
                    created_row = max(rows, key=lambda r: r.id)
                if created_row is None:
                    self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "提醒已创建但读取失败，请刷新重试"})
                    return
                self._json(HTTPStatus.CREATED, {
                    "reminder": {
                        "id": created_row.id,
                        "text": created_row.text,
                        "due_at": created_row.due_at,
                        "channel": created_row.channel,
                    },
                })
                return

            if len(parts) == 4 and parts[:2] == ["api", "reminders"] and parts[3] == "cancel":
                reminder_id_str = parts[2]
                if not reminder_id_str.isascii() or not reminder_id_str.isdigit():
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid reminder id"})
                    return
                reminder_id = int(reminder_id_str)
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                owner_id = getattr(settings, "telegram_allowed_user_id", None)
                if not owner_id:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "reminder not found"})
                    return
                from personal_tools.store import PersonalToolsStore
                ok = PersonalToolsStore(settings).cancel_reminder(str(owner_id), reminder_id)
                if not ok:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "reminder not found"})
                    return
                self._json(HTTPStatus.OK, {"ok": True})
                return

            if parsed.path.startswith("/api/routines") or parsed.path.startswith("/api/inbox"):
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "routines_enabled", False):
                    self._feature_off("routines_disabled")
                    return

                from conveyor.automation import routines
                if parsed.path == "/api/routines":
                    name = body.get("name")
                    schedule = body.get("schedule") or body.get("schedule_cron")
                    prompt = body.get("prompt")
                    deliver = body.get("deliver")
                    enabled = body.get("enabled", True)
                    try:
                        # Created for an agent: the check is that agent's and
                        # reports into its conversation.
                        from conveyor.agents import agents
                        owner = str(body.get("agent") or "")
                        origin_chat_id = ""
                        if owner and owner != agents.DEFAULT_AGENT_ID and agents.enabled(settings):
                            agent = agents.AgentStore(settings).get(owner)
                            if agent is None or agent["archived"]:
                                self._json(HTTPStatus.NOT_FOUND, {"error": "agent not found"})
                                return
                            origin_chat_id = agents.chat_id_for(owner)
                        routine = routines.create_routine(
                            settings,
                            name=str(name or ""),
                            schedule=str(schedule or ""),
                            prompt=str(prompt or ""),
                            deliver=deliver,
                            enabled=bool(enabled),
                            origin_chat_id=origin_chat_id,
                        )
                        self._json(HTTPStatus.CREATED, routine)
                    except ValueError as exc:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                elif len(parts) == 4 and parts[:2] == ["api", "routines"] and parts[3] == "hook":
                    if not ((getattr(settings, "webhooks_enabled", False) or getattr(settings, "hooks_enabled", False)) and getattr(settings, "routines_enabled", False)):
                        self._feature_off("webhooks_disabled")
                        return
                    routine_id_str = parts[2]
                    if not routine_id_str.isdigit():
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
                        return
                    routine_id = int(routine_id_str)
                    try:
                        hook = routines.create_or_rotate_hook(settings, routine_id)
                        self._json(HTTPStatus.CREATED, {
                            "hook_id": hook["hook_id"],
                            "secret": hook["secret"],
                            "path": hook["path"],
                        })
                    except KeyError:
                        self._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
                    return
                elif len(parts) == 4 and parts[:2] == ["api", "routines"] and parts[3] in ("pause", "resume", "run"):
                    routine_id_str = parts[2]
                    action = parts[3]
                    if not routine_id_str.isdigit():
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
                        return
                    routine_id = int(routine_id_str)
                    if action == "pause":
                        r = routines.pause_routine(settings, routine_id)
                        if not r:
                            self._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
                            return
                        self._json(HTTPStatus.OK, {"ok": True, "routine": r})
                    elif action == "resume":
                        r = routines.resume_routine(settings, routine_id)
                        if not r:
                            self._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
                            return
                        self._json(HTTPStatus.OK, {"ok": True, "routine": r})
                    elif action == "run":
                        try:
                            runner = getattr(self.server.control, "runner", None)
                            run_record = self._await(routines.run_routine_now(settings, routine_id, runner=runner), timeout=130)
                            self._json(HTTPStatus.OK, run_record)
                        except ValueError as exc:
                            self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                        except Exception:
                            logger.exception("Routine run request failed")
                            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
                    return
                elif parsed.path == "/api/inbox/read-all":
                    marked = routines.mark_inbox_read_all(settings)
                    self._json(HTTPStatus.OK, {"ok": True, "marked": marked})
                    return
                elif len(parts) == 4 and parts[:2] == ["api", "inbox"] and parts[3] == "read":
                    run_id_str = parts[2]
                    if not run_id_str.isdigit():
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid run id"})
                        return
                    run_id = int(run_id_str)
                    ok = routines.mark_inbox_read(settings, run_id)
                    self._json(HTTPStatus.OK, {"ok": ok})
                    return

            if parsed.path == "/api/chat":
                raw_message = body.get("message")
                message = str(raw_message or "").strip() if isinstance(raw_message, str) else ""
                if not message or len(message) > 8_000:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "message must be 1-8000 characters"})
                    return
                requested_session_id = str(body.get("session_id") or "")
                from conveyor.agents import supervisor_service as sup_svc
                is_sup_session = sup_svc.is_supervisor_session_id(requested_session_id)
                if is_sup_session:
                    sup_settings = getattr(self.server.control, "settings", None)
                    if sup_settings is None:
                        from conveyor.core.config import load_runtime_settings
                        try:
                            sup_settings = load_runtime_settings()
                        except Exception:
                            sup_settings = None
                    if not sup_svc.is_enabled(sup_settings):
                        self._json(HTTPStatus.CONFLICT, {
                            "error": "项目功能还没有打开（需要在服务端设置 CONVEYOR_AGENT_SUPERVISOR_ENABLED=true）",
                            "code": "agent_supervisor_disabled",
                        })
                        return
                from conveyor.web.web_chat import WEB_CHAT_PREFIX, resolve_or_create_session
                session_info = resolve_or_create_session(
                    self.server.control, requested_session_id, new_prefix=WEB_CHAT_PREFIX,
                )
                if not session_info:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid session_id"})
                    return
                channel, operator_id, source_chat_id, durable_session_id = session_info
                if channel != "web":
                    # Tool confirmations from web chat are only decidable for
                    # web-channel sessions; don't act as a Telegram/Feishu chat.
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "web chat only supports web sessions"})
                    return

                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()

                from handlers.chat import chat_enabled
                if is_sup_session or source_chat_id.startswith("supwt-"):
                    if not chat_enabled(settings):
                        self._feature_off("chat_disabled")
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
                        self._feature_off("chat_disabled")
                        return

                msg = InboundMessage(
                    channel=channel, operator_id=operator_id, chat_id=source_chat_id,
                    message_id=uuid.uuid4().hex, text=message, chat_type="p2p",
                )
                self._handle_chat_stream(msg, settings, durable_session_id, message)
                return
            elif parsed.path == "/api/tasks":
                prompt = str(body.get("prompt") or "").strip()
                if not prompt or len(prompt) > 8_000:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "prompt must be 1-8000 characters"})
                    return
                requested_session_id = str(body.get("session_id") or "")
                from conveyor.agents import supervisor_service as sup_svc
                if sup_svc.is_supervisor_session_id(requested_session_id):
                    sup_settings = getattr(self.server.control, "settings", None)
                    if sup_settings is None:
                        from conveyor.core.config import load_runtime_settings
                        try:
                            sup_settings = load_runtime_settings()
                        except Exception:
                            sup_settings = None
                    if not sup_svc.is_enabled(sup_settings):
                        self._json(HTTPStatus.CONFLICT, {
                            "error": "项目功能还没有打开（需要在服务端设置 CONVEYOR_AGENT_SUPERVISOR_ENABLED=true）",
                            "code": "agent_supervisor_disabled",
                        })
                        return
                    self._json(HTTPStatus.CONFLICT, {
                        "error": "这是项目的工作目录，请在「项目」里派发任务",
                        "code": "supervisor_session_read_only",
                    })
                    return
                from conveyor.web.web_chat import resolve_or_create_session
                session_info = resolve_or_create_session(self.server.control, requested_session_id)
                if not session_info:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid session_id"})
                    return
                channel, operator_id, source_chat_id, durable_session_id = session_info
                mode = JobMode.FIX if body.get("mode") == "fix" else JobMode.RUN
                msg = InboundMessage(
                    channel=channel, operator_id=operator_id, chat_id=source_chat_id,
                    message_id=uuid.uuid4().hex, text=prompt, chat_type="p2p",
                )
                settings = getattr(self.server.control, "settings", None)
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
                    task_call = submit_codex_job(
                        msg, outbound, self.server.control.runner,
                        mode=mode, prompt=prompt, wait=False,
                    )
                else:
                    task_call = self._handle_task(
                        msg, outbound, settings, self.server.control.runner, mode, prompt,
                    )
                ok, message, job = self._await(task_call)
                self._json(HTTPStatus.ACCEPTED if ok else HTTPStatus.CONFLICT, {
                    "ok": ok, "message": message, "job_id": job.id if job else None,
                    "session_id": durable_session_id,
                })
            elif parsed.path == "/api/chat/actions":
                # Only trust action_id from client; payload and execution live server-side.
                action_id = str(body.get("action_id") or "") if isinstance(body, dict) else ""
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                from conveyor.agents.chat_intents import execute_action
                status, payload = execute_action(self.server, settings, action_id)
                self._json(status, payload)
            elif parsed.path == "/api/config/provider/models":
                from conveyor.core.provider_config import fetch_provider_models_with_hint, ProviderModelsError, ApiKeyRequiredError
                draft = body if isinstance(body, dict) else {}
                try:
                    models, suggested_base_url = fetch_provider_models_with_hint(self.server.control.settings, draft=draft)
                    payload: dict[str, Any] = {"models": models}
                    if suggested_base_url:
                        payload["suggested_base_url"] = suggested_base_url
                    self._json(HTTPStatus.OK, payload)
                except ApiKeyRequiredError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"code": "api_key_required", "error": str(exc)})
                except ProviderModelsError as exc:
                    self._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": str(exc)})
                except Exception:
                    logger.exception("Failed to fetch provider models")
                    self._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": "获取模型列表失败"})
            elif parsed.path == "/api/config/provider":
                result = self.server.control.update_provider_config(body)
                # 模型设置换了：上次「可以用」不再描述新设置，作废重测。
                try:
                    from conveyor.agents import workers as workers_mod
                    workers_mod.clear_worker_checks(self.server.control.settings)
                except Exception:
                    logger.warning("Failed clearing worker checks after provider update", exc_info=True)
                self._json(HTTPStatus.OK, {"ok": True, "config": result})
            elif parsed.path == "/api/config/provider/activate":
                payload = body if isinstance(body, dict) else {}
                try:
                    result = self.server.control.activate_provider_config(payload)
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                # Choosing another provider makes the last worker check describe the wrong setup: clear it.
                try:
                    from conveyor.agents import workers as workers_mod
                    workers_mod.clear_worker_checks(self.server.control.settings)
                except Exception:
                    logger.warning("Failed clearing worker checks after provider activation", exc_info=True)
                self._json(HTTPStatus.OK, {"ok": True, "config": result})
            elif parsed.path == "/api/config/intent-decider":
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                from conveyor.agents.intent_decider import save_intent_decider_config
                try:
                    result = save_intent_decider_config(settings, body if isinstance(body, dict) else {})
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._json(HTTPStatus.OK, {"ok": True, "config": result})
            elif parsed.path == "/api/config/intent-decider/test":
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                from conveyor.agents.intent_decider import test_intent_decider
                status, payload = test_intent_decider(settings, body if isinstance(body, dict) else None)
                self._json(status, payload)
            elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] in ("archive", "delete"):
                if parts[3] == "delete":
                    ok = self.server.control.delete_session(parts[2])
                else:
                    ok = self.server.control.archive_session(parts[2])
                self._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel":
                ok, message = self._await(self.server.control.cancel_job(parts[2]))
                self._json(HTTPStatus.OK if ok else HTTPStatus.CONFLICT, {"ok": ok, "message": message})
            elif len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] in ("apply", "discard"):
                approval = self.server.control.request_approval(parts[2], parts[3])
                self._json(HTTPStatus.ACCEPTED, {"approval": approval})
            elif len(parts) == 4 and parts[:2] == ["api", "approvals"] and parts[3] in ("approve", "reject"):
                approval_id = parts[2]
                is_approve = (parts[3] == "approve")
                from handlers.tools.confirm import get_pending
                from conveyor.channels import outbound_draft_cards as cards
                if getattr(self.server.control, "settings", None) is not None and cards.is_draft_token(self.server.control.settings, approval_id):
                    self._json(HTTPStatus.CONFLICT, {"error": "Use outbound draft Send / Deny endpoint"})
                    return
                pending = get_pending(approval_id)
                if pending is not None:
                    if pending.channel != "web":
                        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                    settings = getattr(self.server.control, "settings", None)
                    if settings is None:
                        from conveyor.core.config import load_runtime_settings
                        settings = load_runtime_settings()
                    if is_approve:
                        from conveyor.browser.browser_g3_kill import refusal
                        reason = refusal(settings, pending.tool_name)
                        if reason:
                            self._json(HTTPStatus.CONFLICT, {"error": reason})
                            return
                        # Same optimistic check as /api/approval-inbox: when the
                        # client says what it showed, refuse if the action changed.
                        expected_arg = body.get("expected_arg") if isinstance(body, dict) else None
                        if expected_arg is not None:
                            from conveyor.core.redaction import redact_text as _redact
                            if expected_arg not in (pending.arg, _redact(pending.arg)):
                                self._json(HTTPStatus.CONFLICT, {"error": "approval changed, reload"})
                                return
                    from conveyor.web.web_chat import decide_tool_approval
                    result = self._await(decide_tool_approval(pending, is_approve, settings), timeout=120)
                    self._json(HTTPStatus.OK, result)
                    return
                result = self._await(self.server.control.decide_approval(parts[2], is_approve), timeout=120)
                self._json(HTTPStatus.OK if result else HTTPStatus.NOT_FOUND, result or {"error": "not found"})
            elif len(parts) == 4 and parts[:2] == ["api", "approval-inbox"] and parts[3] == "draft":
                settings = self.server.control.settings
                if not (getattr(settings, "approval_inbox_enabled", False) and getattr(settings, "draft_cards_enabled", False)):
                    self._json(HTTPStatus.CONFLICT, {"error": "Draft cards disabled"})
                    return
                from conveyor.channels import outbound_draft_cards as cards
                try:
                    outcome = self._await(cards.submit(
                        settings, parts[2], expected_hash=body.get("expected_hash", ""),
                        draft=body.get("draft"), decision=body.get("decision", "send"),
                    ), timeout=120)
                except KeyError:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "Draft not found"})
                    return
                except ValueError as exc:
                    self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                self._json(HTTPStatus.OK, outcome)
                return
            elif len(parts) == 4 and parts[:2] == ["api", "approval-inbox"] and parts[3] in ("approve", "reject"):
                approval_id = parts[2]
                is_approve = (parts[3] == "approve")
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "approval_inbox_enabled", False):
                    self._feature_off("approval_inbox_disabled")
                    return

                from handlers.tools.confirm import get_pending
                from conveyor.channels import outbound_draft_cards as cards
                if getattr(self.server.control, "settings", None) is not None and cards.is_draft_token(self.server.control.settings, approval_id):
                    self._json(HTTPStatus.CONFLICT, {"error": "Use outbound draft Send / Deny endpoint"})
                    return
                pending = get_pending(approval_id)
                if pending is not None:
                    if pending.channel != "web":
                        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                    if is_approve:
                        from conveyor.browser.browser_g3_kill import refusal
                        reason = refusal(settings, pending.tool_name)
                        if reason:
                            self._json(HTTPStatus.CONFLICT, {"error": reason})
                            return
                        if pending.tool_name == "browser.g3_dispatch":
                            from conveyor.browser.browser_g3_approval_gate import matches as g3_matches
                            if not g3_matches(settings, pending.arg, body.get("expected_hash")):
                                self._json(HTTPStatus.CONFLICT, {"error": "G3 preview hash expired or changed; reload"})
                                return
                        draft = body.get("draft") if isinstance(body, dict) else None
                        expected_arg = body.get("expected_arg") if isinstance(body, dict) else None
                        # Optimistic check against what the operator saw. The list shows the
                        # redacted arg, so the redacted form of the current arg also matches.
                        from conveyor.core.redaction import redact_text as _redact
                        if expected_arg is not None and expected_arg not in (pending.arg, _redact(pending.arg)):
                            self._json(HTTPStatus.CONFLICT, {"error": "draft changed, reload"})
                            return
                        if draft is not None:
                            from conveyor.channels import approval_inbox
                            try:
                                pending = approval_inbox.edit_pending(settings, approval_id, draft)
                            except KeyError:
                                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                                return
                            except (ValueError, PermissionError) as exc:
                                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                                return
                        from conveyor.web.web_chat import decide_tool_approval
                        result = self._await(decide_tool_approval(pending, True, settings), timeout=120)
                        if result.get("status") == "expired":
                            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                            return
                        self._json(HTTPStatus.OK, result)
                        return
                    else:
                        from conveyor.web.web_chat import decide_tool_approval
                        result = self._await(decide_tool_approval(pending, False, settings), timeout=120)
                        if result.get("status") == "expired":
                            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                            return
                        self._json(HTTPStatus.OK, result)
                        return

                # Not a pending tool action; check if it is a relay approval
                if getattr(settings, "approval_relay_enabled", False):
                    from conveyor.channels import approval_relay
                    relay_row = approval_relay.get_relay_row(settings, approval_id)
                    if relay_row is not None:
                        if is_approve:
                            from conveyor.browser.browser_g3_kill import refusal
                            reason = refusal(settings, relay_row.get("tool_name") or "")
                            if reason:
                                self._json(HTTPStatus.CONFLICT, {"error": reason})
                                return
                        if is_approve and relay_row.get("tool_name") == "browser.g3_dispatch":
                            from conveyor.browser.browser_g3_approval_gate import matches as g3_matches
                            if not g3_matches(settings, relay_row.get("arg_preview") or "",
                                              body.get("expected_hash")):
                                self._json(HTTPStatus.CONFLICT, {"error": "G3 preview hash expired or changed; reload"})
                                return
                        if isinstance(body, dict) and "draft" in body and body.get("draft") is not None:
                            self._json(HTTPStatus.BAD_REQUEST, {"error": "relay items cannot be edited from web console"})
                            return
                        outcome = approval_relay.decide(
                            settings,
                            approval_id,
                            approve=is_approve,
                            via="web",
                            decided_by="web",
                        )
                        if outcome == "won":
                            status_val = "accepted" if is_approve else "rejected"
                        elif outcome == "already_decided":
                            status_val = "already_decided"
                        elif outcome == "expired":
                            status_val = "expired"
                        else:
                            status_val = outcome
                        self._json(HTTPStatus.OK, {
                            "id": approval_id,
                            "kind": "relay",
                            "status": status_val,
                            "result": "",
                        })
                        return

                # Not a pending tool action; check job approval
                if is_approve:
                    if isinstance(body, dict) and "draft" in body and body.get("draft") is not None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "job approvals do not support drafts"})
                        return
                    result = self._await(self.server.control.decide_approval(approval_id, True), timeout=120)
                    if result is None or result.get("status") == "expired":
                        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                    self._json(HTTPStatus.OK, result)
                    return
                else:
                    result = self._await(self.server.control.decide_approval(approval_id, False), timeout=120)
                    if result is None or result.get("status") == "expired":
                        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                    self._json(HTTPStatus.OK, result)
                    return
            elif parsed.path == "/api/computer/screenshot":
                result = self.server.control.request_host_screen()
                self._json(HTTPStatus.ACCEPTED if result.get("ok") else HTTPStatus.CONFLICT, result)
            elif parsed.path == "/api/computer/stop":
                result = self._await(self.server.control.emergency_stop())
                self._json(HTTPStatus.OK, {"ok": True, "result": result})
            elif parsed.path == "/api/agents":
                if not self._agents_on():
                    return
                try:
                    self._json(HTTPStatus.CREATED, self.server.control.save_agent(None, body))
                except AgentError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            elif parsed.path == "/api/screen/control":
                action = str(body.get("action", "")).strip().lower()
                if action not in ("take", "release"):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "action must be take or release"})
                    return
                screen = self._screen(str(body.get("agent") or ""))
                if screen is None:
                    return
                try:
                    result = screen.take_control() if action == "take" else screen.release_control()
                except LiveScreenError as exc:
                    self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                self._json(HTTPStatus.OK, result)
            elif parsed.path == "/api/screen/launch":
                # Ask the desktop supervisor to open the agent's browser. The
                # console itself never starts desktop programs.
                from conveyor.agents import agents
                from conveyor.entrypoints.agent_desktops import request_browser
                agent_id = str(body.get("agent") or "")
                settings = getattr(self.server.control, "settings", None)
                agent = agents.AgentStore(settings).get(agent_id) if agents.desktops_enabled(settings) else None
                if agent is None or agent["archived"] or agent["display"] is None:
                    self._json(HTTPStatus.CONFLICT, {"error": "this agent has no desktop of its own"})
                    return
                request_browser(settings, agent_id)
                self._json(HTTPStatus.ACCEPTED, {"ok": True})
            elif parsed.path == "/api/screen/input":
                screen = self._screen(str(body.get("agent") or ""))
                if screen is None:
                    return
                try:
                    result = screen.send_input(body.get("events"))
                except LiveScreenError as exc:
                    self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                self._json(HTTPStatus.OK, result)
            elif parsed.path == "/api/teammate/patrol":
                force = bool(body.get("force", True))
                self._json(HTTPStatus.OK, self.server.control.teammate_run_patrol(force=force))
            elif parsed.path == "/api/teammate/action":
                action = str(body.get("action", "")).strip().lower()
                val = body.get("value")
                result = self.server.control.teammate_action(action, val)
                self._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
            elif parts[:2] == ["api", "workers"]:
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "workers_enabled", False):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                from conveyor.agents import workers
                if len(parts) == 3 and parts[2] == "detect":
                    payload = workers.get_workers_payload(settings, force_detect=True)
                    self._json(HTTPStatus.OK, payload)
                    return
                if len(parts) == 3 and parts[2] == "order":
                    order = body.get("order") if isinstance(body, dict) else None
                    enabled = body.get("enabled") if isinstance(body, dict) else None
                    if not isinstance(order, list) or not isinstance(enabled, list):
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "order and enabled must be lists", "code": "invalid_format"})
                        return
                    catalog_ids = set(workers.get_catalog_ids())
                    for wid in order:
                        if wid not in catalog_ids:
                            self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{wid}'", "code": "unknown_worker"})
                            return
                    for wid in enabled:
                        if wid not in catalog_ids:
                            self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{wid}'", "code": "unknown_worker"})
                            return
                    payload = workers.update_order_and_enabled(settings, order, enabled)
                    self._json(HTTPStatus.OK, payload)
                    return
                if len(parts) == 4 and parts[3] == "install":
                    worker_id = parts[2]
                    if not getattr(settings, "workers_install_enabled", False):
                        self._json(HTTPStatus.FORBIDDEN, {"error": "install disabled", "code": "install_disabled"})
                        return
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    if not isinstance(body, dict) or body.get("confirm") is not True:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "confirmation required", "code": "confirm_required"})
                        return
                    if not catalog_worker.get("install_command"):
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "install unsupported", "code": "install_unsupported"})
                        return
                    result = workers.install_worker(settings, worker_id)
                    self._json(HTTPStatus.OK, result)
                    return
                if len(parts) == 4 and parts[3] == "reset-quota":
                    worker_id = parts[2]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    workers.reset_quota(settings, worker_id)
                    payload = workers.get_workers_payload(settings)
                    self._json(HTTPStatus.OK, payload)
                    return
                if len(parts) == 4 and parts[3] == "check":
                    worker_id = parts[2]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    from conveyor.agents import worker_check
                    try:
                        result = self._await(
                            worker_check.check_worker(settings, worker_id),
                            timeout=worker_check.DEFAULT_TIMEOUT_SECONDS + 20.0,
                        )
                    except Exception:
                        logger.warning("worker check for %s failed", worker_id, exc_info=True)
                        self._json(HTTPStatus.BAD_GATEWAY, {"error": "测试没有跑完，请稍后再试", "code": "check_failed"})
                        return
                    payload = workers.get_workers_payload(settings)
                    self._json(HTTPStatus.OK, {"check": result, **payload})
                    return
                if len(parts) == 4 and parts[3] == "model":
                    worker_id = parts[2]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    if not isinstance(body, dict) or "model" not in body:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "model field is required", "code": "missing_model"})
                        return
                    model = body.get("model")
                    try:
                        payload = workers.set_worker_model(settings, worker_id, model)
                        self._json(HTTPStatus.OK, payload)
                    except workers.ModelsUnsupportedError:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "该执行者不支持选择模型", "code": "models_unsupported"})
                    except workers.UnknownModelError:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown model '{model}'", "code": "unknown_model"})
                    except workers.ModelsFetchError as exc:
                        self._json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "code": "models_fetch_failed"})
                    return
                if len(parts) == 4 and parts[2] == "usage" and parts[3] == "refresh":
                    payload = workers.refresh_usage_now(settings)
                    self._json(HTTPStatus.OK, payload)
                    return
                if len(parts) == 4 and parts[3] == "threshold":
                    worker_id = parts[2]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    value = body.get("threshold_percent") if isinstance(body, dict) else None
                    try:
                        payload = workers.set_worker_threshold(settings, worker_id, value)
                    except workers.BadThresholdError:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "阈值需要是 1 到 100 之间的整数", "code": "bad_threshold"})
                        return
                    self._json(HTTPStatus.OK, payload)
                    return
                if len(parts) == 5 and parts[3] == "login" and parts[4] == "start":
                    worker_id = parts[2]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    from conveyor.agents import workers_login
                    try:
                        session_info = workers_login.start_login_session(settings, worker_id)
                        self._json(HTTPStatus.OK, session_info)
                    except workers_login.LoginUnsupportedError:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "该执行者不支持在线登录", "code": "login_unsupported"})
                    return
                if len(parts) == 6 and parts[3] == "login" and parts[5] == "code":
                    worker_id = parts[2]
                    session_id = parts[4]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    code = body.get("code") if isinstance(body, dict) else None
                    from conveyor.agents import workers_login
                    try:
                        session_info = workers_login.send_login_code(settings, worker_id, session_id, code)
                        self._json(HTTPStatus.OK, session_info)
                    except workers_login.BadCodeError:
                        # The login session stays alive: the owner can fix the code and resubmit.
                        extra: dict[str, Any] = {}
                        try:
                            current = workers_login.get_login_session(settings, worker_id, session_id)
                            extra = {"session": current["session"], "state": current["state"]}
                        except Exception:
                            pass
                        self._json(HTTPStatus.BAD_REQUEST, {
                            "error": workers_login.BAD_CODE_MESSAGE, "code": "bad_code", **extra,
                        })
                    except workers_login.SessionNotFoundError:
                        self._json(HTTPStatus.NOT_FOUND, {"error": workers_login.SESSION_NOT_FOUND_MESSAGE, "code": "session_not_found"})
                    except workers_login.SessionInactiveError:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": workers_login.SESSION_INACTIVE_MESSAGE, "code": "session_inactive"})
                    return
                if len(parts) == 6 and parts[3] == "login" and parts[5] == "cancel":
                    worker_id = parts[2]
                    session_id = parts[4]
                    catalog_worker = workers.get_catalog_worker(worker_id)
                    if catalog_worker is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
                        return
                    from conveyor.agents import workers_login
                    try:
                        session_info = workers_login.cancel_login_session(settings, worker_id, session_id)
                        self._json(HTTPStatus.OK, session_info)
                    except workers_login.SessionNotFoundError:
                        self._json(HTTPStatus.NOT_FOUND, {"error": workers_login.SESSION_NOT_FOUND_MESSAGE, "code": "session_not_found"})
                    return
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            elif parsed.path == "/api/supervisor" or parsed.path.startswith("/api/supervisor/"):
                from conveyor.web import web_supervisor_api
                web_supervisor_api.handle_post(self, parsed.path, parts, body)
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except KeyError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except (ValueError, TimeoutError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": redact_text(str(exc))})
        except Exception:
            logger.exception("POST request failed")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        if not self._require_auth():
            return
        if not parsed.path.startswith("/api/"):
            self._drain_body()
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        body = self._body()
        if body is None:
            return
        parts = self._segments(parsed.path)
        try:
            if self._agent_notes_route("PUT", parts, parse_qs(parsed.query), body):
                return
            if len(parts) == 3 and parts[:2] == ["api", "memory"]:
                settings = self._memory_settings()
                if settings is None:
                    return
                if not getattr(settings, "memory_v2_enabled", False):
                    self._feature_off("memory_v2_required")
                    return
                if not parts[2].isdigit() or not isinstance(body.get("text"), str):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "numeric memory id and text are required"})
                    return
                from personal_tools import memory_v2
                owner = self._memory_owner(settings, str((parse_qs(parsed.query).get("agent") or [""])[0]))
                if owner is None:
                    return
                try:
                    row = memory_v2.update_fact(settings, owner, int(parts[2]), body["text"])
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if row is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "memory not found"})
                    return
                self._json(HTTPStatus.OK, {"ok": True, **memory_v2.api_item(settings, row)})
                return
            if len(parts) == 3 and parts[:2] == ["api", "agents"]:
                if not self._agents_on():
                    return
                try:
                    agent = self.server.control.save_agent(parts[2], body)
                except AgentError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._json(HTTPStatus.OK if agent else HTTPStatus.NOT_FOUND, agent or {"error": "not found"})
                return
            if len(parts) == 3 and parts[:2] == ["api", "skills"]:
                settings = self._skills_settings()
                if settings is None:
                    return
                slug = parts[2]
                from personal_tools import skills
                allowed = {"name", "description", "triggers", "body", "enabled"}
                unknown = sorted(set(body) - allowed)
                if unknown:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown or immutable fields: {', '.join(unknown)}"})
                    return
                for key in ("name", "description", "triggers", "body"):
                    if key in body and not isinstance(body[key], str):
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f"{key} must be a string"})
                        return
                if "enabled" in body and not isinstance(body["enabled"], bool):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "enabled must be true or false"})
                    return
                try:
                    updated = skills.update_skill(settings, slug, **body)
                    self._json(HTTPStatus.OK, updated)
                except skills.SkillNotFoundError as exc:
                    self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if len(parts) == 4 and parts[:3] == ["api", "mcp", "servers"]:
                settings = self._mcp_settings()
                if settings is None:
                    return
                server_name = parts[3]
                if "enabled" not in body or not isinstance(body["enabled"], bool):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "enabled must be true or false"})
                    return
                from mcp_client import get_mcp_manager
                item, status = get_mcp_manager().set_server_enabled(settings, server_name, body["enabled"])
                self._json(status, item)
                return
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except Exception:
            logger.exception("PUT request failed")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        if not self._require_auth():
            return
        if not parsed.path.startswith("/api/"):
            self._drain_body()
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if parsed.path == "/api/push/subscribe":
            from conveyor.web.web_push import api_delete
            api_delete(self)
            return
        self._drain_body()
        parts = self._segments(parsed.path)
        try:
            if parsed.path.startswith("/api/secrets/"):
                from conveyor.web.web_secrets_api import dispatch
                if dispatch(self, "DELETE", parsed.path):
                    return
            if parsed.path.startswith("/api/hooks/"):
                from conveyor.automation import event_triggers
                if event_triggers.api_delete(self, parsed.path):
                    return
            if (parsed.path == "/api/browser/logins" and
                    __import__("os").environ.get("CONVEYOR_BROWSER_AUTOFILL_LOGIN") == "1"):
                from conveyor.browser import browser_login_api
                if browser_login_api.delete(self, parsed.path, urlparse(self.path).query):
                    return
            if parsed.path.startswith("/api/browser/"):
                from conveyor.browser import browser_approvals_admin
                if browser_approvals_admin.delete(self, parsed.path):
                    return
            if len(parts) == 3 and parts[:2] == ["api", "agents"]:
                if not self._agents_on():
                    return
                try:
                    removed = self.server.control.archive_agent(parts[2])
                except AgentError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._json(HTTPStatus.OK if removed else HTTPStatus.NOT_FOUND, {"ok": removed} if removed else {"error": "not found"})
                return
            if len(parts) == 3 and parts[:2] == ["api", "skills"]:
                settings = self._skills_settings()
                if settings is None:
                    return
                slug = parts[2]
                from personal_tools import skills
                try:
                    skills.delete_skill(settings, slug)
                    self._json(HTTPStatus.OK, {"ok": True, "slug": slug})
                except skills.SkillNotFoundError:
                    self._json(HTTPStatus.NOT_FOUND, {"error": f"skill '{slug}' not found"})
                return

            if self._agent_notes_route("DELETE", parts, parse_qs(parsed.query)):
                return

            if len(parts) == 3 and parts[:2] == ["api", "memory"]:
                settings = self._memory_settings()
                if settings is None:
                    return
                if not parts[2].isdigit():
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid memory id"})
                    return
                from personal_tools import long_term_memory as ltm
                owner = self._memory_owner(settings, str((parse_qs(parsed.query).get("agent") or [""])[0]))
                if owner is None:
                    return
                if getattr(settings, "memory_v2_enabled", False):
                    from personal_tools import memory_v2 as ltm
                gone, status = ltm.forget_fact(settings, owner, f"#{parts[2]}")
                if status not in ("deleted", "purge_pending"):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "memory not found"})
                    return
                self._json(HTTPStatus.OK, {"ok": True, "deleted": ltm.api_item(settings, gone[0]),
                                           "purge_pending": status == "purge_pending"})
                return

            if parsed.path.startswith("/api/routines"):
                settings = getattr(self.server.control, "settings", None)
                if settings is None:
                    from conveyor.core.config import load_runtime_settings
                    settings = load_runtime_settings()
                if not getattr(settings, "routines_enabled", False):
                    self._feature_off("routines_disabled")
                    return
                if len(parts) == 4 and parts[:2] == ["api", "routines"] and parts[3] == "hook":
                    if not ((getattr(settings, "webhooks_enabled", False) or getattr(settings, "hooks_enabled", False)) and getattr(settings, "routines_enabled", False)):
                        self._feature_off("webhooks_disabled")
                        return
                    routine_id_str = parts[2]
                    if not routine_id_str.isdigit():
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
                        return
                    routine_id = int(routine_id_str)
                    from conveyor.automation import routines
                    ok = routines.delete_hook(settings, routine_id)
                    self._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": True} if ok else {"error": "hook not found"})
                    return
                if len(parts) == 3 and parts[:2] == ["api", "routines"]:
                    routine_id_str = parts[2]
                    if not routine_id_str.isdigit():
                        self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
                        return
                    routine_id = int(routine_id_str)
                    from conveyor.automation import routines
                    ok = routines.delete_routine(settings, routine_id)
                    self._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
                    return

            if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
                ok = self.server.control.archive_session(parts[2])
                self._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except Exception:
            logger.exception("DELETE request failed")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})

    def _stream_events(self, query: dict[str, list[str]]) -> None:
        job_id = str((query.get("job_id") or [""])[0])
        if not job_id or self.server.control.get_job(job_id) is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "job not found"})
            return
        try:
            sequence = max(0, int((query.get("after") or ["0"])[0]))
        except ValueError:
            sequence = 0
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last_heartbeat = 0.0
        deadline = time.monotonic() + 900
        try:
            while time.monotonic() < deadline:
                events = self.server.control.events(job_id, sequence, 200)
                for event in events:
                    sequence = max(sequence, int(event["sequence"]))
                    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(f"id: {event['event_id']}\nevent: agent\ndata: {data}\n\n".encode("utf-8"))
                now = time.monotonic()
                if events or now - last_heartbeat >= 15:
                    if not events:
                        self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    last_heartbeat = now
                time.sleep(0.75)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _handle_chat_stream(
        self,
        msg: InboundMessage,
        settings: Any,
        durable_session_id: str,
        prompt: str,
        *,
        heard: str | None = None,
    ) -> None:
        import queue
        from conveyor.web.web_chat import WebChatPort, run_web_chat

        event_queue: queue.Queue = queue.Queue()
        port = WebChatPort(event_queue, settings, durable_session_id, prompt=prompt)

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        # Emit session event first
        session_data = json.dumps({"session_id": durable_session_id}, ensure_ascii=False)
        self.wfile.write(f"event: session\ndata: {session_data}\n\n".encode("utf-8"))
        self.wfile.flush()
        if heard is not None:
            # ``transcript`` is the recognized text alone, for clients that
            # show it without the prefix.
            heard_data = json.dumps({"text": f"🎤 听到：{heard}", "transcript": heard}, ensure_ascii=False)
            self.wfile.write(f"event: heard\ndata: {heard_data}\n\n".encode("utf-8"))
            self.wfile.flush()

        runner = getattr(self.server.control, "runner", None)
        future = asyncio.run_coroutine_threadsafe(
            run_web_chat(msg, port, settings, runner, prompt),
            self.server.loop,
        )

        from handlers.intent import computer_chat_budget_seconds
        budget = computer_chat_budget_seconds(settings, prompt)
        deadline = time.monotonic() + (budget if budget is not None else 180.0)
        done = False
        try:
            while not done:
                now = time.monotonic()
                if now > deadline:
                    future.cancel()
                    if getattr(port, "job_id", ""):
                        # The agent job keeps running and its answer is saved
                        # to this conversation when it ends. A retryable error
                        # here made the owner resend and start a duplicate job.
                        note = json.dumps({"text": (
                            "任务还在后台执行，完成后结果会出现在这段对话里（刷新即可看到），不用重发。"
                        )}, ensure_ascii=False)
                        done_data = json.dumps({"outcome": "background"}, ensure_ascii=False)
                        self.wfile.write(f"event: message\ndata: {note}\n\nevent: done\ndata: {done_data}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        break
                    err_data = json.dumps({"error": "Request timed out"}, ensure_ascii=False)
                    done_data = json.dumps({"outcome": "timeout"}, ensure_ascii=False)
                    self.wfile.write(f"event: error\ndata: {err_data}\n\nevent: done\ndata: {done_data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    break

                try:
                    event_name, data = event_queue.get(timeout=0.25)
                except queue.Empty:
                    if future.done():
                        exc = future.exception()
                        if exc is not None:
                            logger.error("Chat coroutine failed", exc_info=exc)
                            err_data = json.dumps({"error": "Internal error"}, ensure_ascii=False)
                            done_data = json.dumps({"outcome": "error"}, ensure_ascii=False)
                            self.wfile.write(f"event: error\ndata: {err_data}\n\nevent: done\ndata: {done_data}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        break
                    continue

                payload = json.dumps(data, ensure_ascii=False)
                self.wfile.write(f"event: {event_name}\ndata: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                if event_name == "done":
                    done = True
                    self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            future.cancel()
            logger.debug("Chat client disconnected: %s", self.client_address[0])

    def _manifest(self) -> None:
        candidate = (STATIC_ROOT / "manifest.webmanifest").resolve()
        if not candidate.is_file():
            candidate = (Path(__file__).resolve().parents[2] / "web" / "public" / "manifest.webmanifest").resolve()
        if not candidate.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"error": "manifest not found"})
            return
        data = candidate.read_bytes()
        self._headers(HTTPStatus.OK, "application/manifest+json", len(data))
        self.wfile.write(data)

    def _static(self, path: str) -> None:
        relative = path.lstrip("/") or "index.html"
        candidate = (STATIC_ROOT / relative).resolve()
        if STATIC_ROOT.resolve() not in candidate.parents and candidate != STATIC_ROOT.resolve():
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not candidate.is_file() and relative == "sw.js":
            candidate = (Path(__file__).resolve().parents[2] / "web" / "public" / "sw.js").resolve()
            if not candidate.is_file():
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
        if not candidate.is_file():
            candidate = STATIC_ROOT / "index.html"
        if not candidate.is_file():
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "frontend not built"})
            return
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        header_type = f"{content_type}; charset=utf-8" if content_type.startswith("text/") else content_type
        extra_headers: list[tuple[str, str]] | None = [("Cache-Control", "no-store")] if relative == "sw.js" else None
        if self._accepts_gzip() and _is_compressible_content_type(content_type):
            stat = candidate.stat()
            if stat.st_size >= 1024:
                cache_key = (str(candidate), stat.st_mtime_ns)
                with _STATIC_GZIP_LOCK:
                    compressed = _STATIC_GZIP_CACHE.get(cache_key)
                if compressed is None:
                    compressed = gzip.compress(candidate.read_bytes(), compresslevel=5, mtime=0)
                    with _STATIC_GZIP_LOCK:
                        if cache_key not in _STATIC_GZIP_CACHE and len(_STATIC_GZIP_CACHE) >= _STATIC_GZIP_CACHE_MAX:
                            _STATIC_GZIP_CACHE.clear()
                        _STATIC_GZIP_CACHE[cache_key] = compressed
                data = compressed
                extra_headers = [*(extra_headers or []), ("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")]
            else:
                data = candidate.read_bytes()
        else:
            data = candidate.read_bytes()
        self._headers(HTTPStatus.OK, header_type, len(data), extra_headers=extra_headers)
        self.wfile.write(data)

    def _screen(self, agent_id: str) -> LiveScreen | None:
        """Resolve the screen for a request; answers 404 itself when unknown."""
        screen = self.server.screen_for(agent_id)
        if screen is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "agent not found"})
        return screen

    def _screen_frame(self, query: dict[str, list[str]]) -> None:
        """Long-poll for the next live screen frame; 204 when nothing changed."""
        since = int((query.get("since") or ["0"])[0])
        screen = self._screen(str((query.get("agent") or [""])[0]))
        if screen is None:
            return
        try:
            frame = screen.frame(since=since)
        except LiveScreenError as exc:
            self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        no_store = ("Cache-Control", "no-store")
        if frame is None:
            self._headers(HTTPStatus.NO_CONTENT, "image/jpeg", 0, extra_headers=[no_store])
            return
        seq, data, (width, height), (pointer_x, pointer_y) = frame
        self._headers(HTTPStatus.OK, "image/jpeg", len(data), extra_headers=[
            no_store, ("X-Frame-Seq", str(seq)),
            ("X-Screen-Width", str(width)), ("X-Screen-Height", str(height)),
            ("X-Pointer-X", str(pointer_x)), ("X-Pointer-Y", str(pointer_y)),
        ])
        self.wfile.write(data)

    def _artifact(self, artifact_id: str) -> None:
        path = self.server.control.artifact_path(artifact_id)
        if path is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "artifact not found"})
            return
        data = path.read_bytes()
        self._headers(HTTPStatus.OK, "image/png", len(data))
        self.wfile.write(data)


def validate_web_config(settings: Any) -> None:
    if not settings.conveyor_web_enabled:
        raise RuntimeError("CONVEYOR_WEB_ENABLED is not true")
    token = settings.conveyor_web_token or ""
    if len(token) < 32:
        raise RuntimeError("CONVEYOR_WEB_TOKEN must contain at least 32 characters")
    if not (1 <= int(settings.conveyor_web_port) <= 65535):
        raise RuntimeError("CONVEYOR_WEB_PORT is invalid")
    host = str(getattr(settings, "conveyor_web_host", "") or "").strip()
    if host and not _is_private_bind(host) and not getattr(settings, "conveyor_web_allow_plaintext", False):
        raise RuntimeError(
            f"CONVEYOR_WEB_HOST={host} is not a loopback or private address. The console serves "
            "plain HTTP, so the bearer token would travel unencrypted. Terminate TLS in front of "
            "it, bind a private address, or set CONVEYOR_WEB_ALLOW_PLAINTEXT=true to accept the risk."
        )
    for host in getattr(settings, "conveyor_web_extra_hosts", ()) or ():
        _validate_extra_host(host)


def _is_private_bind(host: str) -> bool:
    """True for an address that cannot be reached from the open internet."""
    if host.lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A hostname may resolve anywhere; only literal private addresses qualify.
        return False
    return not (address.is_unspecified or address.is_global or address.is_multicast)


def _validate_extra_host(host: str) -> None:
    """Extra listeners serve plain HTTP, so they may only sit on a private address.

    A VPN interface (WireGuard, Tailscale) encrypts the hop; a wildcard or a
    public address would put the bearer token on the open internet.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise RuntimeError(f"CONVEYOR_WEB_EXTRA_HOSTS entry is not an IP address: {host}") from None
    if address.is_unspecified or address.is_global or address.is_multicast:
        raise RuntimeError(f"CONVEYOR_WEB_EXTRA_HOSTS must be private addresses, not {host}")


def start_extra_listeners(server: "WebConsoleServer", settings: Any) -> list[threading.Thread]:
    """Accept on each extra address and hand connections to the same server.

    One server object keeps one LiveScreen, one rate limiter and one set of
    routine runs no matter which address a request arrived on.
    """
    port = int(settings.conveyor_web_port)
    threads = []
    for host in getattr(settings, "conveyor_web_extra_hosts", ()) or ():
        if host == settings.conveyor_web_host:
            continue
        thread = threading.Thread(
            target=_serve_extra_address, args=(server, host, port),
            name=f"conveyor-web-http-{host}", daemon=True,
        )
        thread.start()
        threads.append(thread)
    return threads


def _serve_extra_address(server: "WebConsoleServer", host: str, port: int) -> None:
    listener = None
    announced = False
    while listener is None:
        try:
            listener = socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET)
        except OSError as exc:
            # The VPN interface may come up after this service; keep trying.
            if not announced:
                logger.warning("Web Console cannot bind %s:%d yet (%s); retrying", host, port, exc)
                announced = True
            time.sleep(5)
    logger.info("Conveyor Web Console also listening on http://%s:%d", host, port)
    with listener:
        while True:
            try:
                request, client_address = listener.accept()
            except OSError:
                return
            # Same steps as BaseServer._handle_request_noblock.
            try:
                if server.verify_request(request, client_address):
                    server.process_request(request, client_address)
                else:
                    server.shutdown_request(request)
            except Exception:
                server.handle_error(request, client_address)
                server.shutdown_request(request)


def validate_codex_bin(settings: Any) -> None:
    backend = os.getenv("CONVEYOR_AGENT_BACKEND", "codex").strip().lower()
    if backend in ("pi", "pi-agent", "pi_agent") and getattr(settings, "codex_bin", "codex") == "codex":
        pi_bin = os.getenv("CONVEYOR_PI_BIN", "pi").strip() or "pi"
        resolved = shutil.which(pi_bin) if os.path.sep not in pi_bin else (pi_bin if Path(pi_bin).is_file() else None)
        if not resolved:
            raise RuntimeError(f"CONVEYOR_PI_BIN not found: {pi_bin}")
        return
    codex_bin = getattr(settings, "codex_bin", "") or ""
    if not codex_bin:
        raise RuntimeError(f"CODEX_BIN not found: {codex_bin}")
    resolved = None
    if os.path.sep in codex_bin or (os.path.altsep and os.path.altsep in codex_bin):
        path = Path(codex_bin).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            resolved = str(path)
    else:
        resolved = shutil.which(codex_bin)
    if not resolved:
        raise RuntimeError(f"CODEX_BIN not found: {codex_bin}")


def run_console(
    settings: Any,
    *,
    build_server: Callable[[WebControl, asyncio.AbstractEventLoop], WebConsoleServer],
    label: str,
) -> None:
    """Shared startup and shutdown for every web console entrypoint.

    Both ``web_console`` and ``web_console_takeover`` need the same order:
    finish tool registration on this thread, then start HTTP, then the
    background workers. Registration used to happen only in the takeover
    entrypoint, so the plain one could serve requests while the registry was
    still being imported.
    """
    # Tool modules import each other. Finish registration on the startup thread
    # before HTTP and background workers can concurrently import the registry.
    from personal_tools.registry import register_personal_tools
    register_personal_tools()

    runner = create_runtime_runner(settings)
    queue = get_job_queue()
    # The chat worker owns restart recovery. Merely starting the Web Console
    # must never relabel a live Telegram/Feishu job as interrupted.
    queue.configure(settings, runner, recover=False)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    control = WebControl(settings, runner, queue)
    server = build_server(control, loop)
    thread = threading.Thread(target=server.serve_forever, name="conveyor-web-http", daemon=True)
    thread.start()
    logger.info("%s listening on http://%s:%d", label, settings.conveyor_web_host, settings.conveyor_web_port)
    start_extra_listeners(server, settings)

    from conveyor.entrypoints.background_workers import start_background_workers
    workers = start_background_workers(loop, server, settings, runner)
    usage_refresh = workers.usage_refresh
    agent_retention_worker = workers.agent_retention_worker
    delegation_worker = workers.delegation_worker
    relay_consumer = workers.relay_consumer
    try:
        loop.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        worker_tasks = []
        if usage_refresh is not None:
            usage_refresh.cancel()
        if agent_retention_worker is not None:
            agent_retention_worker.cancel()
            worker_tasks.append(agent_retention_worker)
        if delegation_worker is not None:
            delegation_worker.stop()
            if delegation_worker.task is not None:
                worker_tasks.append(delegation_worker.task)
        if worker_tasks:
            loop.run_until_complete(asyncio.gather(*worker_tasks, return_exceptions=True))
        if relay_consumer is not None:
            relay_consumer.stop()
        server.shutdown()
        server.server_close()
        loop.stop()
        loop.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Conveyor Web Console")
    parser.add_argument("--check", action="store_true", help="validate configuration and exit")
    args = parser.parse_args()
    configure_logging(
        service_name="conveyor.web",
        level=logging.INFO,
        fmt="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = load_runtime_settings()
    validate_web_config(settings)
    if args.check:
        try:
            validate_codex_bin(settings)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
        print("web console configuration: ok")
        return

    run_console(
        settings,
        build_server=lambda control, loop: WebConsoleServer(
            (settings.conveyor_web_host, settings.conveyor_web_port),
            WebConsoleHandler,
            control=control,
            loop=loop,
            token=settings.conveyor_web_token,
        ),
        label="Conveyor Web Console",
    )


if __name__ == "__main__":
    main()
