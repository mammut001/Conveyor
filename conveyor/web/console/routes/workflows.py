"""Workflow routes for the Web Console."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any


def _get_workflows(handler: Any, path: str, parts: list[str]) -> None:
    settings = handler.server.control.settings
    if not getattr(settings, "workflows_enabled", False):
        handler._json(HTTPStatus.CONFLICT, {"error": "workflows are disabled"})
        return
    from conveyor.automation.durable_workflows import WorkflowNotFound
    store = handler.server.workflow_store()
    if path == "/api/workflows":
        handler._json(HTTPStatus.OK, {"items": store.list()})
    else:
        try:
            handler._json(HTTPStatus.OK, store.get(parts[2]))
        except WorkflowNotFound:
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})


def _post_workflows(handler: Any, path: str, parts: list[str], body: dict[str, Any]) -> None:
    settings = handler.server.control.settings
    if not getattr(settings, "workflows_enabled", False):
        handler._json(HTTPStatus.CONFLICT, {"error": "workflows are disabled"})
        return
    from conveyor.automation.durable_workflows import WorkflowConflict, WorkflowNotFound
    store = handler.server.workflow_store()
    try:
        if path == "/api/workflows":
            result = store.create(
                title=body.get("title"), steps=body.get("steps"),
                request_id=body.get("request_id"),
            )
            handler._json(HTTPStatus.CREATED, result)
        else:
            result = store.transition(
                parts[2], action=body.get("action"),
                expected_revision=body.get("expected_revision"),
                request_id=body.get("request_id"),
            )
            handler._json(HTTPStatus.OK, result)
    except WorkflowNotFound:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
    except WorkflowConflict as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": str(exc)})
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
    return


def handle_get(handler: Any, path: str, parts: list[str]) -> bool:
    if path == "/api/workflows" or (len(parts) == 3 and parts[:2] == ["api", "workflows"]):
        _get_workflows(handler, path, parts)
        return True
    return False


def handle_post(handler: Any, path: str, parts: list[str], body: dict[str, Any]) -> bool:
    if path == "/api/workflows" or (
        len(parts) == 4 and parts[:2] == ["api", "workflows"] and parts[3] == "action"
    ):
        _post_workflows(handler, path, parts, body)
        return True
    return False
