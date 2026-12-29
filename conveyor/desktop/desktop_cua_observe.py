"""Observe mixin for LocalCuaTransport."""
from __future__ import annotations

import base64
import logging
import sys
from pathlib import Path
from typing import Any

from conveyor.desktop.desktop_cua_probe import get_active_app_macos
from conveyor.desktop.desktop_cua_results import (
    _extract_first_string,
    _observe_result_from_meta,
)
from conveyor.desktop.desktop_cua_screenshots import (
    _prepare_cua_screenshot_path,
    _record_existing_cua_screenshot,
    _save_cua_screenshot,
)
from conveyor.desktop.desktop_cua_windows import (
    _extract_element_hints,
    _is_chrome_app,
    _match_listed_window,
    summarize_windows,
)

logger = logging.getLogger("desktop_cua")


class CuaObserveMixin:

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
