"""Window, element-hint, and coordinate helpers for desktop_cua."""
from __future__ import annotations

import re
from typing import Any


_ELEMENT_TOKEN = re.compile(r"^s[0-9a-f]{8}:[0-9]+$")


def _fresh_element_token(elements: list, action: dict) -> str | None:
    """Token from this snapshot for the button the action named.

    The driver rejects ``element_index`` and forgets a token that came from
    another process. Match the label first, then the index, and return only
    a token shaped like the driver's own handles.
    """
    wanted_index = None
    if action.get("element_index") is not None:
        try:
            wanted_index = int(action["element_index"])
        except (TypeError, ValueError):
            wanted_index = None
    label = action.get("_target_label") or action.get("label")
    label_s = label.strip() if isinstance(label, str) else ""
    by_index = None
    for element in elements:
        if not isinstance(element, dict):
            continue
        token = element.get("element_token")
        if not isinstance(token, str) or not _ELEMENT_TOKEN.match(token):
            continue
        if label_s and str(element.get("label") or "").strip() == label_s:
            return token
        if wanted_index is None:
            continue
        try:
            if int(element.get("element_index")) == wanted_index:
                by_index = token
        except (TypeError, ValueError):
            continue
    return by_index


def _window_frame(window: dict) -> tuple[int, int, int, int] | None:
    """Return x, y, width, height in desktop pixels, or None."""
    bounds = window.get("bounds") if isinstance(window.get("bounds"), dict) else {}

    def _num(*keys: str) -> int | None:
        for key in keys:
            raw = bounds.get(key) if isinstance(bounds, dict) and key in bounds else window.get(key)
            if raw is None:
                continue
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
        return None

    x = _num("x")
    y = _num("y")
    width = _num("width", "w")
    height = _num("height", "h")
    if None in (x, y, width, height) or width <= 0 or height <= 0:
        return None
    return x, y, width, height


def _point_is_desktop_center(x: float, y: float, frame: tuple[int, int, int, int]) -> bool:
    """True when x/y is within 2px of the window's screen center.

    The planner sends ``x+w/2``, ``y+h/2`` from ``list_windows``. A window
    near the origin has that screen center inside its own width and height,
    so the match is the center itself. A window-local point such as
    ``(320, 240)`` on a frame at ``(544, 327)`` is not that center.
    """
    origin_x, origin_y, width, height = frame
    center_x = origin_x + width / 2.0
    center_y = origin_y + height / 2.0
    return abs(x - center_x) <= 2.0 and abs(y - center_y) <= 2.0


def _match_listed_window(windows: list, pid: object, window_id: object) -> dict | None:
    """Prefer the exact window id. Same-pid apps can own more than one window."""
    if window_id is not None:
        try:
            wanted = int(window_id)
        except (TypeError, ValueError):
            wanted = None
        if wanted is not None:
            for window in windows:
                if isinstance(window, dict):
                    try:
                        if int(window.get("window_id")) == wanted:
                            return window
                    except (TypeError, ValueError):
                        continue
    if pid is None:
        return None
    try:
        wanted_pid = int(pid)
    except (TypeError, ValueError):
        return None
    for window in windows:
        if isinstance(window, dict):
            try:
                if int(window.get("pid")) == wanted_pid:
                    return window
            except (TypeError, ValueError):
                continue
    return None


def _is_chrome_app(app_name: str) -> bool:
    """Panels and the desktop wallpaper are not the window a task should type into."""
    name = (app_name or "").strip().lower()
    return "panel" in name or name in {"xfdesktop", "desktop"}


def summarize_windows(windows: list) -> list[dict[str, Any]]:
    """Short window list for the planner. Highest non-panel window first.

    Titles are capped at 32 characters, the same bound as AX button labels.
    """
    rows: list[dict[str, Any]] = []
    for window in windows:
        if not isinstance(window, dict):
            continue
        try:
            pid = int(window.get("pid"))
            wid = int(window.get("window_id"))
            z = int(window.get("z_index") or 0)
        except (TypeError, ValueError):
            continue
        bounds = window.get("bounds") if isinstance(window.get("bounds"), dict) else {}

        def _coord(key: str) -> int:
            raw = bounds.get(key) if key in bounds else window.get(key)
            try:
                return int(raw or 0)
            except (TypeError, ValueError):
                return 0

        app = str(window.get("app_name") or "").strip()[:64]
        title = str(window.get("title") or "").strip()[:32]
        rows.append({
            "app": app,
            "title": title,
            "z": z,
            "pid": pid,
            "window_id": wid,
            "x": _coord("x"),
            "y": _coord("y"),
            "w": _coord("width"),
            "h": _coord("height"),
        })
    rows.sort(key=lambda row: (_is_chrome_app(str(row.get("app") or "")), -int(row.get("z") or 0)))
    return rows[:12]


def _extract_element_hints(elems: list, *, loose: bool = False) -> list[dict[str, Any]]:
    """Build short, allow-list-safe AX element hints for the planner.

    Prefers buttons / short labels (digits, single words). Long free text
    is dropped so results never carry raw window content.
    """
    hints: list[dict[str, Any]] = []
    seen: set[int] = set()
    for e in elems:
        if not isinstance(e, dict):
            continue
        try:
            idx = int(e.get("element_index"))
        except (TypeError, ValueError):
            continue
        if idx in seen:
            continue
        role = str(e.get("role") or "")
        label = e.get("label")
        label_s = label.strip() if isinstance(label, str) else ""
        role_l = role.lower()
        is_button = "button" in role_l
        if not loose:
            if not is_button:
                continue
            if not label_s or len(label_s) > 32:
                continue
        else:
            if not label_s or len(label_s) > 32:
                continue
        seen.add(idx)
        hint: dict[str, Any] = {"element_index": idx, "role": role[:48] if role else "AXUnknown"}
        if label_s:
            hint["label"] = label_s[:32]
        token = e.get("element_token")
        if isinstance(token, str) and token.strip():
            hint["element_token"] = token.strip()[:64]
        hints.append(hint)
        if len(hints) >= 40:
            break
    return hints


def _xy(action: dict) -> tuple[bool, float, float]:
    try:
        return True, float(action.get("x")), float(action.get("y"))
    except (TypeError, ValueError):
        return False, 0.0, 0.0


def _window_local_point(x: float, y: float, state: dict) -> tuple[float, float]:
    """Turn a screen point into the window screenshot's pixels.

    A point already inside the screenshot box stays as-is. A point that
    only fits the window's screen rectangle is shifted by the window origin.
    """
    bounds = state.get("window_bounds") if isinstance(state.get("window_bounds"), dict) else {}
    try:
        origin_x = float(bounds.get("x"))
        origin_y = float(bounds.get("y"))
        width = float(bounds.get("width") if bounds.get("width") is not None else state.get("screenshot_width"))
        height = float(bounds.get("height") if bounds.get("height") is not None else state.get("screenshot_height"))
    except (TypeError, ValueError):
        return x, y
    if width <= 0 or height <= 0:
        return x, y
    in_screenshot = 0 <= x < width and 0 <= y < height
    in_screen = origin_x <= x < origin_x + width and origin_y <= y < origin_y + height
    if in_screen and not in_screenshot:
        return x - origin_x, y - origin_y
    return x, y


def _frame_box(frame: dict) -> tuple[float, float, float, float] | None:
    try:
        x = float(frame.get("x"))
        y = float(frame.get("y"))
        width = frame.get("w") if frame.get("w") is not None else frame.get("width")
        height = frame.get("h") if frame.get("h") is not None else frame.get("height")
        w = float(width)
        h = float(height)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return x, y, w, h


def _token_under_point(elements: list, x: float, y: float) -> str | None:
    """Token of the smallest clickable frame that contains this screenshot point."""
    best_token = None
    best_area = None
    for element in elements:
        if not isinstance(element, dict):
            continue
        token = element.get("element_token")
        if not isinstance(token, str) or not _ELEMENT_TOKEN.match(token):
            continue
        role = str(element.get("role") or "").lower()
        actions = element.get("actions")
        clickable = "button" in role or (isinstance(actions, list) and "click" in actions)
        if not clickable:
            continue
        frame = element.get("screenshot_frame")
        if not isinstance(frame, dict):
            continue
        box = _frame_box(frame)
        if box is None:
            continue
        fx, fy, fw, fh = box
        if not (fx <= x < fx + fw and fy <= y < fy + fh):
            continue
        area = fw * fh
        if best_area is None or area < best_area:
            best_token = token
            best_area = area
    return best_token
