"""desktop_cua.py — local Cua backend for the Mac desktop agent (P5.6).

This module runs ONLY on the operator's Mac, inside ``desktop_agent.py``.
It is the single place that talks to ``cua-driver`` (trycua/cua). The
VPS never receives Cua output and never reaches the driver over the
network — all execution stays local to the Mac (see
docs/desktop_security.md and the task brief).

Design:
- ``probe_cua_driver`` checks the driver binary exists before use.
- ``CuaDriver.status`` returns metadata ONLY (no screen content).
- ``CuaDriver.execute`` dispatches one action at a time:
  observe / click / type / hotkey / scroll / wait.
- The real transport uses the local ``cua-driver call`` CLI wrapper.
  ``cua-driver mcp`` remains the default config because it is the
  official MCP registration command, but Conveyor does not expose MCP
  over the network.
- Typed text and hotkey payloads are REDACTED in every log line.
- ``FakeCuaTransport`` provides a deterministic, network-free backend
  used by the smoke suite (``CONVEYOR_COMPUTER_BACKEND=fake`` style
  tests) and by ``desktop_computer_requests``-level loop tests.
"""
from __future__ import annotations

import base64
import json
import logging
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from conveyor.core.config import Settings
from conveyor.desktop.desktop_computer_policy import (
    action_enforces_app_allowlist,
    check_app_allowlist_blocklist,
    redact_computer_action,
    validate_ax_fields,
)
from conveyor.desktop.desktop_cua_fake import (
    CuaTransport,
    FakeCuaTransport,
)
from conveyor.desktop.desktop_cua_probe import (
    _driver_binary,
    _extract_driver_socket,
    get_active_app_macos,
    get_app_name_for_pid,
    probe_cua_driver,
    resolve_app_for_action,
)
from conveyor.desktop.desktop_cua_results import (
    _copy_optional,
    _driver_stdout_code,
    _extract_first_string,
    _observe_result_from_meta,
    _result_from_call,
    _safe_error_from_tool_result,
)
from conveyor.desktop.desktop_cua_screenshots import (
    _png_dimensions,
    _prepare_cua_screenshot_path,
    _record_existing_cua_screenshot,
    _save_cua_screenshot,
)
from conveyor.desktop.desktop_cua_windows import (
    _ELEMENT_TOKEN,
    _extract_element_hints,
    _frame_box,
    _fresh_element_token,
    _is_chrome_app,
    _match_listed_window,
    _point_is_desktop_center,
    _token_under_point,
    _window_frame,
    _window_local_point,
    _xy,
    summarize_windows,
)
from conveyor.desktop.desktop_cua_observe import (
    CuaObserveMixin,
)
from conveyor.desktop.desktop_cua_click import (
    CuaClickMixin,
)

logger = logging.getLogger("desktop_cua")


# ---- transports -------------------------------------------------------------

class LocalCuaTransport(CuaObserveMixin, CuaClickMixin, CuaTransport):
    """Real transport: shells out to the local ``cua-driver`` CLI wrapper.

    ``cua-driver mcp`` is an MCP stdio server, not a one-shot JSON CLI.
    The same binary also exposes ``cua-driver call <tool> [json]``, which
    is the local wrapper path used here. This keeps Cua off the network
    and behind a single local binary. Inactive / unavailable driver
    degrades gracefully to a structured error the agent can report back.
    """

    def __init__(self, cmd: str, *, settings: Settings, timeout_seconds: int = 120):
        self.cmd = cmd or "cua-driver mcp"
        self.settings = settings
        self.timeout_seconds = timeout_seconds
        self.binary = _driver_binary(self.cmd)
        self.socket_path = _extract_driver_socket(self.cmd, settings=self.settings)

    def execute(self, action: dict, node_id: str) -> dict:
        probe = probe_cua_driver(self.cmd, settings=self.settings)
        if not probe.get("available"):
            return {
                "result_ok": False,
                "error": probe.get("error", "driver_unavailable"),
                "action_type": action.get("action"),
                "node_id": node_id,
            }
        # A task may name its target app. Resolve and activate it locally so
        # observation and AX hints come from the intended window, even when
        # the agent itself is currently frontmost.
        target_error = self._prepare_target_app(action)
        if target_error:
            return {
                "result_ok": False,
                "error": target_error,
                "action_type": action.get("action"),
                "node_id": node_id,
            }
        # Target app (pid) for AX actions; frontmost otherwise.
        # Observe/wait: blocklist only — allowlist would kill planner's first
        # observe while Codex is frontmost under Calculator-only allowlist.
        active_app = resolve_app_for_action(action)
        act_name = action.get("action") if isinstance(action, dict) else None
        # With a non-empty app allowlist, bare x/y clicks cannot prove they
        # target an allowed app (frontmost is often Codex). Require AX.
        allowed_apps = getattr(self.settings, "conveyor_computer_allowed_apps", ()) or ()
        if (
            act_name == "click"
            and allowed_apps
            and not any(
                action.get(k) is not None
                for k in ("pid", "window_id", "element_index", "element_token")
            )
        ):
            return {
                "result_ok": False,
                "error": "ax_required_when_app_allowlist_set",
                "action_type": "click",
                "node_id": node_id,
                "active_app": active_app,
            }
        is_ok, reason = check_app_allowlist_blocklist(
            self.settings,
            active_app,
            enforce_allowlist=action_enforces_app_allowlist(action),
        )
        if not is_ok:
            return {
                "result_ok": False,
                "error": reason,
                "action_type": action.get("action"),
                "node_id": node_id,
                "active_app": active_app,
            }
        # Log only the redacted action — never the raw payload.
        logger.info("cua execute (redacted): %s", json.dumps(redact_computer_action(action)))
        act = action.get("action")
        if act == "wait":
            res = self._wait(action, node_id)
        elif act == "observe":
            res = self._observe(action, node_id)
        elif act == "click":
            res = self._click(action, node_id)
        elif act == "type":
            res = self._type_text(action, node_id)
        elif act == "hotkey":
            res = self._hotkey(action, node_id)
        elif act == "scroll":
            res = self._scroll(action, node_id)
        else:
            res = {
                "result_ok": False,
                "error": "unknown_action",
                "action_type": act,
                "node_id": node_id,
            }
        res["active_app"] = active_app
        return res

    def _prepare_target_app(self, action: dict) -> str | None:
        """Resolve ``target_app`` to a pid and foreground it.

        A named app that is installed but not running is launched, then
        brought to the front. An unknown name is still reported as missing.
        """
        if not isinstance(action, dict):
            return None
        # The shared Linux VPS needs a real X11 browser window, not a
        # name from cua-driver's often incomplete installed-app list.
        # Browser is a fixed capability, never an arbitrary executable.
        if sys.platform.startswith("linux"):
            from conveyor.desktop.desktop_linux_browser import LinuxBrowserController, canonical_browser
            target = action.get("target_app")
            named = canonical_browser(target) if target else None
            if target and named is None:
                # Existing, policy-approved PIDs may still be inspected. Linux
                # must never fall through to the macOS installed-app launcher.
                return None if action.get("pid") is not None else "target_app_not_found"
            # Strings and other model-controlled values are not a launch flag.
            if action.get("ensure_browser") is True or named:
                try:
                    expected_pid = int(action["pid"]) if action.get("pid") is not None else None
                    expected_window = int(action["window_id"]) if action.get("window_id") is not None else None
                except (TypeError, ValueError):
                    return "target_identity_conflict"
                browser = LinuxBrowserController().ensure(
                    str(named or "Browser"),
                    allowed_apps=tuple(getattr(self.settings, "conveyor_computer_allowed_apps", ()) or ()),
                    blocked_apps=tuple(getattr(self.settings, "conveyor_computer_blocked_apps", ()) or ()),
                    expected_pid=expected_pid,
                    expected_window=expected_window,
                )
                if not browser.get("ok"):
                    return str(browser.get("error") or "browser_unavailable")
                # Verified pair only. ensure() refuses a contradictory pid
                # or window instead of focusing a different one.
                action["pid"] = int(browser["pid"])
                action["window_id"] = int(browser["window_id"])
                return None
        if not action.get("target_app"):
            return None
        if action.get("pid") is not None:
            return None
        wanted = str(action.get("target_app") or "").strip().lower()
        if not wanted or len(wanted) > 128:
            return "invalid_target_app"
        listed = self._call_tool("list_apps", {}, timeout=20)
        if not listed.get("ok"):
            return "target_app_list_failed"
        data = listed.get("data") or {}
        apps = data.get("apps") if isinstance(data, dict) else None
        if not isinstance(apps, list):
            return "target_app_list_invalid"
        exact = []
        suffix = []
        for app in apps:
            if not isinstance(app, dict):
                continue
            name = str(app.get("name") or app.get("app_name") or "").strip()
            lowered = name.lower()
            if not lowered:
                continue
            if lowered == wanted:
                exact.append(app)
            elif lowered.endswith(" " + wanted):
                # "Chrome" is the whole last word of "Google Chrome".
                suffix.append(app)
        if exact:
            matches = exact
        elif len(suffix) == 1:
            matches = suffix
        else:
            # Several vendor-prefixed apps, or none: do not guess.
            return "target_app_not_found"
        app = next((item for item in matches if item.get("running")), matches[0])
        if not app.get("running") or not app.get("pid"):
            app = self._launch_listed_app(app)
            if app is None:
                return "target_app_not_running"
        try:
            pid = int(app["pid"])
        except (TypeError, ValueError):
            return "target_app_pid_invalid"
        activated = self._call_tool("bring_to_front", {"pid": pid}, timeout=20)
        if not activated.get("ok"):
            return "target_app_activate_failed"
        action["pid"] = pid
        return None

    def _launch_listed_app(self, app: dict) -> dict | None:
        """Start an installed app and return the refreshed running record."""
        args: dict[str, Any] = {}
        launch_path = app.get("launch_path")
        name = str(app.get("name") or app.get("app_name") or "").strip()
        if isinstance(launch_path, str) and launch_path.strip():
            args["launch_path"] = launch_path.strip()
        elif name:
            args["name"] = name
        else:
            return None
        launched = self._call_tool("launch_app", args, timeout=30)
        if not launched.get("ok"):
            return None
        data = launched.get("data") if isinstance(launched.get("data"), dict) else {}
        try:
            pid = int(data.get("pid"))
        except (TypeError, ValueError):
            pid = None
        if pid:
            return {"name": name, "pid": pid, "running": True}
        listed = self._call_tool("list_apps", {}, timeout=20)
        apps = (listed.get("data") or {}).get("apps") if listed.get("ok") else None
        if not isinstance(apps, list):
            return None
        for item in apps:
            if not isinstance(item, dict):
                continue
            item_name = str(item.get("name") or item.get("app_name") or "").strip()
            if item_name.lower() != name.lower() or not item.get("running"):
                continue
            try:
                return {"name": item_name, "pid": int(item.get("pid")), "running": True}
            except (TypeError, ValueError):
                return None
        return None

    def _call_tool(self, tool: str, args: dict | None = None, *, timeout: int | None = None) -> dict:
        cmd = [self.binary]
        if self.socket_path:
            cmd.extend(["--socket", self.socket_path])
        cmd.extend(["call", tool])
        if args is not None:
            cmd.append(json.dumps(args, ensure_ascii=False))
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "driver_timeout"}
        except Exception as exc:  # pragma: no cover - defensive
            return {"ok": False, "error": f"driver_error:{type(exc).__name__}"}
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            detail = err[0][:120] if err else ""
            if not detail:
                detail = _driver_stdout_code(proc.stdout or "")
            if "background_unavailable" in detail and isinstance(args, dict) and args.get("delivery_mode") != "foreground":
                retry_args = dict(args, delivery_mode="foreground")
                return self._call_tool(tool, retry_args, timeout=timeout)
            suffix = f":{detail}" if detail else ""
            return {"ok": False, "error": f"driver_exit_{proc.returncode}{suffix}"}
        try:
            out = json.loads(proc.stdout or "")
        except (ValueError, TypeError):
            return {"ok": False, "error": "driver_invalid_response"}
        if not isinstance(out, dict):
            return {"ok": False, "error": "driver_invalid_response"}
        if out.get("isError") is True:
            return {"ok": False, "error": _safe_error_from_tool_result(out)}
        return {"ok": True, "data": out}

    def _linux_keyboard_blocked(self, action: dict) -> str | None:
        """On Linux, refuse keys unless the verified window is still in front.

        macOS keeps AX delivery to a background pid; that path is unchanged.
        """
        if not sys.platform.startswith("linux"):
            return None
        if not isinstance(action, dict):
            return None
        if action.get("pid") is None and action.get("window_id") is None:
            return None
        from conveyor.desktop.desktop_linux_browser import LinuxBrowserController
        if LinuxBrowserController().keyboard_target_ready(action.get("pid"), action.get("window_id")):
            return None
        return "keyboard_target_not_foreground"

    def _type_text(self, action: dict, node_id: str) -> dict:
        blocked = self._linux_keyboard_blocked(action)
        if blocked:
            return {"result_ok": False, "error": blocked, "action_type": "type", "node_id": node_id}
        pid = action.get("pid")
        if pid is None:
            return {
                "result_ok": False,
                "error": "pid_required_for_type_text",
                "action_type": "type",
                "node_id": node_id,
            }
        args = {"pid": int(pid), "text": str(action.get("text", ""))}
        _copy_optional(action, args, ("window_id", "element_index", "element_token", "x", "y", "delivery_mode"))
        if sys.platform.startswith("linux") and "delivery_mode" not in args:
            args["delivery_mode"] = "foreground"
        called = self._call_tool("type_text", args)
        result = _result_from_call(called, "type", node_id)
        if result.get("result_ok"):
            result["text_len"] = len(action.get("text", "") or "")
        return result

    def _hotkey(self, action: dict, node_id: str) -> dict:
        blocked = self._linux_keyboard_blocked(action)
        if blocked:
            return {"result_ok": False, "error": blocked, "action_type": "hotkey", "node_id": node_id}
        pid = action.get("pid")
        if pid is None:
            return {
                "result_ok": False,
                "error": "pid_required_for_hotkey",
                "action_type": "hotkey",
                "node_id": node_id,
            }
        keys = action.get("keys")
        if not isinstance(keys, list) or not keys:
            return {"result_ok": False, "error": "bad_keys", "action_type": "hotkey", "node_id": node_id}
        args = {"pid": int(pid), "keys": [str(k) for k in keys]}
        _copy_optional(action, args, ("window_id", "x", "y", "delivery_mode"))
        if sys.platform.startswith("linux") and "delivery_mode" not in args:
            args["delivery_mode"] = "foreground"
        called = self._call_tool("hotkey", args)
        result = _result_from_call(called, "hotkey", node_id)
        if result.get("result_ok"):
            result["keys_len"] = len(keys)
        return result

    def _scroll(self, action: dict, node_id: str) -> dict:
        pid = action.get("pid")
        if pid is None:
            return {
                "result_ok": False,
                "error": "pid_required_for_scroll",
                "action_type": "scroll",
                "node_id": node_id,
            }
        dx = float(action.get("dx", 0) or 0)
        dy = float(action.get("dy", 0) or 0)
        if abs(dx) > abs(dy):
            direction = "right" if dx > 0 else "left"
            amount = max(1, min(50, int(abs(dx) / 120) or 1))
        else:
            direction = "down" if dy < 0 else "up"
            amount = max(1, min(50, int(abs(dy) / 120) or 1))
        args = {"pid": int(pid), "direction": direction, "amount": amount, "by": "line"}
        _copy_optional(action, args, ("window_id", "element_index", "element_token", "x", "y", "delivery_mode"))
        if sys.platform.startswith("linux") and "delivery_mode" not in args:
            args["delivery_mode"] = "foreground"
        called = self._call_tool("scroll", args)
        return _result_from_call(called, "scroll", node_id)

    def _wait(self, action: dict, node_id: str) -> dict:
        seconds = max(0, min(30, float(action.get("seconds", 0) or 0)))
        time.sleep(seconds)
        return {"result_ok": True, "action_type": "wait", "node_id": node_id}


# ---- driver facade ----------------------------------------------------------

@dataclass
class CuaDriver:
    """High-level facade used by the desktop agent's computer poll loop."""

    settings: Settings
    node_id: str = ""
    transport: CuaTransport | None = None

    def __post_init__(self) -> None:
        if self.node_id == "":
            self.node_id = self.settings.conveyor_desktop_node_id or "macbook-payton"
        if self.transport is None:
            self.transport = LocalCuaTransport(
                self.settings.conveyor_cua_driver_cmd or "cua-driver mcp",
                settings=self.settings,
            )
        else:
            self.transport.settings = self.settings

    def status(self) -> dict:
        """Metadata-only status: driver availability + screen shape."""
        probe = probe_cua_driver(self.settings.conveyor_cua_driver_cmd, settings=self.settings)
        return {
            "available": bool(probe.get("available")),
            "driver_path": probe.get("path"),
            "driver_version": probe.get("version"),
            "permissions": probe.get("permissions"),
            "node_id": self.node_id,
            "mode": "local_cua",
            "note": "Cua execution stays local to this Mac; never exposed to the network.",
        }

    def execute(self, action: dict) -> dict:
        """Execute one action; always returns an allow-listed result dict."""
        if not isinstance(action, dict):
            return {"result_ok": False, "error": "bad_action", "action_type": "unknown", "node_id": self.node_id}
        act = action.get("action")
        if act not in ("observe", "click", "type", "hotkey", "scroll", "wait"):
            return {
                "result_ok": False,
                "error": "disallowed_action",
                "action_type": act,
                "node_id": self.node_id,
            }
        result = self.transport.execute(action, self.node_id)
        # Force allow-listed fields only (defence in depth before upload).
        return self._allow_list(result)

    @staticmethod
    def _allow_list(result: dict) -> dict:
        allowed = {
            "screenshot_id", "sha256", "width", "height", "obs_text_len",
            "obs_text_preview", "action_type", "action_redacted", "result_ok",
            "effect", "path", "verified", "error", "node_id", "created_at",
            "keys_len", "text_len", "click_method", "active_app",
            "pid", "window_id", "ax_app", "element_hints", "windows",
            "browser_page_state",
        }
        return {k: v for k, v in result.items() if k in allowed}


def build_driver(settings: Settings, *, fake: bool = False, node_id: str = "") -> CuaDriver:
    """Construct a CuaDriver, optionally with the fake transport."""
    driver = CuaDriver(settings=settings, node_id=node_id)
    if fake:
        driver.transport = FakeCuaTransport(settings=settings)
    return driver
