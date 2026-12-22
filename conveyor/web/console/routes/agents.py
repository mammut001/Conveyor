"""Agent CRUD, library, and screenshot routes for the Web Console."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any

from conveyor.agents.agents import AgentError


def _get_agents(handler: Any) -> None:
    handler._json_poll(HTTPStatus.OK, handler.server.control.list_agents())


def _get_agent_library(handler: Any, parts: list[str]) -> None:
    library = handler.server.control.agent_library(parts[2])
    handler._json(HTTPStatus.OK if library else HTTPStatus.NOT_FOUND, library or {"error": "not found"})


def _get_agent_screenshot(handler: Any, parts: list[str]) -> None:
    png = handler.server.control.agent_screenshot_path(parts[2], parts[4])
    if png is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
    else:
        data = png.read_bytes()
        handler._headers(HTTPStatus.OK, "image/png", len(data), extra_headers=[("Cache-Control", "no-store")])
        handler.wfile.write(data)


def _post_agents(handler: Any, body: Any) -> None:
    if not handler._agents_on():
        return
    try:
        handler._json(HTTPStatus.CREATED, handler.server.control.save_agent(None, body))
    except AgentError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def _put_agent(handler: Any, parts: list[str], body: Any) -> None:
    if not handler._agents_on():
        return
    try:
        agent = handler.server.control.save_agent(parts[2], body)
    except AgentError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    handler._json(HTTPStatus.OK if agent else HTTPStatus.NOT_FOUND, agent or {"error": "not found"})
    return


def _delete_agent(handler: Any, parts: list[str]) -> None:
    if not handler._agents_on():
        return
    try:
        removed = handler.server.control.archive_agent(parts[2])
    except AgentError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    handler._json(HTTPStatus.OK if removed else HTTPStatus.NOT_FOUND, {"ok": removed} if removed else {"error": "not found"})
    return


def handle_get(handler: Any, path: str, parts: list[str]) -> bool:
    if path == "/api/agents":
        _get_agents(handler)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "library":
        _get_agent_library(handler, parts)
        return True
    if len(parts) == 5 and parts[:2] == ["api", "agents"] and parts[3] == "screenshots":
        _get_agent_screenshot(handler, parts)
        return True
    return False


def handle_post(handler: Any, path: str, body: Any) -> bool:
    if path == "/api/agents":
        _post_agents(handler, body)
        return True
    return False


def handle_put(handler: Any, parts: list[str], body: Any) -> bool:
    if len(parts) == 3 and parts[:2] == ["api", "agents"]:
        _put_agent(handler, parts, body)
        return True
    return False


def handle_delete(handler: Any, parts: list[str]) -> bool:
    if len(parts) == 3 and parts[:2] == ["api", "agents"]:
        _delete_agent(handler, parts)
        return True
    return False
