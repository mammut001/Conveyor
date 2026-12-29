"""Deterministic click shortcuts for the desktop computer planner."""
from __future__ import annotations

import re
from typing import Any

from conveyor.desktop.desktop_computer_goals import extract_single_digit_click_goal
from conveyor.desktop.desktop_computer_policy import (
    _HARD_BLOCKED_KEYWORDS,
    _LOGIN_PASSWORD_KEYWORDS,
)


def _hint_label(h: dict) -> str:
    return str(h.get("label") or "").strip()


def _find_hint(
    observation: dict,
    *,
    label: str | None = None,
    labels: tuple[str, ...] | None = None,
) -> dict | None:
    hints = observation.get("element_hints") if isinstance(observation, dict) else None
    if not isinstance(hints, list):
        return None
    wanted: list[str] = []
    if label is not None:
        wanted.append(label)
    if labels:
        wanted.extend(labels)
    wanted_l = [w.lower() for w in wanted if w]
    for h in hints:
        if not isinstance(h, dict):
            continue
        lab = _hint_label(h)
        if not lab:
            continue
        if lab.lower() in wanted_l or lab in wanted:
            return h
    return None


def _ax_click_from_hint(observation: dict, hint: dict) -> dict | None:
    try:
        pid = int(observation.get("pid"))
        window_id = int(observation.get("window_id"))
        element_index = int(hint.get("element_index"))
    except (TypeError, ValueError):
        return None
    action: dict[str, Any] = {
        "action": "click",
        "pid": pid,
        "window_id": window_id,
        "element_index": element_index,
    }
    lab = _hint_label(hint)
    if lab:
        action["_target_label"] = lab
    token = hint.get("element_token")
    if isinstance(token, str) and token.strip():
        action["element_token"] = token.strip()
    return action


def _trajectory_labels(trajectory: list[dict]) -> list[str]:
    labels: list[str] = []
    for entry in trajectory or []:
        if not isinstance(entry, dict):
            continue
        if not entry.get("result_ok", True):
            continue
        if entry.get("action_type") != "click":
            continue
        lab = entry.get("clicked_label")
        if isinstance(lab, str) and lab.strip():
            labels.append(lab.strip())
            continue
        red = entry.get("action_redacted") or {}
        if isinstance(red, dict):
            tl = red.get("_target_label") or red.get("label")
            if isinstance(tl, str) and tl.strip():
                labels.append(tl.strip())
    return labels


def maybe_simple_digit_action(
    *,
    goal: str,
    observation: dict,
    trajectory: list[dict],
) -> dict | None:
    """Deterministic plan for single-digit click goals (no Codex thrash).

    Sequence: observe (if needed) → Clear/All Clear as needed → click digit
    once → done. Calculator may expose ``Clear`` first and only reveal
    ``All Clear`` after the first click while an expression is active.
    Returns None when the goal is not a simple single-digit click.
    """
    digit = extract_single_digit_click_goal(goal)
    if digit is None:
        return None

    labels_done = [lab.lower() for lab in _trajectory_labels(trajectory)]
    digit_clicked = digit in labels_done or any(
        lab == digit for lab in _trajectory_labels(trajectory)
    )
    if digit_clicked:
        return {
            "action": "done",
            "summary": f"clicked digit {digit}",
        }

    obs = observation if isinstance(observation, dict) else {}
    hints = obs.get("element_hints")
    pid = obs.get("pid")
    window_id = obs.get("window_id")
    if not isinstance(hints, list) or not hints or pid is None or window_id is None:
        # An observe already saved a screenshot and still has no button
        # labels. Hand the image to the model instead of observing forever.
        if _observation_has_screenshot(obs):
            return None
        return {"action": "observe"}

    # A Calculator expression can expose "Clear" first; that clears only the
    # active operand and then exposes "All Clear". Treat only a successful
    # All Clear/AC click as fully cleared, using the fresh post-action hints.
    fully_cleared = any(lab in ("all clear", "ac") for lab in labels_done)
    if not fully_cleared:
        clear_hint = _find_hint(obs, labels=("All Clear", "Clear", "AC"))
        if clear_hint is not None:
            click = _ax_click_from_hint(obs, clear_hint)
            if click is not None:
                return click

    digit_hint = _find_hint(obs, label=digit)
    if digit_hint is None:
        if _observation_has_screenshot(obs):
            return None
        return {
            "action": "stop",
            "reason": f"digit_{digit}_not_in_element_hints",
        }
    click = _ax_click_from_hint(obs, digit_hint)
    if click is None:
        return {"action": "stop", "reason": f"digit_{digit}_ax_incomplete"}
    return click


# "点击" must be tried before "点", or the label keeps the extra character.
_FOLLOWUP_CLICK_LABEL = re.compile(
    r"^(?:再|然后|接着|继续)?再?(?:点击|点|按)\s*(.+)$"
)

# Spoken calculator buttons. The on-screen label is the symbol, not the word.
_SPOKEN_BUTTONS = {
    "等号": ("=", "equals"),
    "等于": ("=", "equals"),
    "加号": ("+", "＋", "add", "plus"),
    "减号": ("-", "−", "minus", "subtract"),
    "乘号": ("×", "*", "multiply"),
    "除号": ("÷", "/", "divide"),
    "小数点": (".", "decimal", "point"),
    "清除": ("Clear", "All Clear", "AC"),
    "全清": ("All Clear", "AC", "Clear"),
    "归零": ("All Clear", "AC"),
}


def _followup_spoken(goal: str) -> str | None:
    """The button words in a short click follow-up, or None."""
    body = (goal or "").strip()
    if not body or len(body) > 32:
        return None
    match = _FOLLOWUP_CLICK_LABEL.match(body)
    if match is None:
        return None
    label = match.group(1).strip().strip("。.!！?？，,")
    if not label or len(label) > 16:
        return None
    # A single digit stays on the digit shortcut, which clears first.
    if len(label) == 1 and label.isdigit():
        return None
    lowered = label.lower()
    for keyword in (*_HARD_BLOCKED_KEYWORDS, *_LOGIN_PASSWORD_KEYWORDS):
        if keyword and keyword in lowered:
            return None
    return label


def followup_click_labels(goal: str) -> tuple[str, ...] | None:
    """Labels to press for a named follow-up click, or None to use Codex."""
    spoken = _followup_spoken(goal)
    if spoken is None:
        return None
    aliases = _SPOKEN_BUTTONS.get(spoken)
    if aliases:
        return (spoken, *aliases)
    return (spoken,)


def _calculator_window(observation: dict) -> dict | None:
    """A calculator window from the observe list, if one is open."""
    windows = observation.get("windows") if isinstance(observation, dict) else None
    if not isinstance(windows, list):
        return None
    for row in windows:
        if not isinstance(row, dict):
            continue
        app = str(row.get("app") or "")
        title = str(row.get("title") or "")
        blob = f"{app} {title}".lower()
        if "calc" not in blob and "计算器" not in app and "计算器" not in title:
            continue
        try:
            int(row.get("pid"))
            int(row.get("window_id"))
        except (TypeError, ValueError):
            continue
        return row
    return None


def maybe_followup_label_action(
    *,
    goal: str,
    observation: dict,
    trajectory: list[dict],
) -> dict | None:
    """Press a named button without Codex. Never clears unless asked.

    ``再点等号`` looks for ``=``. The chat window is often in front after
    发送, so a calculator word whose label is missing looks at the
    calculator window next. Any other miss returns None and the model
    sees the screenshot. This path does not press Clear on the way.
    """
    spoken = _followup_spoken(goal)
    wanted = followup_click_labels(goal)
    if spoken is None or wanted is None:
        return None

    done = {lab.lower() for lab in _trajectory_labels(trajectory)}
    if any(label.lower() in done for label in wanted):
        return {"action": "done", "summary": f"clicked {wanted[0]}"}

    obs = observation if isinstance(observation, dict) else {}
    hints = obs.get("element_hints")
    pid = obs.get("pid")
    window_id = obs.get("window_id")
    if not isinstance(hints, list) or not hints or pid is None or window_id is None:
        if _observation_has_screenshot(obs):
            return None
        return {"action": "observe"}

    hint = _find_hint(obs, labels=wanted)
    if hint is not None:
        return _ax_click_from_hint(obs, hint)

    if spoken in _SPOKEN_BUTTONS:
        window = _calculator_window(obs)
        if window is not None:
            target_pid = int(window["pid"])
            target_wid = int(window["window_id"])
            if target_pid != int(pid):
                # Do not set target_app. On Linux the app name is not
                # "Calculator", and a name miss fails the step.
                return {
                    "action": "observe",
                    "pid": target_pid,
                    "window_id": target_wid,
                }
    return None


def resolve_clicked_label(action: dict, observation: dict) -> str | None:
    """Best-effort label for a click (from action or matching element_hints)."""
    if not isinstance(action, dict) or action.get("action") != "click":
        return None
    for key in ("_target_label", "label"):
        val = action.get(key)
        if isinstance(val, str) and val.strip() and len(val.strip()) <= 32:
            return val.strip()
    try:
        idx = int(action.get("element_index"))
    except (TypeError, ValueError):
        return None
    hints = observation.get("element_hints") if isinstance(observation, dict) else None
    if not isinstance(hints, list):
        return None
    for h in hints:
        if not isinstance(h, dict):
            continue
        try:
            if int(h.get("element_index")) == idx:
                lab = _hint_label(h)
                return lab or None
        except (TypeError, ValueError):
            continue
    return None


def _observation_has_screenshot(observation: dict) -> bool:
    sid = observation.get("screenshot_id") if isinstance(observation, dict) else None
    return isinstance(sid, str) and bool(sid.strip())
