"""Goal classification for the desktop computer planner."""
from __future__ import annotations

import re


def is_observe_only_goal(goal: str) -> bool:
    """True only for goals that explicitly require read-only observation."""
    text = (goal or "").strip().lower()
    if not text:
        return False
    asks_observe = any(token in text for token in ("observe", "观察", "看一下", "查看"))
    forbids_mutation = any(
        token in text
        for token in (
            "不要点击", "严禁点击", "禁止点击", "不要输入", "严禁输入",
            "只观察", "仅观察", "observe only", "only observe",
            "do not click", "don't click", "without clicking",
            "do not type", "without typing",
        )
    )
    if not (asks_observe and forbids_mutation):
        return False
    # Remove explicit prohibition clauses, then reject any remaining positive
    # action clause (for example: "不要输入，然后点击 1").
    remaining = re.sub(
        r"(?:不要|严禁|禁止|不)(?:(?:点击|输入|滚动|按下|快捷键|、|，|或|和|\s))+",
        "",
        text,
    )
    remaining = re.sub(
        r"(?:do\s+not|don't|without)\s+"
        r"(?:click(?:ing)?|typ(?:e|ing)|scroll(?:ing)?|press(?:ing)?|hotkey)"
        r"(?:\s*(?:,|or|and)\s*"
        r"(?:click(?:ing)?|typ(?:e|ing)|scroll(?:ing)?|press(?:ing)?|hotkey))*",
        "",
        remaining,
    )
    return re.search(
        r"(?:点击|输入|滚动|按下)|\b(?:click|type|scroll|hotkey|press)\b",
        remaining,
    ) is None


def maybe_observe_only_action(
    *,
    goal: str,
    trajectory: list[dict],
) -> dict | None:
    """Deterministic observe -> done policy for explicit read-only goals."""
    if not is_observe_only_goal(goal):
        return None
    observed = any(
        isinstance(entry, dict)
        and entry.get("action_type") == "observe"
        and entry.get("result_ok", True)
        for entry in (trajectory or [])
    )
    if observed:
        return {"action": "done", "summary": "read-only observation completed"}
    return {"action": "observe"}


def infer_target_app(goal: str) -> str | None:
    """Infer only an explicitly named common desktop app from a goal."""
    raw = goal or ""
    if "计算器" in raw:
        return "Calculator"
    text = raw.lower()
    apps = (
        "calculator", "safari", "chrome", "google chrome", "firefox",
        "finder", "notes", "textedit", "calendar", "mail", "slack",
        "chatgpt", "preview", "music", "spotify",
    )
    for app in sorted(apps, key=len, reverse=True):
        if app in text:
            return app.title() if app != "textedit" else "TextEdit"
    return None


def goal_needs_loaded_page(goal: str) -> bool:
    """True when success requires leaving the browser's initial blank page.

    The loop only uses this with a window title the desktop already reported.
    It does not read pixels or decide whether a forecast is correct.
    """
    text = (goal or "").lower()
    return any(word in text for word in (
        "webpage", "website", "weather", "http://", "https://",
        "网页", "网站", "天气",
    ))


def goal_needs_browser(goal: str) -> bool:
    """Recognize desktop goals whose first useful surface is a browser.

    Only used for a fixed browser bootstrap, not for URL inference, shell
    commands, or changing the user's selected desktop.
    """
    text = (goal or "").lower()
    return any(word in text for word in (
        "browser", "firefox", "chromium", "chrome", "safari", "webpage", "website",
        "weather", "浏览器", "网页", "网站", "天气",
    ))


def extract_single_digit_click_goal(goal: str) -> str | None:
    """If goal asks to click exactly one digit 0-9, return that digit, else None."""
    g = (goal or "").strip()
    if not g:
        return None
    found: list[str] = []
    patterns = (
        r"点击数字\s*([0-9])",
        r"点(?:击)?\s*数字\s*([0-9])",
        r"(?:点|按)\s*([0-9])(?:\s|$|，|,|。|然后|并|完成)",
        r"click\s+(?:the\s+)?(?:digit\s+|number\s+)?([0-9])\b",
        r"press\s+(?:the\s+)?(?:digit\s+|number\s+)?([0-9])\b",
    )
    for pat in patterns:
        found.extend(re.findall(pat, g, flags=re.IGNORECASE))
    # De-dupe preserving order.
    unique = list(dict.fromkeys(found))
    if len(unique) != 1:
        return None
    # Reject multi-digit arithmetic goals ("1+2", "11") when extra digits appear.
    other_digits = re.findall(r"[0-9]", g)
    if len(other_digits) > 1 and not re.search(
        r"(?:点击数字|数字|digit|number)\s*" + re.escape(unique[0]),
        g,
        flags=re.IGNORECASE,
    ):
        # Goal text may include step numbers; only allow if the sole
        # "click target" pattern matched once and other digits are not
        # also click targets. Conservative: if >1 digit chars and more
        # than one unique digit, refuse.
        if len(set(other_digits)) > 1:
            return None
    return unique[0]
