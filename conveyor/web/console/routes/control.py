"""System status, sessions, jobs, nodes, computer, teammate, and artifact routes for the Web Console."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any

# Newest messages returned by GET /api/sessions/<id> (polled by the page).
SESSION_DETAIL_MESSAGE_LIMIT = 200


def _artifact(handler, artifact_id: str) -> None:
    path = handler.server.control.artifact_path(artifact_id)
    if path is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "artifact not found"})
        return
    data = path.read_bytes()
    handler._headers(HTTPStatus.OK, "image/png", len(data))
    handler.wfile.write(data)


def _get_system_status(handler: Any) -> None:
    handler._json(HTTPStatus.OK, handler.server.control.system_status())


def _get_sessions(handler: Any) -> None:
    handler._json_poll(HTTPStatus.OK, {"sessions": handler.server.control.list_sessions()})


def _get_session(handler: Any, parts: list[str]) -> None:
    # The page polls this; a long session would otherwise grow every poll forever.
    item = handler.server.control.get_session(parts[2], message_limit=SESSION_DETAIL_MESSAGE_LIMIT)
    handler._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})


def _get_jobs(handler: Any, query: dict[str, list[str]]) -> None:
    limit = int((query.get("limit") or ["100"])[0])
    handler._json_poll(HTTPStatus.OK, {"jobs": handler.server.control.list_jobs(limit)})


def _get_job(handler: Any, parts: list[str]) -> None:
    item = handler.server.control.get_job(parts[2])
    handler._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})


def _get_job_events(handler: Any, parts: list[str], query: dict[str, list[str]]) -> None:
    after = int((query.get("after") or ["0"])[0])
    handler._json(HTTPStatus.OK, {"events": handler.server.control.events(parts[2], after)})


def _get_job_diff(handler: Any, parts: list[str]) -> None:
    item = handler._await(handler.server.control.diff(parts[2]))
    handler._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})


def _get_nodes(handler: Any) -> None:
    handler._json(HTTPStatus.OK, {"nodes": handler.server.control.nodes()})


def _get_computer_status(handler: Any) -> None:
    handler._json(HTTPStatus.OK, handler.server.control.computer_status())


def _get_teammate_status(handler: Any) -> None:
    handler._json(HTTPStatus.OK, handler.server.control.teammate_status())


def _get_node(handler: Any, parts: list[str]) -> None:
    item = next((node for node in handler.server.control.nodes() if node["id"] == parts[2]), None)
    handler._json(HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, item or {"error": "not found"})


def _post_session_action(handler: Any, parts: list[str]) -> None:
    if parts[3] == "delete":
        ok = handler.server.control.delete_session(parts[2])
    else:
        ok = handler.server.control.archive_session(parts[2])
    handler._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})


def _post_job_cancel(handler: Any, parts: list[str]) -> None:
    ok, message = handler._await(handler.server.control.cancel_job(parts[2]))
    handler._json(HTTPStatus.OK if ok else HTTPStatus.CONFLICT, {"ok": ok, "message": message})


def _post_job_decision(handler: Any, parts: list[str]) -> None:
    approval = handler.server.control.request_approval(parts[2], parts[3])
    handler._json(HTTPStatus.ACCEPTED, {"approval": approval})


def _post_computer_screenshot(handler: Any) -> None:
    result = handler.server.control.request_host_screen()
    handler._json(HTTPStatus.ACCEPTED if result.get("ok") else HTTPStatus.CONFLICT, result)


def _post_computer_stop(handler: Any) -> None:
    result = handler._await(handler.server.control.emergency_stop())
    handler._json(HTTPStatus.OK, {"ok": True, "result": result})


def _post_teammate_patrol(handler: Any, body: Any) -> None:
    force = bool(body.get("force", True))
    handler._json(HTTPStatus.OK, handler.server.control.teammate_run_patrol(force=force))


def _post_teammate_action(handler: Any, body: Any) -> None:
    action = str(body.get("action", "")).strip().lower()
    val = body.get("value")
    result = handler.server.control.teammate_action(action, val)
    handler._json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)


def _delete_session(handler: Any, parts: list[str]) -> None:
    ok = handler.server.control.archive_session(parts[2])
    handler._json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})


def handle_get(handler: Any, path: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if path == "/api/system/status":
        _get_system_status(handler)
        return True
    if path == "/api/sessions":
        _get_sessions(handler)
        return True
    if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
        _get_session(handler, parts)
        return True
    if path == "/api/jobs":
        _get_jobs(handler, query)
        return True
    if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
        _get_job(handler, parts)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "events":
        _get_job_events(handler, parts, query)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "diff":
        _get_job_diff(handler, parts)
        return True
    if path == "/api/nodes":
        _get_nodes(handler)
        return True
    if path == "/api/computer/status":
        _get_computer_status(handler)
        return True
    if path == "/api/teammate/status":
        _get_teammate_status(handler)
        return True
    if len(parts) == 3 and parts[:2] == ["api", "artifacts"]:
        _artifact(handler, parts[2])
        return True
    if len(parts) == 3 and parts[:2] == ["api", "nodes"]:
        _get_node(handler, parts)
        return True
    return False


def handle_post(handler: Any, path: str, parts: list[str], body: Any) -> bool:
    if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] in ("archive", "delete"):
        _post_session_action(handler, parts)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel":
        _post_job_cancel(handler, parts)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] in ("apply", "discard"):
        _post_job_decision(handler, parts)
        return True
    if path == "/api/computer/screenshot":
        _post_computer_screenshot(handler)
        return True
    if path == "/api/computer/stop":
        _post_computer_stop(handler)
        return True
    if path == "/api/teammate/patrol":
        _post_teammate_patrol(handler, body)
        return True
    if path == "/api/teammate/action":
        _post_teammate_action(handler, body)
        return True
    return False


def handle_delete(handler: Any, parts: list[str]) -> bool:
    if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
        _delete_session(handler, parts)
        return True
    return False
