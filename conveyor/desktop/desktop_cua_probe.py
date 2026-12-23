"""Active-app resolution and driver probe helpers for desktop_cua."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from conveyor.core.config import Settings


def get_active_app_macos() -> str:
    """Return the frontmost application name (best-effort, also on Linux)."""
    if sys.platform.startswith("linux"):
        from conveyor.desktop.desktop_linux_browser import LinuxBrowserController
        return LinuxBrowserController().active_app()
    try:
        cmd = [
            "osascript",
            "-e",
            'tell application "System Events" to get name of first application process whose frontmost is true',
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            name = (proc.stdout or "").strip()
            if name:
                return name
    except Exception:
        pass
    return "Unknown"


def get_app_name_for_pid(pid: int) -> str | None:
    """Resolve the OS process name for a unix pid (best-effort).

    Used for AX-targeted actions so allowlist/blocklist checks the *target*
    app (e.g. Calculator) instead of whatever is currently frontmost
    (often Codex / Terminal while the agent is driving).
    """
    if sys.platform.startswith("linux"):
        from conveyor.desktop.desktop_linux_browser import linux_process_app
        return linux_process_app(pid)
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return None
    if pid_int <= 0:
        return None
    try:
        cmd = [
            "osascript",
            "-e",
            f'tell application "System Events" to get name of first process whose unix id is {pid_int}',
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            name = (proc.stdout or "").strip()
            if name:
                return name
    except Exception:
        pass
    return None


def resolve_app_for_action(action: dict) -> str:
    """App name used for allowlist/blocklist for this action.

    Prefer the AX target pid's process name when present; otherwise the
    frontmost app. This prevents hands-free AX clicks on an allowed app
    from being rejected because Codex/Terminal is frontmost.
    """
    if not isinstance(action, dict):
        return get_active_app_macos()
    pid = action.get("pid")
    if pid is not None:
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            pid_int = 0
        if pid_int > 0:
            name = get_app_name_for_pid(pid_int)
            if name:
                return name
            # Pid was specified but unresolvable — do not fall back to a
            # different frontmost app (that reintroduces the false block).
            return "Unknown"
    return get_active_app_macos()


def _driver_binary(cmd: str) -> str:
    """First token of the driver command (the executable name/path)."""
    parts = shlex.split(cmd or "cua-driver mcp")
    return parts[0] if parts else "cua-driver"


def _extract_driver_socket(cmd: str | None = None, *, settings: Settings | None = None) -> str | None:
    """Extract optional daemon socket path from settings, env, or cmd flags."""
    if settings is not None:
        sock = getattr(settings, "conveyor_cua_driver_socket", None)
        if isinstance(sock, (str, Path)) and str(sock).strip():
            return str(sock).strip()
    env_sock = os.getenv("CONVEYOR_CUA_DRIVER_SOCKET") or os.getenv("CUA_DRIVER_SOCKET")
    if env_sock and env_sock.strip():
        return env_sock.strip()
    if cmd:
        try:
            parts = shlex.split(cmd)
        except ValueError:
            parts = []
        for i, token in enumerate(parts):
            if token == "--socket" and i + 1 < len(parts):
                return parts[i + 1].strip()
            if token.startswith("--socket="):
                return token.split("=", 1)[1].strip()
    return None


def probe_cua_driver(cmd: str | None = None, *, settings: Settings | None = None) -> dict:
    """Probe whether the Cua driver is available on this Mac.

    Returns metadata-only: {available, path, version, error}.
    Never raises; missing driver is an expected, reported state.
    """
    if cmd is None and settings is not None:
        cmd = settings.conveyor_cua_driver_cmd or "cua-driver mcp"
    cmd = cmd or "cua-driver mcp"
    binary = _driver_binary(cmd)
    path = shutil.which(binary)
    if not path:
        return {
            "available": False,
            "path": None,
            "version": None,
            "error": f"driver_not_found:{binary}",
        }
    # Best-effort version probe; failure is not fatal.
    version = None
    try:
        proc = subprocess.run(
            [path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            version = (proc.stdout or proc.stderr).strip().splitlines()[0][:64] or None
    except Exception:
        version = None
    daemon_running = None
    socket_path = _extract_driver_socket(cmd, settings=settings)
    if socket_path:
        try:
            status_proc = subprocess.run(
                [path, "--socket", socket_path, "status"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if status_proc.returncode != 0:
                return {
                    "available": False,
                    "path": path,
                    "version": version,
                    "permissions": None,
                    "error": f"driver_daemon_not_running:{socket_path}",
                }
            daemon_running = True
        except Exception:
            pass
    permissions = None
    try:
        perm_cmd = [path]
        if socket_path:
            perm_cmd.extend(["--socket", socket_path])
        perm_cmd.extend(["permissions", "status", "--json"])
        proc = subprocess.run(
            perm_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            parsed = json.loads(proc.stdout or "{}")
            if isinstance(parsed, dict):
                source = parsed.get("source") if isinstance(parsed.get("source"), dict) else {}
                status = parsed.get("status")
                if status is None and parsed.get("accessibility") is True and parsed.get("screen_recording") is True:
                    status = "granted"
                if daemon_running is None:
                    daemon_running = parsed.get("daemon_running")
                if daemon_running is None and source.get("attribution") == "driver-daemon":
                    daemon_running = True
                if sys.platform.startswith("linux") and daemon_running:
                    # Linux X11 has no macOS TCC; running daemon is fully functional
                    status = "granted"
                permissions = {
                    "status": status,
                    "daemon_running": daemon_running,
                    "accessibility": parsed.get("accessibility"),
                    "screen_recording": parsed.get("screen_recording"),
                    "screen_recording_capturable": parsed.get("screen_recording_capturable"),
                    "reason": parsed.get("reason"),
                }
    except Exception:
        permissions = None
    if permissions is None and daemon_running:
        permissions = {
            "status": "granted" if sys.platform.startswith("linux") else "unknown",
            "daemon_running": True,
            "accessibility": None,
            "screen_recording": None,
            "screen_recording_capturable": None,
            "reason": None,
        }
    return {
        "available": True,
        "path": path,
        "version": version,
        "permissions": permissions,
        "error": None,
    }
