"""Result-parsing and tool-response helpers for desktop_cua."""
from __future__ import annotations

import json
from typing import Any


def _driver_stdout_code(stdout: str) -> str:
    """Short machine code from a failed cua-driver call. Empty if none."""
    try:
        parsed = json.loads(stdout)
    except Exception:
        return ""
    if not isinstance(parsed, dict):
        return ""
    refusal = parsed.get("refusal")
    if isinstance(refusal, dict):
        nested = refusal.get("code") or refusal.get("message")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()[:120]
    code = parsed.get("code") or parsed.get("error")
    if isinstance(code, str) and code.strip():
        return code.strip()[:120]
    return ""


def _observe_result_from_meta(meta: dict, node_id: str) -> dict:
    if not meta.get("ok"):
        return {
            "result_ok": False,
            "error": meta.get("error", "screenshot_save_failed"),
            "action_type": "observe",
            "node_id": node_id,
        }
    return {
        "result_ok": True,
        "action_type": "observe",
        "screenshot_id": meta.get("screenshot_id"),
        "sha256": meta.get("sha256"),
        "width": meta.get("width"),
        "height": meta.get("height"),
        "node_id": node_id,
    }


def _result_from_call(called: dict, action_type: str, node_id: str) -> dict:
    if not called.get("ok"):
        return {
            "result_ok": False,
            "error": called.get("error", "driver_call_failed"),
            "action_type": action_type,
            "node_id": node_id,
        }
    return {"result_ok": True, "action_type": action_type, "node_id": node_id}


def _safe_error_from_tool_result(result: dict) -> str:
    text = _extract_first_string(result, ("text", "message", "error"))
    if text:
        return text[:160]
    return "tool_error"


def _extract_first_string(value: Any, keys: tuple[str, ...]) -> str | None:
    if isinstance(value, dict):
        for key in keys:
            item = value.get(key)
            if isinstance(item, str) and item:
                return item
        for item in value.values():
            found = _extract_first_string(item, keys)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _extract_first_string(item, keys)
            if found:
                return found
    return None


def _copy_optional(src: dict, dest: dict, keys: tuple[str, ...]) -> None:
    for key in keys:
        if key in src and src.get(key) is not None:
            dest[key] = src[key]
