"""Click mixin for LocalCuaTransport."""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from conveyor.desktop.desktop_computer_policy import (
    redact_computer_action,
    validate_ax_fields,
)
from conveyor.desktop.desktop_cua_results import (
    _copy_optional,
    _result_from_call,
)
from conveyor.desktop.desktop_cua_windows import (
    _fresh_element_token,
    _match_listed_window,
    _point_is_desktop_center,
    _token_under_point,
    _window_frame,
    _window_local_point,
    _xy,
)

logger = logging.getLogger("desktop_cua")


class CuaClickMixin:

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
