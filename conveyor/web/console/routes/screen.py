"""Live screen status, frame, control, launch, and input routes for the Web Console."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any

from conveyor.desktop.live_screen import LiveScreen, LiveScreenError


def _screen(handler, agent_id: str) -> LiveScreen | None:
    """Resolve the screen for a request; answers 404 itself when unknown."""
    screen = handler.server.screen_for(agent_id)
    if screen is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "agent not found"})
    return screen


def _screen_frame(handler, query: dict[str, list[str]]) -> None:
    """Long-poll for the next live screen frame; 204 when nothing changed."""
    since = int((query.get("since") or ["0"])[0])
    screen = _screen(handler, str((query.get("agent") or [""])[0]))
    if screen is None:
        return
    try:
        frame = screen.frame(since=since)
    except LiveScreenError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return
    no_store = ("Cache-Control", "no-store")
    if frame is None:
        handler._headers(HTTPStatus.NO_CONTENT, "image/jpeg", 0, extra_headers=[no_store])
        return
    seq, data, (width, height), (pointer_x, pointer_y) = frame
    handler._headers(HTTPStatus.OK, "image/jpeg", len(data), extra_headers=[
        no_store, ("X-Frame-Seq", str(seq)),
        ("X-Screen-Width", str(width)), ("X-Screen-Height", str(height)),
        ("X-Pointer-X", str(pointer_x)), ("X-Pointer-Y", str(pointer_y)),
    ])
    handler.wfile.write(data)


def _get_screen_status(handler: Any, query: dict[str, list[str]]) -> None:
    screen = _screen(handler, str((query.get("agent") or [""])[0]))
    if screen is not None:
        handler._json(HTTPStatus.OK, screen.status())


def _post_screen_control(handler: Any, body: Any) -> None:
    action = str(body.get("action", "")).strip().lower()
    if action not in ("take", "release"):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "action must be take or release"})
        return
    screen = _screen(handler, str(body.get("agent") or ""))
    if screen is None:
        return
    try:
        result = screen.take_control() if action == "take" else screen.release_control()
    except LiveScreenError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return
    handler._json(HTTPStatus.OK, result)


def _post_screen_launch(handler: Any, body: Any) -> None:
    # Ask the desktop supervisor to open the agent's browser. The
    # console itself never starts desktop programs.
    from conveyor.agents import agents
    from conveyor.entrypoints.agent_desktops import request_browser
    agent_id = str(body.get("agent") or "")
    settings = getattr(handler.server.control, "settings", None)
    agent = agents.AgentStore(settings).get(agent_id) if agents.desktops_enabled(settings) else None
    if agent is None or agent["archived"] or agent["display"] is None:
        handler._json(HTTPStatus.CONFLICT, {"error": "this agent has no desktop of its own"})
        return
    request_browser(settings, agent_id)
    handler._json(HTTPStatus.ACCEPTED, {"ok": True})


def _post_screen_input(handler: Any, body: Any) -> None:
    screen = _screen(handler, str(body.get("agent") or ""))
    if screen is None:
        return
    try:
        result = screen.send_input(body.get("events"))
    except LiveScreenError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return
    handler._json(HTTPStatus.OK, result)


def handle_get(handler: Any, path: str, query: dict[str, list[str]]) -> bool:
    if path == "/api/screen/status":
        _get_screen_status(handler, query)
        return True
    if path == "/api/screen/frame":
        _screen_frame(handler, query)
        return True
    return False


def handle_post(handler: Any, path: str, body: Any) -> bool:
    if path == "/api/screen/control":
        _post_screen_control(handler, body)
        return True
    if path == "/api/screen/launch":
        _post_screen_launch(handler, body)
        return True
    if path == "/api/screen/input":
        _post_screen_input(handler, body)
        return True
    return False
