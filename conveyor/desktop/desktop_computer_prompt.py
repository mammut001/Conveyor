"""Prompt text and observation summaries for the desktop planner."""
from __future__ import annotations

import json
import re
from pathlib import Path

from conveyor.core.config import Settings
from conveyor.core.redaction import redact_text
from conveyor.desktop.desktop_screenshot import resolve_screenshot_dir


_BROWSER_NAV_RULE = (
    "浏览器导航：地址栏输入网址或搜索词后必须按 Enter 提交，再根据新页面截图核实结果。"
    "地址栏显示新网址不表示已打开该页面；禁止把旧正文作为新结果。"
    "状态 address_focused 表示地址栏已经聚焦，下一步应 type，勿重复 Ctrl+L；"
    "awaiting_submit 表示网址已输入但未提交，下一步应 hotkey [\"enter\"]，勿 done。"
    "若用户明确要求只输入不提交，则遵守该要求。\n"
)


_ALLOWED = ("observe", "click", "type", "hotkey", "scroll", "wait", "done", "stop")

# Optional model-written reasoning on each action (ReAct-style "thought").
# It never reaches the computer backend; it is only kept for the trajectory
# and shown back to the planner in a short form.
_THOUGHT_MAX = 120
_THOUGHT_SUMMARY_MAX = 60
_THOUGHT_RULE = (
    "每个动作都带一个可选字段 thought：一句简短中文，说明你看到了什么、为什么做这一步"
    "（不超过 120 字）。thought 不会被执行。不要在 thought 里复述要输入的文字、密码或令牌。\n"
)


def clean_thought(value: object) -> str | None:
    """A short, single-line thought string, or None when absent or unusable."""
    if not isinstance(value, str):
        return None
    # Model-written text is stored in the trajectory, so redact it like any
    # other free text before it is kept.
    text = " ".join(redact_text(value).split())
    if not text:
        return None
    return text[:_THOUGHT_MAX]


def pop_thought(action: object) -> str | None:
    """Remove ``thought`` from a planner action and return the cleaned text.

    The key is always removed so the action that is executed never carries
    it. For ``type`` actions the thought is dropped when it repeats the typed
    text, so typed input cannot leak through the model's reasoning.
    """
    if not isinstance(action, dict) or "thought" not in action:
        return None
    thought = clean_thought(action.pop("thought", None))
    if thought is None:
        return None
    if action.get("action") == "type":
        typed = action.get("text")
        if isinstance(typed, str) and typed.strip() and typed.strip() in thought:
            return None
    return thought


_SCREENSHOT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")


def planner_screenshot_path(settings: Settings, observation: dict) -> Path | None:
    """Local PNG for this observation, or None when the step has no image.

    The clicker saves ``{screenshot_id}.png`` under the desktop screenshot
    directory. Only a regular file inside that directory is attached, so a
    path in the observation cannot point the model at an arbitrary file.
    """
    if not isinstance(observation, dict):
        return None
    root = resolve_screenshot_dir(settings)
    sid = observation.get("screenshot_id")
    if isinstance(sid, str) and _SCREENSHOT_ID.match(sid):
        candidate = (root / f"{sid}.png").resolve()
        if _file_inside(candidate, root):
            return candidate
    raw = observation.get("path")
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw).expanduser().resolve()
        if candidate.suffix.lower() == ".png" and _file_inside(candidate, root):
            return candidate
    return None


def _file_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return False
    return path.is_file()


def _obs_summary(observation: dict) -> str:
    if not isinstance(observation, dict):
        return "no observation"
    parts: list[str] = []
    sid = observation.get("screenshot_id") or observation.get("sha256")
    if sid:
        parts.append(
            f"screenshot {sid} ({observation.get('width')}x{observation.get('height')})"
        )
    active = observation.get("active_app")
    if isinstance(active, str) and active.strip():
        parts.append(f"active_app={active.strip()[:64]}")
    ax_app = observation.get("ax_app")
    if isinstance(ax_app, str) and ax_app.strip():
        parts.append(f"ax_app={ax_app.strip()[:64]}")
    nav = observation.get("browser_navigation_status")
    if nav in ("address_focused", "awaiting_submit", "unknown"):
        parts.append(f"browser_navigation_status={nav}")
    # Surface AX / element / action hints so the planner can prefer them.
    for key in (
        "pid", "window_id", "element_index", "element_token",
        "elements", "element_hints", "windows", "action_hints", "ax_hints",
        "click_method", "effect",
    ):
        val = observation.get(key)
        if val is None or val == "" or val == []:
            continue
        if isinstance(val, (list, dict)):
            try:
                snippet = json.dumps(val, ensure_ascii=False)
            except Exception:
                snippet = str(val)
            # element_hints can be longer — keep more for digit matching.
            limit = 900 if key == "element_hints" else 2000 if key == "windows" else 240
            if len(snippet) > limit:
                snippet = snippet[: limit - 1] + "…"
            parts.append(f"{key}={snippet}")
        else:
            parts.append(f"{key}={val}")
    return "; ".join(parts) if parts else "no screenshot yet"


def _trajectory_summary(trajectory: list[dict]) -> str:
    if not trajectory:
        return "(none)"
    lines = []
    for entry in trajectory[-10:]:
        if not isinstance(entry, dict):
            continue
        act = entry.get("action_type") or entry.get("action") or "?"
        ok = "ok" if entry.get("result_ok", True) else "fail"
        extra = ""
        lab = entry.get("clicked_label")
        if isinstance(lab, str) and lab.strip():
            extra = f" label={lab.strip()[:16]}"
        else:
            red = entry.get("action_redacted") or {}
            if isinstance(red, dict) and red.get("element_index") is not None:
                extra = f" element_index={red.get('element_index')}"
        effect = entry.get("effect")
        if effect == "no_visible_change":
            extra += " visual_state=unchanged"
        thought = clean_thought(entry.get("thought"))
        if thought:
            extra += f" thought={thought[:_THOUGHT_SUMMARY_MAX]}"
        err = entry.get("error")
        if isinstance(err, str) and err.strip():
            extra += f" error={err.strip()[:64]}"
        lines.append(f"- {act} ({ok}){extra}")
    return "\n".join(lines) if lines else "(none)"


_CLICK_RULE = (
    "点击规则：\n"
    "- element_hints 里有目标的 label 时，用 element_index 点那个按钮。\n"
    "- 没有对应 label 时，用截图的窗口内像素作为 x、y，并带上 pid 和 window_id。"
    "落在按钮框里的点会按下那个按钮。\n"
    "- 点窗口的屏幕中心只会把窗口放到最前，不会按下按钮。"
    "只有该窗口还不是最前的非面板窗口时，才点它的屏幕中心。\n"
)


_SCREEN_CLICK_RULE = (
    "点击规则（这台桌面只有一张全屏截图）：\n"
    "- x、y 是截图里的屏幕像素，直接点你看到的位置；不需要 pid、window_id、element_index。\n"
    "- type、hotkey、scroll 作用在当前有焦点的地方：先 click 输入框，再 type。\n"
    "- 打开网址：hotkey [\"ctrl\",\"l\"] 聚焦地址栏，type 网址，再 hotkey [\"enter\"]。\n"
    "- 桌面上只有浏览器，不要尝试打开别的应用。\n"
)
# This desktop's driver maps dy > 0 to X11 button 5, which scrolls down.
_SCREEN_EXAMPLES = (
    '{"thought":"需要先看清当前页面","action":"observe"}\n'
    '{"thought":"点击输入框获得焦点","action":"click","x":640,"y":360}\n'
    '{"thought":"地址栏已聚焦，输入网址","action":"type","text":"要输入的文字"}\n'
    '{"thought":"地址栏未聚焦，先按 Ctrl+L","action":"hotkey","keys":["ctrl","l"]}\n'
    '{"thought":"结果在下方，向下滚动","action":"scroll","dx":0,"dy":500}\n'
    '{"thought":"等待页面加载","action":"wait","seconds":1}\n'
    '{"thought":"结果已在截图中确认","action":"done","summary":"完成说明"}\n'
    '{"thought":"无可用入口，无法继续","action":"stop","reason":"无法继续的原因"}\n\n'
)
