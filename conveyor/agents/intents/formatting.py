"""Pure formatting helpers for durations, executors, and deadlines."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any


DEFAULT_TIMED_GOAL_OUTCOME = "按你的项目笔记找最值得做的改进"

_EXECUTOR_ZH_LABELS: dict[str, str] = {
    "pool": "执行者池",
    "pi": "Pi",
    "claude": "Claude Code",
    "command-code": "Command Code",
    "codex": "Codex CLI",
    "antigravity": "Antigravity",
    "chat": "对话模型",
}

def _format_duration_zh(minutes: int) -> str:
    if minutes == 30:
        return "半小时"
    if minutes % 60 == 0:
        return f"{minutes // 60} 小时"
    if minutes % 60 == 30 and minutes > 60:
        return f"{minutes // 60} 个半小时"
    return f"{minutes} 分钟"

def _executor_label(executor: str) -> str:
    return _EXECUTOR_ZH_LABELS.get(executor, executor or "未配置")

def _format_executors_summary(role_executors: list[str]) -> str:
    if role_executors and all(ex == "pool" for ex in role_executors):
        return "由执行者池自动安排"
    distinct_labels: list[str] = []
    for ex in role_executors:
        label = _executor_label(ex)
        if label not in distinct_labels:
            distinct_labels.append(label)
    if not distinct_labels:
        return "未配置执行者"
    if len(distinct_labels) == 1:
        return f"用 {distinct_labels[0]}"
    return f"用 {'、'.join(distinct_labels[:-1])} 和 {distinct_labels[-1]}"

def _duration_clamp_note(requested: int, applied: int) -> str:
    """One sentence telling the user their requested duration was out of range."""
    def label(minutes: int) -> str:
        # 「半小时」 sits flush against Chinese; 「20 分钟」 gets a leading space.
        text = _format_duration_zh(minutes)
        return f" {text}" if text[:1].isdigit() else text
    bound = "最短" if requested < applied else "最长"
    return f"你说的是{label(requested)}，{bound}是{label(applied)}，所以按{label(applied)}安排。"

def format_relative_deadline_zh(minutes: int) -> str:
    """Format a positive minute duration as a timezone-independent relative end phrase."""
    total = max(1, int(minutes))
    if total < 60:
        return f"大约 {total} 分钟后结束"
    hours, rem = divmod(total, 60)
    if rem == 0:
        return f"大约 {hours} 小时后结束"
    return f"大约 {hours} 小时 {rem} 分后结束"

def _normalize_deadline_iso(deadline_at: Any) -> str | None:
    if deadline_at is None or isinstance(deadline_at, bool):
        return None
    if isinstance(deadline_at, (int, float)):
        try:
            return datetime.fromtimestamp(float(deadline_at), tz=timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(deadline_at, str):
        raw = deadline_at.strip()
        if not raw:
            return None
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.isoformat(timespec="seconds")
    return None

def _format_remaining_zh(remaining_seconds: int | None) -> str:
    if remaining_seconds is None:
        return ""
    rem = max(0, int(remaining_seconds))
    if rem == 0:
        return "已到结束时间"
    if rem < 60:
        return "还剩不到 1 分钟"
    total_mins = math.ceil(rem / 60)
    if total_mins < 60:
        return f"还剩 {total_mins} 分钟"
    hours, mins = divmod(total_mins, 60)
    if mins == 0:
        return f"还剩 {hours} 小时"
    return f"还剩 {hours} 小时 {mins} 分"
