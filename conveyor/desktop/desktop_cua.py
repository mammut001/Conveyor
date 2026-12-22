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

logger = logging.getLogger("desktop_cua")


# ---- transports -------------------------------------------------------------

class LocalCuaTransport(CuaTransport):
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
        matches = []
        for app in apps:
            if not isinstance(app, dict):
                continue
            name = str(app.get("name") or app.get("app_name") or "").strip()
            if name.lower() == wanted:
                matches.append(app)
        if not matches:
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

    def _observe(self, action: dict, node_id: str) -> dict:
        called = self._call_tool("screenshot", timeout=60)
        if called.get("ok"):
            data = called.get("data") or {}
            png_b64 = _extract_first_string(data, ("screenshot_png_b64", "image_png", "data"))
            if png_b64:
                try:
                    png = base64.b64decode(png_b64, validate=True)
                except Exception:
                    return {
                        "result_ok": False,
                        "error": "screenshot_bad_base64",
                        "action_type": "observe",
                        "node_id": node_id,
                    }
                meta = _save_cua_screenshot(self.settings, png, node_id=node_id)
                res = _observe_result_from_meta(meta, node_id)
                return self._attach_ax_hints(res, action)

        meta = self._observe_desktop_state(node_id)
        res = _observe_result_from_meta(meta, node_id)
        return self._attach_ax_hints(res, action)

    def _attach_ax_hints(self, res: dict, action: dict) -> dict:
        """Merge best-effort AX window/element hints into an observe result.

        Without this, CodexPlanner only sees a screenshot id and falls back
        to bare x/y clicks, which then fail under app allowlists when Codex
        (not Calculator) is frontmost.
        """
        if not res.get("result_ok"):
            return res
        try:
            hints = self._collect_ax_hints(action)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("ax hint collection failed: %s", exc)
            return res
        if hints:
            res.update(hints)
        self._attach_browser_page_state(res)
        return res

    def _attach_browser_page_state(self, res: dict) -> None:
        """Record a coarse page state and drop any raw window title.

        The title is read only to classify blank, error, loading, or loaded.
        It is not logged and is not left on the result.
        """
        from conveyor.desktop.desktop_computer_requests import browser_page_state_from_title

        title = res.pop("window_title", None)
        if not isinstance(title, str) or not title.strip():
            title = ""
            windows = res.get("windows")
            matched = None
            if isinstance(windows, list):
                matched = _match_listed_window(windows, res.get("pid"), res.get("window_id"))
            if isinstance(matched, dict) and isinstance(matched.get("title"), str):
                title = matched["title"].strip()[:120]
            if not title and sys.platform.startswith("linux"):
                try:
                    from conveyor.desktop.desktop_linux_browser import LinuxBrowserController
                    title = LinuxBrowserController().active_window_title()
                except Exception:
                    title = ""
        res["browser_page_state"] = browser_page_state_from_title(str(title or "")[:120])

    def _collect_ax_hints(self, action: dict | None = None) -> dict[str, Any]:
        """Pick a target app window and return pid/window_id/element_hints.

        Priority:
        1. action.pid / action.window_id if provided
        2. CONVEYOR_COMPUTER_ALLOWED_APPS (single or matching)
        3. frontmost app
        """
        action = action if isinstance(action, dict) else {}
        preferred_pid = None
        preferred_wid = None
        if action.get("pid") is not None:
            try:
                preferred_pid = int(action["pid"])
            except (TypeError, ValueError):
                preferred_pid = None
        if action.get("window_id") is not None:
            try:
                preferred_wid = int(action["window_id"])
            except (TypeError, ValueError):
                preferred_wid = None

        allowed = tuple(
            a.strip()
            for a in (getattr(self.settings, "conveyor_computer_allowed_apps", ()) or ())
            if str(a).strip()
        )
        target_names = [a.lower() for a in allowed]
        front = get_active_app_macos()

        windows: list[dict] = []
        # Prefer unfiltered list; fall back to per-pid if needed.
        listed = self._call_tool("list_windows", {}, timeout=20)
        if listed.get("ok") and isinstance(listed.get("data"), dict):
            raw = listed["data"].get("windows") or []
            if isinstance(raw, list):
                windows = [w for w in raw if isinstance(w, dict)]
        if not windows and preferred_pid:
            listed = self._call_tool("list_windows", {"pid": preferred_pid}, timeout=20)
            if listed.get("ok") and isinstance(listed.get("data"), dict):
                raw = listed["data"].get("windows") or []
                if isinstance(raw, list):
                    windows = [w for w in raw if isinstance(w, dict)]

        def _area(w: dict) -> float:
            b = w.get("bounds") or {}
            try:
                return float(b.get("width") or 0) * float(b.get("height") or 0)
            except (TypeError, ValueError):
                return 0.0

        def _match_app(w: dict, names: list[str]) -> bool:
            app = str(w.get("app_name") or w.get("app") or "").strip().lower()
            if not app:
                return False
            for n in names:
                n_l = str(n).strip().lower()
                if not n_l:
                    continue
                if app == n_l or n_l in app or app in n_l:
                    return True
                if sys.platform.startswith("linux"):
                    try:
                        from conveyor.desktop.desktop_linux_browser import canonical_app
                        if canonical_app(app).lower() == canonical_app(n_l).lower():
                            return True
                    except Exception:
                        pass
            return False

        candidates = list(windows)
        if preferred_pid:
            candidates = [
                w for w in candidates
                if int(w.get("pid") or 0) == preferred_pid
            ] or candidates
        if target_names:
            filtered = [w for w in candidates if _match_app(w, target_names)]
            if filtered:
                candidates = filtered
        elif front and front != "Unknown":
            filtered = [w for w in candidates if _match_app(w, [front])]
            if filtered:
                candidates = filtered

        def _z_index(window: dict) -> int:
            try:
                return int(window.get("z_index") or 0)
            except (TypeError, ValueError):
                return 0

        # Prefer the front app window. Panels and the desktop wallpaper
        # are large and high in the stack, but they are not the target.
        candidates = sorted(
            candidates,
            key=lambda w: (
                0 if _is_chrome_app(str(w.get("app_name") or w.get("app") or "")) else 1,
                _z_index(w),
                1 if w.get("is_on_screen") else 0,
                1 if _area(w) >= 5000 else 0,
                _area(w),
            ),
            reverse=True,
        )
        if preferred_wid is not None:
            prefer = [w for w in candidates if int(w.get("window_id") or -1) == preferred_wid]
            if prefer:
                candidates = prefer + [w for w in candidates if w not in prefer]

        top_target = None
        for w in candidates:
            if not _is_chrome_app(str(w.get("app_name") or w.get("app") or "")):
                top_target = w
                break
        if top_target is None and candidates:
            top_target = candidates[0]

        chosen = None
        for w in candidates:
            if _area(w) < 5000 and preferred_wid is None:
                continue
            try:
                pid = int(w.get("pid"))
                wid = int(w.get("window_id"))
            except (TypeError, ValueError):
                continue
            state = self._call_tool(
                "get_window_state", {"pid": pid, "window_id": wid}, timeout=30,
            )
            if not state.get("ok"):
                continue
            data = state.get("data") or {}
            elems = data.get("elements") if isinstance(data, dict) else None
            if not isinstance(elems, list) or not elems:
                continue
            hints = _extract_element_hints(elems)
            if not hints and preferred_wid is None:
                # Still accept window even without short-labeled buttons.
                hints = _extract_element_hints(elems, loose=True)
            chosen = {
                "pid": pid,
                "window_id": wid,
                "ax_app": str(w.get("app_name") or w.get("app") or "")[:128] or None,
                "element_hints": hints,
            }
            if hints:
                break

        # A background window with elements must NEVER hijack the target window
        if chosen and top_target:
            try:
                if int(chosen["pid"]) != int(top_target["pid"]):
                    if not _match_app(chosen, [str(top_target.get("app_name") or top_target.get("app") or "")]):
                        chosen = None
            except (TypeError, ValueError):
                pass

        summary = summarize_windows(windows)
        if not chosen and not summary and not top_target:
            return {}
        out: dict[str, Any] = {}
        if chosen:
            out["pid"] = chosen["pid"]
            out["window_id"] = chosen["window_id"]
            if chosen.get("ax_app"):
                out["ax_app"] = chosen["ax_app"]
            if chosen.get("element_hints"):
                out["element_hints"] = chosen["element_hints"]
        elif top_target:
            try:
                out["pid"] = int(top_target["pid"])
                out["window_id"] = int(top_target["window_id"])
                out["ax_app"] = str(top_target.get("app_name") or top_target.get("app") or "")[:128] or None
            except (TypeError, ValueError):
                pass
        if summary:
            out["windows"] = summary
        return out

    def _observe_desktop_state(self, node_id: str) -> dict:
        prepared = _prepare_cua_screenshot_path(self.settings)
        if not prepared.get("ok"):
            return prepared
        self._call_tool("set_config", {"capture_scope": "desktop"}, timeout=15)
        called = self._call_tool(
            "get_desktop_state",
            {"screenshot_out_file": prepared["path"]},
            timeout=60,
        )
        if not called.get("ok"):
            return {"ok": False, "error": called.get("error", "get_desktop_state_failed")}
        return _record_existing_cua_screenshot(
            self.settings,
            Path(prepared["path"]),
            prepared["screenshot_id"],
            node_id=node_id,
        )

    def _raise_desktop_center(self, action: dict, node_id: str) -> dict | None:
        """Raise a window when the click is its desktop-coordinate center.

        The planner computes that center from list_windows bounds (screen
        pixels). cua-driver click treats x/y as window-local and, on X11,
        refuses the point with screenshot_context_missing. A background
        click would not change z-order anyway. bring_to_front leaves the
        named window in front, which is what "open this app" asks for.
        A point inside the window's own width/height stays a real click.
        """
        if any(action.get(key) is not None for key in ("element_index", "element_token")):
            return None
        ok_coord, x, y = _xy(action)
        if not ok_coord:
            return None
        pid = action.get("pid")
        wid = action.get("window_id")
        if pid is None and wid is None:
            return None
        listed = self._call_tool("list_windows", {}, timeout=20)
        data = listed.get("data") if listed.get("ok") else None
        windows = data.get("windows") if isinstance(data, dict) else None
        if not isinstance(windows, list):
            return None
        window = _match_listed_window(windows, pid, wid)
        if isinstance(window, dict):
            if pid is None and window.get("pid") is not None:
                action["pid"] = window["pid"]
            if wid is None and window.get("window_id") is not None:
                action["window_id"] = window["window_id"]
        frame = _window_frame(window) if isinstance(window, dict) else None
        if frame is None or not _point_is_desktop_center(x, y, frame):
            return None
        try:
            target_pid = int(pid if pid is not None else window.get("pid"))
        except (TypeError, ValueError):
            return None
        args: dict[str, Any] = {"pid": target_pid}
        if wid is not None:
            args["window_id"] = int(wid)
        called = self._call_tool("bring_to_front", args, timeout=20)
        return _result_from_call(called, "click", node_id)

    def _click_fresh_element(self, action: dict, node_id: str) -> dict:
        """Press a button using a token taken in this same driver session.

        ``cua-driver call`` does not keep the accessibility cache across
        processes. Passing the observe step's ``element_index`` is refused
        as an unknown argument, and its ``element_token`` is already stale.
        Read the window again under one session label, then click that
        snapshot's token.
        """
        try:
            pid = int(action["pid"])
        except (TypeError, ValueError, KeyError):
            return {
                "result_ok": False,
                "error": "element_click_needs_pid",
                "action_type": "click",
                "node_id": node_id,
            }
        session = f"cv{uuid.uuid4().hex[:12]}"
        state_args: dict[str, Any] = {"pid": pid, "session": session}
        if action.get("window_id") is not None:
            state_args["window_id"] = int(action["window_id"])
        state = self._call_tool("get_window_state", state_args, timeout=30)
        if not state.get("ok"):
            failed = _result_from_call(state, "click", node_id)
            return failed
        data = state.get("data") if isinstance(state.get("data"), dict) else {}
        elements = data.get("elements") if isinstance(data, dict) else None
        token = _fresh_element_token(elements, action) if isinstance(elements, list) else None
        if not token:
            return {
                "result_ok": False,
                "error": "element_token_unresolved",
                "action_type": "click",
                "node_id": node_id,
            }
        called = self._call_tool(
            "click",
            {"pid": pid, "element_token": token, "session": session},
        )
        return _result_from_call(called, "click", node_id)

    def _click_window_pixels(self, action: dict, node_id: str, x: float, y: float) -> dict:
        """Click a window pixel, preferring the button whose frame contains it.

        The driver's pointer hit-test misses GTK buttons. The accessibility
        frame from the same snapshot still contains the point, so that
        element's action is pressed. A point with no clickable frame falls
        back to the screenshot's ``capture_id``.
        """
        pid = action.get("pid")
        window_id = action.get("window_id")
        if pid is None or window_id is None:
            listed = self._call_tool("list_windows", {}, timeout=20)
            data = listed.get("data") if listed.get("ok") else None
            windows = data.get("windows") if isinstance(data, dict) else None
            if isinstance(windows, list):
                matched = _match_listed_window(windows, pid, window_id)
                if isinstance(matched, dict):
                    if pid is None and matched.get("pid") is not None:
                        pid = matched["pid"]
                    if window_id is None and matched.get("window_id") is not None:
                        window_id = matched["window_id"]
        try:
            target_pid = int(pid)
            target_wid = int(window_id)
        except (TypeError, ValueError):
            return {
                "result_ok": False,
                "error": "pixel_click_needs_window",
                "action_type": "click",
                "node_id": node_id,
            }
        session = f"cv{uuid.uuid4().hex[:12]}"
        state = self._call_tool(
            "get_window_state",
            {
                "pid": target_pid,
                "window_id": target_wid,
                "session": session,
                "include_accessibility_tree": True,
            },
            timeout=40,
        )
        if not state.get("ok"):
            failed = _result_from_call(state, "click", node_id)
            return failed
        data = state.get("data") if isinstance(state.get("data"), dict) else {}
        capture_id = data.get("capture_id") if isinstance(data, dict) else None
        local_x, local_y = _window_local_point(x, y, data)
        elements = data.get("elements") if isinstance(data.get("elements"), list) else []
        token = _token_under_point(elements, local_x, local_y)
        if token:
            # The driver's own pointer hit-test misses GTK buttons and then
            # refuses the pixel. The frame from this same snapshot does
            # contain the point, so press that element's action.
            called = self._call_tool(
                "click",
                {"pid": target_pid, "element_token": token, "session": session},
            )
            result = _result_from_call(called, "click", node_id)
            result["pixel_hit"] = "element"
            return result
        if not isinstance(capture_id, str) or not capture_id:
            return {
                "result_ok": False,
                "error": "capture_id_missing",
                "action_type": "click",
                "node_id": node_id,
            }
        called = self._call_tool(
            "click",
            {
                "pid": target_pid,
                "window_id": target_wid,
                "x": local_x,
                "y": local_y,
                "capture_id": capture_id,
                "session": session,
            },
        )
        result = _result_from_call(called, "click", node_id)
        result["pixel_hit"] = "capture"
        return result

    def _click(self, action: dict, node_id: str) -> dict:
        # Validate AX fields first
        ok, err = validate_ax_fields(action)
        if not ok:
            return {"result_ok": False, "error": f"validation_error:{err}", "action_type": "click", "node_id": node_id}

        has_element = any(action.get(k) is not None for k in ("element_index", "element_token"))
        has_window = any(action.get(k) is not None for k in ("pid", "window_id"))
        has_xy = "x" in action and "y" in action
        # Keep the old name for the AX branch: an element, or a window with no pixels.
        has_ax = has_element or (has_window and not has_xy)

        if not has_element and not has_window and not has_xy:
            return {"result_ok": False, "error": "click_target_required", "action_type": "click", "node_id": node_id}

        result = None
        used_method = None

        if result is None and has_xy and not has_element:
            raised = self._raise_desktop_center(action, node_id)
            if raised is not None:
                raised["click_method"] = "bring_to_front"
                logger.info("Click method used: bring_to_front")
                return raised

        if has_element and result is None:
            # The Linux driver has no element_index argument. A token from
            # the observe step is stale in the next process, so refresh and
            # click inside one session. Keep x/y as a fallback only when the
            # token click itself fails.
            fresh = self._click_fresh_element(action, node_id)
            if fresh.get("result_ok") or not has_xy:
                result = fresh
                used_method = "ax_click"
                if fresh.get("result_ok"):
                    logger.info("ax_click succeeded: %s", json.dumps(redact_computer_action(action)))
                else:
                    logger.info("ax_click failed, error=%s", fresh.get("error"))

        if has_ax and result is None and not has_element:
            # A window with no pixels and no element. Do not send
            # element_index; this driver rejects that argument.
            ax_args: dict[str, Any] = {}
            _copy_optional(
                action,
                ax_args,
                (
                    "pid", "window_id",
                    "delivery_mode", "scope", "button",
                ),
            )
            for k in ("pid", "window_id"):
                if ax_args.get(k) is not None:
                    ax_args[k] = int(ax_args[k])

            if "pid" not in ax_args and "window_id" not in ax_args and "scope" not in ax_args:
                ax_args["scope"] = "desktop"
            if ax_args.get("scope") == "desktop":
                self._call_tool("set_config", {"capture_scope": "desktop"}, timeout=15)

            called = self._call_tool("click", ax_args)
            res = _result_from_call(called, "click", node_id)
            if res.get("result_ok"):
                result = res
                used_method = "ax_click"
                logger.info("ax_click succeeded: %s", json.dumps(redact_computer_action(action)))
            else:
                logger.info("ax_click failed, error=%s", res.get("error"))
                if has_xy:
                    logger.info("ax_click failed; falling back to xy_click")
                else:
                    result = res
                    used_method = "ax_click"
                    
        if result is None and has_xy:
            ok_coord, x, y = _xy(action)
            if not ok_coord:
                return {"result_ok": False, "error": "bad_coords", "action_type": "click", "node_id": node_id}
            # A named window's pixels belong to that window's screenshot.
            # Without capture_id the driver refuses the point. A screen
            # point inside the window is converted to that screenshot.
            if (
                (action.get("pid") is not None or action.get("window_id") is not None)
                and action.get("scope") != "desktop"
            ):
                result = self._click_window_pixels(action, node_id, x, y)
                used_method = "xy_click"
                logger.info("xy_click executed, result_ok=%s", result.get("result_ok"))
            else:
                xy_args: dict[str, Any] = {}
                _copy_optional(
                    action,
                    xy_args,
                    (
                        "pid", "window_id",
                        "delivery_mode", "scope", "button",
                    ),
                )
                for k in ("pid", "window_id"):
                    if xy_args.get(k) is not None:
                        xy_args[k] = int(xy_args[k])
                xy_args["x"] = x
                xy_args["y"] = y
                if "pid" not in xy_args and "window_id" not in xy_args and "scope" not in xy_args:
                    xy_args["scope"] = "desktop"
                if xy_args.get("scope") == "desktop":
                    self._call_tool("set_config", {"capture_scope": "desktop"}, timeout=15)
                called = self._call_tool("click", xy_args)
                result = _result_from_call(called, "click", node_id)
                used_method = "xy_click"
                logger.info("xy_click executed, result_ok=%s", result.get("result_ok"))
            
        if result is None:
            # Fallback when neither executed or both failed
            result = {"result_ok": False, "error": "click_failed", "action_type": "click", "node_id": node_id}
            used_method = "ax_click" if has_ax else "xy_click"
            
        result["click_method"] = used_method
        logger.info("Click method used: %s", used_method)
        return result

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
