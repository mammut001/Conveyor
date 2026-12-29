"""MCP connector routes for the Web Console."""
from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

logger = logging.getLogger("conveyor.web")


def _get_servers(handler: Any) -> None:
    settings = handler._mcp_settings()
    if settings is None:
        return
    from mcp_client import get_mcp_manager
    manager = get_mcp_manager()
    # Discover tools of enabled servers whose cached list is missing or stale
    # (same TTL as the chat loop), so the panel shows real status on first load.
    try:
        handler._await(manager.ensure_fresh(settings), timeout=60.0)
    except Exception:
        logger.warning("MCP discovery for status failed", exc_info=True)
    result = manager.get_servers_status(settings)
    handler._json(HTTPStatus.OK, result)


def _post_refresh(handler: Any, parts: list[str]) -> None:
    settings = handler._mcp_settings()
    if settings is None:
        return
    server_name = parts[3]
    from mcp_client import get_mcp_manager
    item, status = handler._await(get_mcp_manager().refresh_server(settings, server_name), timeout=60.0)
    handler._json(status, item)
    return


def _put_server(handler: Any, parts: list[str], body: dict[str, Any]) -> None:
    settings = handler._mcp_settings()
    if settings is None:
        return
    server_name = parts[3]
    if "enabled" not in body or not isinstance(body["enabled"], bool):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "enabled must be true or false"})
        return
    from mcp_client import get_mcp_manager
    item, status = get_mcp_manager().set_server_enabled(settings, server_name, body["enabled"])
    handler._json(status, item)
    return


def handle_get(handler: Any, path: str, parts: list[str]) -> bool:
    if path == "/api/mcp/servers":
        _get_servers(handler)
        return True
    return False


def handle_post(handler: Any, path: str, parts: list[str]) -> bool:
    if len(parts) == 5 and parts[:3] == ["api", "mcp", "servers"] and parts[4] == "refresh":
        _post_refresh(handler, parts)
        return True
    return False


def handle_put(handler: Any, path: str, parts: list[str], body: dict[str, Any]) -> bool:
    if len(parts) == 4 and parts[:3] == ["api", "mcp", "servers"]:
        _put_server(handler, parts, body)
        return True
    return False
