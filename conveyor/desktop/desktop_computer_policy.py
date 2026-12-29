"""Pure policy, validation, redaction, and normalization for computer actions."""
from __future__ import annotations

import re
from typing import Any

from conveyor.core.config import Settings


# ---- AX Validation & App Allowlist/Blocklist --------------------------------

def validate_ax_fields(action: dict) -> tuple[bool, str | None]:
    for key in ("pid", "window_id", "element_index"):
        v = action.get(key)
        if v is not None:
            try:
                val = int(v)
                if key == "pid" and val <= 0:
                    return False, f"pid must be positive integer, got {v}"
                if key in ("window_id", "element_index") and val < 0:
                    return False, f"{key} must be non-negative integer, got {v}"
            except (ValueError, TypeError):
                return False, f"{key} must be an integer, got {v}"
    return True, None


# Read-only / control actions: allowlist does not apply (blocklist still does).
# Planner first step is almost always bare ``observe`` while Codex/Terminal is
# frontmost; requiring allowlist match there blocks the whole task before any
# Calculator AX click can run.
_ALLOWLIST_EXEMPT_ACTIONS = frozenset({"observe", "wait", "done", "stop"})

# Financial, payment, transfer, system administration, and destructive contexts
# remain strictly blocked even if an operator customizes the optional keyword list.
_HARD_BLOCKED_KEYWORDS = (
    "bank", "payment", "crypto", "keychain", "system settings", "delete account",
    "支付", "转账", "付款", "交易密码", "收银台", "银行",
    # Same intent, different words: these slipped through the list above.
    "system preferences", "wire transfer", "delete my account",
    "汇款", "充值", "提现", "系统设置",
)

_LOGIN_PASSWORD_KEYWORDS = frozenset({
    "password", "passcode", "密码", "口令",
})


def action_enforces_app_allowlist(action: object) -> bool:
    """True when this action type must match CONVEYOR_COMPUTER_ALLOWED_APPS."""
    if not isinstance(action, dict):
        return True
    act = str(action.get("action") or "").strip().lower()
    return act not in _ALLOWLIST_EXEMPT_ACTIONS


def check_app_allowlist_blocklist(
    settings: Settings,
    app_name: str,
    *,
    enforce_allowlist: bool = True,
) -> tuple[bool, str | None]:
    """Validate app against blocklist always; allowlist only when requested.

    ``enforce_allowlist=False`` is used for read-only observe/wait so a
    Calculator-only allowlist does not reject the planner's initial
    desktop observe while Codex is frontmost. Mutating actions
    (click/type/hotkey/scroll) always pass ``enforce_allowlist=True``.
    """
    if not app_name:
        return True, None
    app_lower = app_name.strip().lower()

    # 1. Blocked apps check (always)
    blocked_apps = getattr(settings, "conveyor_computer_blocked_apps", ())
    for b in blocked_apps:
        if b.strip().lower() == app_lower:
            return False, f"blocked_app:{app_name}"

    # 2. Allowed apps check (mutating actions only)
    if not enforce_allowlist:
        return True, None
    allowed_apps = getattr(settings, "conveyor_computer_allowed_apps", ())
    if allowed_apps:
        matched = False
        for a in allowed_apps:
            if a.strip().lower() == app_lower:
                matched = True
                break
        if not matched:
            return False, f"app_not_in_allowlist:{app_name}"

    return True, None


# ---- redaction --------------------------------------------------------------

def redact_computer_action(action: dict) -> dict:
    """Return a copy of an action with sensitive payloads redacted.

    Typed text and hotkey lists are the two payloads that could carry
    secrets. They are replaced with a redaction marker + length so the
    trajectory remains useful for auditing without leaking content.
    """
    if not isinstance(action, dict):
        return {"action": "unknown"}
    redacted = dict(action)
    act = redacted.get("action")
    if act == "type" and "text" in redacted:
        text = redacted.pop("text", "")
        if isinstance(text, str):
            redacted["text_len"] = len(text)
            redacted["text_redacted"] = "***"
    if act == "hotkey" and "keys" in redacted:
        keys = redacted.pop("keys", [])
        if isinstance(keys, list):
            redacted["keys_len"] = len(keys)
            redacted["keys_redacted"] = "***"
    # AX element tokens are executable routing handles, not audit data. Keep
    # them only in the short-lived action delivered to the local agent.
    redacted.pop("element_token", None)
    # Keep short UI labels for trajectory completion checks; drop long free text.
    for lab_key in ("_target_label", "label"):
        if lab_key in redacted:
            lab = redacted.get(lab_key)
            if isinstance(lab, str) and lab.strip() and len(lab.strip()) <= 32:
                redacted[lab_key] = lab.strip()
            else:
                redacted.pop(lab_key, None)
    return redacted


def _blocked_keywords(settings: Settings) -> tuple[str, ...]:
    allow_login = getattr(settings, "conveyor_computer_allow_login_passwords", False)
    kws = getattr(settings, "conveyor_computer_blocked_keywords", None)
    if isinstance(kws, (tuple, list)):
        configured = [str(k).strip().lower() for k in kws if str(k).strip()]
    else:
        configured = []
    combined = dict.fromkeys((*_HARD_BLOCKED_KEYWORDS, *configured))
    if allow_login:
        for kw in _LOGIN_PASSWORD_KEYWORDS:
            combined.pop(kw, None)
    return tuple(combined)


_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_SPACED_LETTERS = re.compile(r"(?<=\b\w) (?=\w\b)")


def _normalize_for_keywords(text: str) -> str:
    """Fold the spellings that slipped past a plain lowercase match:
    full-width letters (ｂａｎｋ), zero-width characters (b\u200bank, 银\u200b行)
    and letters spelled out with single spaces (b a n k)."""
    import unicodedata
    folded = _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text or "")).lower()
    return _SPACED_LETTERS.sub("", folded)


def contains_blocked_keyword(settings: Settings, text: str) -> str | None:
    """Return the first blocked keyword found in ``text`` (normalised), else None."""
    text = _normalize_for_keywords(text)
    if not text:
        return None
    for kw in _blocked_keywords(settings):
        if kw and kw in text:
            return kw
    return None


def is_action_allowed(settings: Settings, action: dict) -> bool:
    """True when the action type is in the configured allow-list."""
    if not isinstance(action, dict):
        return False
    act = action.get("action")
    allowed = getattr(settings, "conveyor_computer_allowed_actions", None)
    if isinstance(allowed, (tuple, list)):
        return str(act) in set(str(a) for a in allowed)
    return str(act) in {
        "observe", "click", "type", "hotkey", "scroll", "wait",
        "done", "stop",
    }


def normalize_action(action: object) -> dict:
    """Coerce a planner output into a well-formed action dict."""
    if not isinstance(action, dict):
        return {"action": "stop", "reason": "planner_returned_non_object"}
    act = action.get("action")
    if act in ("done", "stop"):
        return {"action": act, "summary": action.get("summary"), "reason": action.get("reason")}
    norm: dict[str, Any] = {"action": str(act) if act is not None else "unknown"}
    for key in (
        "x", "y", "dx", "dy", "seconds", "text", "keys",
        "pid", "window_id", "element_index", "element_token",
        "delivery_mode", "scope", "button",
        "_target_label", "label",
        "target_app",
        "_mock_active_app", "_mock_target_app",
        "_mock_element_hints", "_mock_pid", "_mock_window_id", "_mock_ax_app",
    ):
        if key in action:
            norm[key] = action[key]
    # A model string here would be an instruction to launch something. Only
    # the loop's own boolean preflight is accepted.
    if action.get("ensure_browser") is True:
        norm["ensure_browser"] = True
    return norm
