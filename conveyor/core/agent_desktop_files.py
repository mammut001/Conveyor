"""Where an agent's own desktop keeps its files, and how to ask for its browser."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

BROWSER_REQUEST_FILE = "want_browser"


def desktop_dir(settings: Any, agent_id: str) -> Path:
    """Private state of one agent's desktop (X authority, pids, requests)."""
    return Path(settings.codex_memory_root) / "state" / "agent_desktops" / agent_id


def xauthority_path(settings: Any, agent_id: str) -> Path:
    """The cookie file the agent's X server checks clients against."""
    return desktop_dir(settings, agent_id) / "Xauthority"


def client_xauthority_path() -> Path:
    """Where programs find the cookies of every agent display.

    The user's standard ~/.Xauthority, one entry per display number. It has to
    be that file: sandboxed (snap) browsers may read it but nothing under a
    hidden directory, so a per-agent file in the state directory is invisible
    to them.
    """
    return Path.home() / ".Xauthority"


def takeover_scope(agent_id: str) -> str:
    """Takeover lease scope of an agent's own desktop."""
    return f"agent:{agent_id}"


def request_browser(settings: Any, agent_id: str) -> None:
    """Ask the supervisor to open the agent's browser (idempotent, unprivileged)."""
    directory = desktop_dir(settings, agent_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / BROWSER_REQUEST_FILE).write_text(str(time.time()), encoding="utf-8")
