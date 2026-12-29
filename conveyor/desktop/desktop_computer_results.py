"""Allow-list validation and sanitization for computer step results."""
from __future__ import annotations

from typing import Any

from conveyor.desktop.desktop_computer_util import _truncate_text


# Fields a step *result* may carry. Everything else is forbidden so
# the store can never accumulate raw desktop content.
RESULT_ALLOWED_FIELDS = frozenset({
    "screenshot_id",
    "sha256",
    "width",
    "height",
    "obs_text_len",
    "obs_text_preview",
    "text_len",
    "keys_len",
    "action_type",
    "action_redacted",
    "result_ok",
    "effect",
    "path",
    "verified",
    "error",
    "node_id",
    "created_at",
    # LocalCuaTransport metadata (short strings only; no window titles).
    "active_app",
    "click_method",
    # AX hints from observe so planner can emit AX clicks (not bare x/y).
    "pid",
    "window_id",
    "ax_app",
    "element_hints",
    # Short window list so the planner can focus an app it cannot see as pixels.
    "windows",
    # Coarse page state. Never a raw window title.
    "browser_page_state",
})

RESULT_FORBIDDEN_FIELDS = frozenset({
    "png_bytes",
    "image_bytes",
    "base64",
    "data",
    "ocr",
    "ocr_text",
    "window_title",
    "app_name",
    "text",
    "keys",
    "thumbnail",
    "password",
    "secret",
    "token",
    "uploaded",
})


# Derived by the trusted backend from an ephemeral title, then the title is
# discarded. A loaded state is not proof of page content.
BROWSER_PAGE_STATES = frozenset({"loaded", "blank", "error", "loading", "unknown"})

_BLANK_TITLES = frozenset({
    "mozilla firefox", "firefox", "google chrome", "chrome", "chromium",
    "chromium web browser", "new tab", "newtab", "safari", "start page",
})
_BLANK_TOKENS = (
    "about:blank", "about:newtab", "about:home", "new tab", "moz-extension",
)
_LOADING_TOKENS = ("loading", "正在加载", "正在连接")
_ERROR_TOKENS = (
    "problem loading", "server not found", "neterror", "unable to connect",
    "having trouble finding", "privacy error", "your connection is not private",
    "无法访问", "无法连接", "该网页无法",
)


def browser_page_state_from_title(title: object) -> str:
    """Map one ephemeral window title to a coarse page state.

    The title is not returned and must not be stored. An empty title is
    ``unknown``: absence is not a blank page and not a loaded page.
    """
    text = str(title or "").strip()
    lowered = text.lower()
    if not text:
        return "unknown"
    if any(token in lowered for token in _LOADING_TOKENS):
        return "loading"
    if any(token in lowered for token in _ERROR_TOKENS):
        return "error"
    if lowered in _BLANK_TITLES or any(token in lowered for token in _BLANK_TOKENS):
        return "blank"
    return "loaded"


# Short string fields from the driver — truncate so state never grows.
_RESULT_SHORT_STRING_LIMITS = {
    "active_app": 128,
    "click_method": 64,
    "error": 256,
    "action_type": 64,
    "effect": 128,
    "node_id": 128,
    "screenshot_id": 256,
    "sha256": 128,
    "obs_text_preview": 200,
    "path": 512,
    "created_at": 64,
    "ax_app": 128,
}

_ELEMENT_HINT_MAX = 40
_ELEMENT_HINT_LABEL_MAX = 32
_ELEMENT_HINT_ROLE_MAX = 48
_ELEMENT_HINT_TOKEN_MAX = 64


_WINDOW_LIST_MAX = 12
_WINDOW_TITLE_MAX = 32
_WINDOW_APP_MAX = 64


def _clean_windows(value: object) -> list[dict[str, Any]] | None:
    """Keep a bounded window list: app, short title, geometry, ids."""
    if not isinstance(value, list):
        return None
    cleaned: list[dict[str, Any]] = []
    for item in value[:_WINDOW_LIST_MAX]:
        if not isinstance(item, dict):
            continue
        row: dict[str, Any] = {}
        for key in ("z", "pid", "window_id", "x", "y", "w", "h"):
            if item.get(key) is None:
                continue
            try:
                row[key] = int(item[key])
            except (TypeError, ValueError):
                continue
        app = item.get("app")
        if isinstance(app, str) and app.strip():
            row["app"] = _truncate_text(app.strip(), _WINDOW_APP_MAX)
        title = item.get("title")
        if isinstance(title, str) and title.strip():
            row["title"] = _truncate_text(title.strip(), _WINDOW_TITLE_MAX)
        if "pid" in row and "window_id" in row:
            cleaned.append(row)
    return cleaned or None


def _clean_element_hints(value: object) -> list[dict[str, Any]] | None:
    """Sanitize AX element hints: short labels/roles only, bounded list."""
    if not isinstance(value, list):
        return None
    cleaned: list[dict[str, Any]] = []
    for item in value[:_ELEMENT_HINT_MAX]:
        if not isinstance(item, dict):
            continue
        hint: dict[str, Any] = {}
        idx = item.get("element_index")
        if idx is not None:
            try:
                hint["element_index"] = int(idx)
            except (TypeError, ValueError):
                continue
        role = item.get("role")
        if isinstance(role, str) and role.strip():
            hint["role"] = _truncate_text(role.strip(), _ELEMENT_HINT_ROLE_MAX)
        label = item.get("label")
        if isinstance(label, str) and label.strip():
            # Drop long free text (could leak UI secrets); keep short labels.
            lab = label.strip()
            if len(lab) > _ELEMENT_HINT_LABEL_MAX:
                continue
            hint["label"] = lab
        if "element_index" in hint:
            cleaned.append(hint)
    return cleaned


def validate_computer_result(result: object) -> dict | None:
    """Allow-list validation for step results (defence in depth).

    Accepts only RESULT_ALLOWED_FIELDS. Short string metadata such as
    ``active_app`` and ``click_method`` (returned by LocalCuaTransport)
    is coerced and truncated so the store never holds long free text.
    AX observe hints (pid/window_id/element_hints) are accepted so the
    planner can emit AX clicks after the first observe.
    """
    if not isinstance(result, dict):
        return None
    for key in result:
        if key in RESULT_FORBIDDEN_FIELDS:
            return None
        if key not in RESULT_ALLOWED_FIELDS:
            return None
    cleaned: dict[str, Any] = {}
    for field in RESULT_ALLOWED_FIELDS:
        if field == "browser_page_state":
            if field not in result:
                continue
            value = result[field]
            # A JSON list or dict is unhashable; the type check has to win
            # before membership or validation throws TypeError. Null is not
            # a member of the enum either.
            if not isinstance(value, str) or value not in BROWSER_PAGE_STATES:
                return None
            cleaned[field] = value
            continue
        value = result.get(field)
        if value is None:
            continue
        if field in ("pid", "window_id"):
            try:
                cleaned[field] = int(value)
            except (TypeError, ValueError):
                continue
            continue
        if field == "element_hints":
            hints = _clean_element_hints(value)
            if hints:
                cleaned[field] = hints
            continue
        if field == "windows":
            listed = _clean_windows(value)
            if listed:
                cleaned[field] = listed
            continue
        limit = _RESULT_SHORT_STRING_LIMITS.get(field)
        if limit is not None:
            if not isinstance(value, str):
                value = str(value)
            cleaned[field] = _truncate_text(value, limit)
        else:
            cleaned[field] = value
    return cleaned
