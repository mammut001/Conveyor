"""CuaTransport base class and FakeCuaTransport for desktop_cua."""
from __future__ import annotations

import time

from conveyor.core.config import Settings
from conveyor.desktop.desktop_computer_policy import (
    action_enforces_app_allowlist,
    check_app_allowlist_blocklist,
    redact_computer_action,
    validate_ax_fields,
)


class CuaTransport:
    """Abstraction over how an action reaches the real driver."""

    def execute(self, action: dict, node_id: str) -> dict:
        raise NotImplementedError


class FakeCuaTransport(CuaTransport):
    """Deterministic, network-free backend for smokes and local tests.

    Models a single 1920x1080 display. ``observe`` returns a stable
    fake screenshot id/hash; mutating actions are recorded only. Typed
    text is never retained (redaction is enforced by the caller, and
    this transport ignores any raw payload entirely).
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings
        self.screen = (1920, 1080)
        self.last_pointer: tuple[int, int] = (0, 0)
        self.log: list[dict] = []
        self.fake_screenshot_seq = 0
        self.mock_active_app = "Finder"

    def execute(self, action: dict, node_id: str) -> dict:
        act = action.get("action")
        redacted = redact_computer_action(action)
        self.log.append({"action": act, "redacted": redacted})
        
        # Mirror LocalCuaTransport: pid-targeted actions use the target
        # app (mock or single allowlist entry), not frontmost mock_active_app.
        if action.get("pid") is not None and action.get("_mock_target_app"):
            active_app = str(action.get("_mock_target_app") or "Unknown")
        elif action.get("pid") is not None:
            apps = tuple(
                a for a in (getattr(self.settings, "conveyor_computer_allowed_apps", ()) or ())
                if str(a).strip()
            )
            if len(apps) == 1:
                active_app = apps[0]
            else:
                active_app = (
                    action.get("_mock_active_app")
                    or getattr(self, "mock_active_app", "Finder")
                )
        else:
            active_app = action.get("_mock_active_app") or getattr(self, "mock_active_app", "Finder")
        settings = getattr(self, "settings", None)
        if settings:
            allowed_apps = getattr(settings, "conveyor_computer_allowed_apps", ()) or ()
            if (
                act == "click"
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
                settings,
                active_app,
                enforce_allowlist=action_enforces_app_allowlist(action),
            )
            if not is_ok:
                return {
                    "result_ok": False,
                    "error": reason,
                    "action_type": act,
                    "node_id": node_id,
                    "active_app": active_app,
                }
                
        if act == "observe":
            self.fake_screenshot_seq += 1
            sid = f"fake_obs_{self.fake_screenshot_seq}"
            import hashlib
            sha = hashlib.sha256(sid.encode("utf-8")).hexdigest()
            res = {
                "result_ok": True,
                "action_type": "observe",
                "screenshot_id": sid,
                "sha256": sha,
                "width": self.screen[0],
                "height": self.screen[1],
                "obs_text_len": 0,
                "node_id": node_id,
            }
            # Inject AX hints for smokes / planner (mirrors LocalCuaTransport).
            mock_hints = action.get("_mock_element_hints")
            if isinstance(mock_hints, list) and mock_hints:
                res["element_hints"] = mock_hints
            if action.get("_mock_pid") is not None:
                res["pid"] = int(action["_mock_pid"])
            if action.get("_mock_window_id") is not None:
                res["window_id"] = int(action["_mock_window_id"])
            if action.get("_mock_ax_app"):
                res["ax_app"] = str(action["_mock_ax_app"])[:128]
            elif getattr(self.settings, "conveyor_computer_allowed_apps", None):
                apps = getattr(self.settings, "conveyor_computer_allowed_apps", ()) or ()
                if len(apps) == 1:
                    res.setdefault("ax_app", apps[0])
                    res.setdefault("pid", 59084)
                    res.setdefault("window_id", 7235)
                    res.setdefault("element_hints", [
                        {"element_index": 13, "role": "AXButton", "label": "1"},
                        {"element_index": 14, "role": "AXButton", "label": "2"},
                    ])
        elif act == "click":
            # Validation
            ok, err = validate_ax_fields(action)
            if not ok:
                return {"result_ok": False, "error": f"validation_error:{err}", "action_type": "click", "node_id": node_id, "active_app": active_app}
                
            has_ax = any(action.get(k) is not None for k in ("pid", "window_id", "element_index"))
            has_xy = "x" in action and "y" in action
            
            if not has_ax and not has_xy and "element_token" not in action:
                return {"result_ok": False, "error": "click_target_required", "action_type": "click", "node_id": node_id, "active_app": active_app}
                
            used_method = "ax_click" if has_ax else "xy_click"
            if not has_ax and has_xy:
                try:
                    int(action.get("x", 0))
                    int(action.get("y", 0))
                except (TypeError, ValueError):
                    return {"result_ok": False, "error": "bad_coords", "action_type": "click", "node_id": node_id, "active_app": active_app}
            
            self.last_pointer = (int(action.get("x", 0)), int(action.get("y", 0))) if has_xy else (0, 0)
            res = {
                "result_ok": True, 
                "action_type": "click", 
                "node_id": node_id,
                "click_method": used_method,
            }
        elif act == "type":
            text_len = len(action.get("text", "") or "")
            res = {"result_ok": True, "action_type": "type", "obs_text_len": text_len, "node_id": node_id}
        elif act == "hotkey":
            keys_len = len(action.get("keys", []) or [])
            res = {"result_ok": True, "action_type": "hotkey", "keys_len": keys_len, "node_id": node_id}
        elif act == "scroll":
            res = {"result_ok": True, "action_type": "scroll", "node_id": node_id}
        elif act == "wait":
            seconds = max(0, min(5, float(action.get("seconds", 0) or 0)))
            time.sleep(seconds)
            res = {"result_ok": True, "action_type": "wait", "node_id": node_id}
        else:
            res = {"result_ok": False, "error": "unknown_action", "action_type": act, "node_id": node_id}
            
        res["active_app"] = active_app
        return res
