"""Webhook receiver route for the Web Console."""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from http import HTTPStatus
from typing import Any

from conveyor.core.config import load_runtime_settings
from conveyor.web.console.http_base import MAX_BODY_BYTES

logger = logging.getLogger("conveyor.web")


def audit(hook_id: str, status_code: int, event_type: str) -> None:
    prefix = hook_id[:8] if len(hook_id) >= 8 else hook_id
    logger.info("webhook delivery [%s] status=%d event=%s", prefix, status_code, event_type)


def receive(handler: Any, hook_id: str) -> None:
    raw_event = handler.headers.get("X-GitHub-Event") or handler.headers.get("X-Conveyor-Event") or "webhook"
    event_type = re.sub(r"[^A-Za-z0-9_.-]", "", str(raw_event))[:64] or "webhook"

    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        settings = load_runtime_settings()

    from conveyor.automation import routines

    # 1. Flag off or unknown hook_id -> 404 {"error": "not found"} (drain body).
    webhooks_on = bool(getattr(settings, "webhooks_enabled", False))
    routines_on = bool(getattr(settings, "routines_enabled", False))
    if not (webhooks_on and routines_on):
        handler._drain_body()
        audit(hook_id, HTTPStatus.NOT_FOUND, event_type)
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        return

    hook = routines.get_hook_by_id(settings, hook_id)
    if hook is None:
        handler._drain_body()
        audit(hook_id, HTTPStatus.NOT_FOUND, event_type)
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        return

    # 2. Content-Length required, <= 65536 (existing MAX_BODY_BYTES) else 413; read raw bytes exactly once.
    if "Transfer-Encoding" in handler.headers:
        handler.close_connection = True
        audit(hook_id, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, event_type)
        handler._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "invalid content length"})
        return

    cl_header = handler.headers.get("Content-Length")
    if cl_header is None or not cl_header.strip():
        handler._drain_body()
        audit(hook_id, HTTPStatus.LENGTH_REQUIRED, event_type)
        handler._json(HTTPStatus.LENGTH_REQUIRED, {"error": "content-length required"})
        return

    try:
        length = int(cl_header.strip())
    except ValueError:
        handler.close_connection = True
        audit(hook_id, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, event_type)
        handler._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "invalid content length"})
        return

    if length < 0 or length > MAX_BODY_BYTES:
        handler.close_connection = True
        audit(hook_id, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, event_type)
        handler._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload too large"})
        return

    raw_body = handler.rfile.read(length)
    if len(raw_body) < length:
        handler.close_connection = True
        audit(hook_id, HTTPStatus.BAD_REQUEST, event_type)
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "incomplete body"})
        return

    # 3. Signature header X-Conveyor-Signature or GitHub's X-Hub-Signature-256
    sig_header = handler.headers.get("X-Conveyor-Signature") or handler.headers.get("X-Hub-Signature-256") or ""
    if not sig_header or not routines.verify_signature(hook["secret"], raw_body, sig_header):
        audit(hook_id, HTTPStatus.UNAUTHORIZED, event_type)
        handler._json(HTTPStatus.UNAUTHORIZED, {"error": "invalid signature"})
        return

    # 4. Delivery id from X-Conveyor-Delivery or X-GitHub-Delivery (optional; max 200 chars).
    delivery_id = handler.headers.get("X-Conveyor-Delivery") or handler.headers.get("X-GitHub-Delivery")
    if delivery_id:
        delivery_id = delivery_id.strip()[:200]
        # Read-only here: a delivery rejected below (paused / busy) must stay
        # retryable with the same id. It is recorded only once accepted.
        if routines.delivery_seen(settings, hook_id, delivery_id):
            audit(hook_id, HTTPStatus.OK, event_type)
            handler._json(HTTPStatus.OK, {"ok": True, "duplicate": True})
            return

    # 5. Routine paused (enabled=0) -> 409 {"error": "routine is paused"}.
    routine = routines.get_routine(settings, hook["routine_id"])
    if routine is None:
        audit(hook_id, HTTPStatus.NOT_FOUND, event_type)
        handler._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
        return

    if not routine.get("enabled", True):
        audit(hook_id, HTTPStatus.CONFLICT, event_type)
        handler._json(HTTPStatus.CONFLICT, {"error": "routine is paused"})
        return

    # 6. Rate limit: at most one run in flight per routine and at most one accepted delivery per 10 seconds per hook -> 429 {"error": "busy"} with Retry-After.
    now = time.time()
    routine_id = int(routine["id"])
    with getattr(handler.server, "_rate_limit_lock", threading.Lock()):
        active = getattr(handler.server, "_active_routine_runs", None)
        if active is None:
            handler.server._active_routine_runs = set()
            active = handler.server._active_routine_runs
        last_accepted_map = getattr(handler.server, "_hook_last_accepted", None)
        if last_accepted_map is None:
            handler.server._hook_last_accepted = {}
            last_accepted_map = handler.server._hook_last_accepted

        if routine_id in active:
            audit(hook_id, HTTPStatus.TOO_MANY_REQUESTS, event_type)
            handler._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "busy"}, extra_headers=[("Retry-After", "10")])
            return

        last_time = last_accepted_map.get(hook_id, 0.0)
        elapsed = now - last_time
        if elapsed < 10.0:
            retry_after = max(1, int(10.0 - elapsed + 0.999))
            audit(hook_id, HTTPStatus.TOO_MANY_REQUESTS, event_type)
            handler._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "busy"}, extra_headers=[("Retry-After", str(retry_after))])
            return

        if delivery_id and not routines.record_delivery(settings, hook_id, delivery_id):
            audit(hook_id, HTTPStatus.OK, event_type)
            handler._json(HTTPStatus.OK, {"ok": True, "duplicate": True})
            return
        last_accepted_map[hook_id] = now
        active.add(routine_id)

    routines.record_hook_fired(settings, hook_id)

    # 7. Accept: 202 {"ok": true, "accepted": true} immediately; schedule the run on console loop
    formatted_payload = routines.format_webhook_payload(raw_body)
    event_dict = {"type": event_type, "payload": formatted_payload}

    runner = getattr(handler.server.control, "runner", None)

    async def _do_run():
        try:
            await routines.run_single_routine(
                settings, runner, routine, trigger="webhook", event=event_dict
            )
        except Exception:
            logger.exception("Webhook routine execution failed for routine #%d", routine_id)
        finally:
            with getattr(handler.server, "_rate_limit_lock", threading.Lock()):
                getattr(handler.server, "_active_routine_runs", set()).discard(routine_id)

    asyncio.run_coroutine_threadsafe(_do_run(), handler.server.loop)

    audit(hook_id, HTTPStatus.ACCEPTED, event_type)
    handler._json(HTTPStatus.ACCEPTED, {"ok": True, "accepted": True})
