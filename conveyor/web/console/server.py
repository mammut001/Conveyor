"""Threaded HTTP server for the Web Console."""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

from conveyor.desktop.live_screen import LiveScreen

from .auth import (
    AuthFailureLimiter,
    _int_env_or,
)

if TYPE_CHECKING:
    from conveyor.web.web_control import WebControl

logger = logging.getLogger("conveyor.web")


class WebConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    # One poll opens up to nine connections; the default backlog of 5 drops some.
    request_queue_size = 128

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
