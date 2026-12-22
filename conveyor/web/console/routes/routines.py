"""Routines and inbox routes for the Web Console."""
from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

logger = logging.getLogger("conveyor.web")


def _get_routines(handler: Any) -> None:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    if not getattr(settings, "routines_enabled", False):
        handler._feature_off("routines_disabled")
        return
    from conveyor.automation import routines
    handler._json(HTTPStatus.OK, {
        "routines": routines.list_routines(settings),
        "timezone": getattr(settings, "user_timezone", "America/Toronto") or "America/Toronto",
    })


def _get_inbox(handler: Any, query: dict[str, list[str]]) -> None:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    if not getattr(settings, "routines_enabled", False):
        handler._feature_off("routines_disabled")
        return
    limit = int((query.get("limit") or ["50"])[0])
    from conveyor.automation import routines
    items, unread = routines.list_inbox(settings, limit=limit)
    handler._json(HTTPStatus.OK, {"items": items, "unread": unread})


def _post_routines_or_inbox(handler: Any, path: str, parts: list[str], body: dict[str, Any]) -> bool:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    if not getattr(settings, "routines_enabled", False):
        handler._feature_off("routines_disabled")
        return True

    from conveyor.automation import routines
    if path == "/api/routines":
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
                    handler._json(HTTPStatus.NOT_FOUND, {"error": "agent not found"})
                    return True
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
            handler._json(HTTPStatus.CREATED, routine)
        except ValueError as exc:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return True
    elif len(parts) == 4 and parts[:2] == ["api", "routines"] and parts[3] == "hook":
        if not ((getattr(settings, "webhooks_enabled", False) or getattr(settings, "hooks_enabled", False)) and getattr(settings, "routines_enabled", False)):
            handler._feature_off("webhooks_disabled")
            return True
        routine_id_str = parts[2]
        if not routine_id_str.isascii() or not routine_id_str.isdigit():
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
            return True
        routine_id = int(routine_id_str)
        try:
            hook = routines.create_or_rotate_hook(settings, routine_id)
            handler._json(HTTPStatus.CREATED, {
                "hook_id": hook["hook_id"],
                "secret": hook["secret"],
                "path": hook["path"],
            })
        except KeyError:
            handler._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
        return True
    elif len(parts) == 4 and parts[:2] == ["api", "routines"] and parts[3] in ("pause", "resume", "run"):
        routine_id_str = parts[2]
        action = parts[3]
        if not routine_id_str.isascii() or not routine_id_str.isdigit():
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
            return True
        routine_id = int(routine_id_str)
        if action == "pause":
            r = routines.pause_routine(settings, routine_id)
            if not r:
                handler._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
                return True
            handler._json(HTTPStatus.OK, {"ok": True, "routine": r})
        elif action == "resume":
            r = routines.resume_routine(settings, routine_id)
            if not r:
                handler._json(HTTPStatus.NOT_FOUND, {"error": "routine not found"})
                return True
            handler._json(HTTPStatus.OK, {"ok": True, "routine": r})
        elif action == "run":
            try:
                runner = getattr(handler.server.control, "runner", None)
                run_record = handler._await(routines.run_routine_now(settings, routine_id, runner=runner), timeout=130)
                handler._json(HTTPStatus.OK, run_record)
            except ValueError as exc:
                handler._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except Exception:
                logger.exception("Routine run request failed")
                handler._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        return True
    elif path == "/api/inbox/read-all":
        marked = routines.mark_inbox_read_all(settings)
        handler._json(HTTPStatus.OK, {"ok": True, "marked": marked})
        return True
    elif len(parts) == 4 and parts[:2] == ["api", "inbox"] and parts[3] == "read":
        run_id_str = parts[2]
        if not run_id_str.isascii() or not run_id_str.isdigit():
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid run id"})
            return True
        run_id = int(run_id_str)
        ok = routines.mark_inbox_read(settings, run_id)
        handler._json(HTTPStatus.OK, {"ok": ok})
        return True
    return False


def _delete_routines(handler: Any, parts: list[str]) -> bool:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    if not getattr(settings, "routines_enabled", False):
        handler._feature_off("routines_disabled")
        return True
    if len(parts) == 4 and parts[:2] == ["api", "routines"] and parts[3] == "hook":
        if not ((getattr(settings, "webhooks_enabled", False) or getattr(settings, "hooks_enabled", False)) and getattr(settings, "routines_enabled", False)):
            handler._feature_off("webhooks_disabled")
            return True
        routine_id_str = parts[2]
        if not routine_id_str.isascii() or not routine_id_str.isdigit():
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
            return True
        routine_id = int(routine_id_str)
        from conveyor.automation import routines
        ok = routines.delete_hook(settings, routine_id)
        handler._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": True} if ok else {"error": "hook not found"})
        return True
    if len(parts) == 3 and parts[:2] == ["api", "routines"]:
        routine_id_str = parts[2]
        if not routine_id_str.isascii() or not routine_id_str.isdigit():
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid routine id"})
            return True
        routine_id = int(routine_id_str)
        from conveyor.automation import routines
        ok = routines.delete_routine(settings, routine_id)
        handler._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
        return True
    return False


def handle_get(handler: Any, path: str, query: dict[str, list[str]]) -> bool:
    if path == "/api/routines" or path.startswith("/api/routines"):
        _get_routines(handler)
        return True
    if path == "/api/inbox" or path.startswith("/api/inbox"):
        _get_inbox(handler, query)
        return True
    return False


def handle_post(handler: Any, path: str, parts: list[str], body: dict[str, Any]) -> bool:
    if path.startswith("/api/routines") or path.startswith("/api/inbox"):
        return _post_routines_or_inbox(handler, path, parts, body)
    return False


def handle_delete(handler: Any, path: str, parts: list[str]) -> bool:
    if path.startswith("/api/routines"):
        return _delete_routines(handler, parts)
    return False
