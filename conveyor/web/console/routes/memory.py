"""Memory, notes, and session search routes for the Web Console."""
from __future__ import annotations

import logging
import sqlite3
from http import HTTPStatus
from typing import Any

logger = logging.getLogger("conveyor.web")


def notes_route(handler: Any, method: str, parts: list[str], query: dict[str, list[str]],
                body: dict[str, Any] | None = None) -> bool:
    """/api/memory/notes[/<id>]: the owner's view of the agent's own notes.

    Returns False when the path is not a notes route. Every error the owner
    can see is Chinese and carries a machine-readable ``code``.
    """
    if parts[:3] != ["api", "memory", "notes"] or len(parts) > 4:
        return False
    from conveyor.agents import agent_memory
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    if not agent_memory.enabled(settings):
        handler._json(HTTPStatus.CONFLICT, {"error": agent_memory.MESSAGES["disabled"],
                                         "code": "agent_notes_disabled"})
        return True
    body = body or {}
    status_for = {"not_found": HTTPStatus.NOT_FOUND, "notes_full": HTTPStatus.CONFLICT,
                  "duplicate": HTTPStatus.CONFLICT}
    try:
        if len(parts) == 3 and method == "GET":
            scope = (query.get("scope") or [agent_memory.GLOBAL_SCOPE])[0]
            handler._json(HTTPStatus.OK, agent_memory.api_list(settings, scope))
        elif len(parts) == 3 and method == "POST":
            scope = body.get("scope", agent_memory.GLOBAL_SCOPE)
            note = agent_memory.add_note(settings, scope, body.get("text"), "owner")
            handler._json(HTTPStatus.CREATED, {"ok": True, "note": note})
        elif len(parts) == 4 and method in ("PUT", "DELETE"):
            if not parts[3].isascii() or not parts[3].isdigit():
                raise agent_memory.AgentMemoryError("invalid_id")
            if method == "PUT":
                note = agent_memory.replace_note(settings, int(parts[3]), body.get("text"), "owner")
                handler._json(HTTPStatus.OK, {"ok": True, "note": note})
            elif agent_memory.remove_note(settings, int(parts[3])):
                handler._json(HTTPStatus.OK, {"ok": True, "deleted": int(parts[3])})
            else:
                raise agent_memory.AgentMemoryError("not_found")
        else:
            handler._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "不支持这个操作", "code": "method_not_allowed"})
    except agent_memory.AgentMemoryError as exc:
        handler._json(status_for.get(exc.code, HTTPStatus.BAD_REQUEST),
                   {"error": exc.message_zh, "code": exc.code})
    except (OSError, sqlite3.Error):
        logger.warning("agent notes API failed", exc_info=True)
        handler._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "笔记暂时读写不了，请稍后再试",
                                                    "code": "storage_unavailable"})
    return True


def _get_sessions_search(handler: Any, query: dict[str, list[str]]) -> None:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    raw_q = (query.get("q") or [""])[0].strip()
    if not raw_q:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "请输入搜索关键词（1 到 200 个字）。"})
        return
    if len(raw_q) > 200:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "搜索关键词不能超过 200 个字。"})
        return
    raw_limit = (query.get("limit") or [""])[0].strip()
    if not raw_limit:
        limit = 20
    else:
        try:
            limit = int(raw_limit)
        except ValueError:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "返回数量必须在 1 到 50 之间。"})
            return
        if limit < 1 or limit > 50:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "返回数量必须在 1 到 50 之间。"})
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
    handler._json(HTTPStatus.OK, {"results": results, "query": raw_q})


def _get_memory(handler: Any, query: dict[str, list[str]]) -> None:
    settings = handler._memory_settings()
    if settings is None:
        return
    from personal_tools import long_term_memory as ltm
    if getattr(settings, "memory_v2_enabled", False):
        from personal_tools import memory_v2 as ltm
    kind = (query.get("kind") or [""])[0].strip() or None
    kinds = (None, "profile", "facts", "log") if getattr(settings, "memory_v2_enabled", False) else (None, "profile", "log")
    if kind not in kinds:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid memory tier"})
        return
    q = (query.get("q") or [""])[0].strip()
    try:
        limit = max(1, min(500, int((query.get("limit") or ["200"])[0])))
    except ValueError:
        limit = 200
    owner = handler._memory_owner(settings, str((query.get("agent") or [""])[0]))
    if owner is None:
        return
    handler._json(HTTPStatus.OK, ltm.api_list(settings, q=q, kind=kind, limit=limit, owner=owner))


def _post_memory(handler: Any, body: dict[str, Any]) -> None:
    settings = handler._memory_settings()
    if settings is None:
        return
    from personal_tools import long_term_memory as ltm
    if getattr(settings, "memory_v2_enabled", False):
        from personal_tools import memory_v2 as ltm
    raw_text = body.get("text", body.get("content"))
    if not isinstance(raw_text, str):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "text is required"})
        return
    try:
        # Same filter as chat writes: one sentence, length cap, secrets refused.
        owner = handler._memory_owner(settings, str(body.get("agent") or ""))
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
        handler._json(HTTPStatus.OK, {"ok": False, "refused": True, "error": str(exc)})
        return
    resp = {"ok": True}
    resp.update(ltm.api_item(settings, row))
    handler._json(HTTPStatus.CREATED, resp)
    return


def _put_memory(handler: Any, parts: list[str], query: dict[str, list[str]], body: dict[str, Any]) -> None:
    settings = handler._memory_settings()
    if settings is None:
        return
    if not getattr(settings, "memory_v2_enabled", False):
        handler._feature_off("memory_v2_required")
        return
    if not parts[2].isascii() or not parts[2].isdigit() or not isinstance(body.get("text"), str):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "numeric memory id and text are required"})
        return
    from personal_tools import memory_v2
    owner = handler._memory_owner(settings, str((query.get("agent") or [""])[0]))
    if owner is None:
        return
    try:
        row = memory_v2.update_fact(settings, owner, int(parts[2]), body["text"])
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    if row is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "memory not found"})
        return
    handler._json(HTTPStatus.OK, {"ok": True, **memory_v2.api_item(settings, row)})
    return


def _delete_memory(handler: Any, parts: list[str], query: dict[str, list[str]]) -> None:
    settings = handler._memory_settings()
    if settings is None:
        return
    if not parts[2].isascii() or not parts[2].isdigit():
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid memory id"})
        return
    from personal_tools import long_term_memory as ltm
    owner = handler._memory_owner(settings, str((query.get("agent") or [""])[0]))
    if owner is None:
        return
    if getattr(settings, "memory_v2_enabled", False):
        from personal_tools import memory_v2 as ltm
    gone, status = ltm.forget_fact(settings, owner, f"#{parts[2]}")
    if status not in ("deleted", "purge_pending"):
        handler._json(HTTPStatus.NOT_FOUND, {"error": "memory not found"})
        return
    handler._json(HTTPStatus.OK, {"ok": True, "deleted": ltm.api_item(settings, gone[0]),
                               "purge_pending": status == "purge_pending"})
    return


def handle_get(handler: Any, path: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if notes_route(handler, "GET", parts, query):
        return True
    if path == "/api/memory/sessions/search":
        _get_sessions_search(handler, query)
        return True
    if path == "/api/memory":
        _get_memory(handler, query)
        return True
    return False


def handle_post(handler: Any, path: str, parts: list[str], query: dict[str, list[str]], body: dict[str, Any]) -> bool:
    if notes_route(handler, "POST", parts, query, body):
        return True
    if path == "/api/memory":
        _post_memory(handler, body)
        return True
    return False


def handle_put(handler: Any, path: str, parts: list[str], query: dict[str, list[str]], body: dict[str, Any]) -> bool:
    if notes_route(handler, "PUT", parts, query, body):
        return True
    if len(parts) == 3 and parts[:2] == ["api", "memory"]:
        _put_memory(handler, parts, query, body)
        return True
    return False


def handle_delete(handler: Any, path: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if notes_route(handler, "DELETE", parts, query):
        return True
    if len(parts) == 3 and parts[:2] == ["api", "memory"]:
        _delete_memory(handler, parts, query)
        return True
    return False
