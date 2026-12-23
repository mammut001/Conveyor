"""HTTP plumbing, auth gate, and feature gates for the Web Console."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import unquote

logger = logging.getLogger("conveyor.web")
MAX_BODY_BYTES = 65_536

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


class ConsoleHttpHandler(BaseHTTPRequestHandler):
    server_version = "Conveyor"
    sys_version = ""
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

    def _if_none_match(self) -> str:
        # Fake handlers in tests often have no headers object at all.
        headers = getattr(self, "headers", None)
        if headers is None:
            return ""
        getter = getattr(headers, "get", None)
        if not callable(getter):
            return ""
        return str(getter("If-None-Match", "") or "").strip()

    def _json_poll(self, status: int, value: Any, extra_headers: list[tuple[str, str]] | None = None) -> None:
        """Polled list: weak ETag of the uncompressed body, or 304 when it matches.

        Only a 200 is conditional. The body itself still goes through ``_json``.
        """
        if int(status) != 200:
            self._json(status, value, extra_headers)
            return
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        etag = f'W/"{hashlib.sha256(raw).hexdigest()[:32]}"'
        if self._if_none_match() == etag:
            # Same Vary the 200 would have carried; no body, so no Content-Encoding.
            extra = [*(extra_headers or []), ("ETag", etag)]
            if len(raw) >= 1024 and self._accepts_gzip():
                extra.append(("Vary", "Accept-Encoding"))
            self._headers(HTTPStatus.NOT_MODIFIED, "application/json; charset=utf-8", 0, extra_headers=extra)
            return
        self._json(status, value, [*(extra_headers or []), ("ETag", etag)])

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
