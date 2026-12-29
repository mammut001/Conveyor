from __future__ import annotations

import logging
import os
from typing import Any, Callable

from conveyor.agents import goal_notify
from conveyor.agents.goal_notify import NOTIFY_STATES as GOAL_NOTIFY_STATES
from conveyor.core.redaction import redact_text, truncate

from .api import (
    _goal_usage,
)
from .constants import (
    GOAL_EXHAUSTED,
    GOAL_FAILED,
    GOAL_RUNNING,
    GOAL_TERMINAL_STATES,
    GOAL_WAITING_QUOTA,
    LATE_ROUND_FRACTION,
    MAX_QUESTION_CHARS,
    MAX_REASON_CHARS,
    MAX_SUMMARY_CHARS,
    STOP_REASON_DEADLINE,
)
from .reports import (
    _on_goal_terminal,
)
from .store import (
    _connect,
    _goal_row_to_dict,
    _parse_utc,
    _update_goal,
    _utc_now,
)
from . import api
from . import store

log = logging.getLogger("conveyor.supervisor_goals")

def _finish_goal(
    settings: Any,
    goal: dict[str, Any],
    state: str,
    *,
    summary: str,
    question: str = "",
    stop_reason: str = "",
) -> dict[str, Any]:
    now = _utc_now()
    clean_question = truncate(redact_text(question or ""), MAX_QUESTION_CHARS)
    clean_summary = truncate(redact_text(summary or ""), MAX_SUMMARY_CHARS)
    clean_stop_reason = truncate(redact_text(stop_reason or ""), MAX_REASON_CHARS)
    if state in GOAL_TERMINAL_STATES:
        terminal_snapshot = dict(goal)
        terminal_snapshot.update(
            {
                "state": state,
                "question": clean_question,
                "summary": clean_summary,
                "stop_reason": clean_stop_reason,
                "resume_at": None,
                "updated_at": now,
            }
        )
        _on_goal_terminal(settings, terminal_snapshot)
    updated = _update_goal(
        settings,
        goal["id"],
        state=state,
        question=clean_question,
        summary=clean_summary,
        stop_reason=clean_stop_reason,
        resume_at=None,
        updated_at=now,
    )
    updated["usage"] = _goal_usage(settings, store._iterations(settings, goal["id"]))
    log.info("goal %s -> %s (%s)", goal["id"], state, updated.get("stop_reason") or updated.get("question") or "")
    # Tell the owner on Telegram / Feishu / Web Push. Non-blocking and idempotent;
    # `stopped` is skipped because the owner stopped the goal themselves.
    if state in GOAL_NOTIFY_STATES:
        goal_notify.notify_goal_change(settings, updated, state)
    return updated


def _min_round_start_seconds() -> int:
    raw = os.getenv("CONVEYOR_GOAL_MIN_ROUND_START_SECONDS", "300")
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 300


def _zh_minutes(seconds: float) -> str:
    minutes = int(seconds // 60)
    return "不到 1 分钟" if minutes < 1 else f"约 {minutes} 分钟"


def _late_round_note(
    goal: dict[str, Any], iterations: list[dict[str, Any]], *, first_round: bool = False,
) -> str | None:
    """Plain-Chinese stop note when a time-boxed goal has too little time left to
    start another round; None when the round should start."""
    min_seconds = _min_round_start_seconds()
    deadline_dt = _parse_utc(goal.get("deadline_at"))
    if min_seconds <= 0 or deadline_dt is None:
        return None
    remaining = (deadline_dt - store._now()).total_seconds()
    durations: list[float] = []
    for item in iterations:
        start, end = _parse_utc(item.get("started_at")), _parse_utc(item.get("finished_at"))
        if start is not None and end is not None and end > start:
            durations.append((end - start).total_seconds())
    durations.sort()
    typical = durations[len(durations) // 2] if durations else 0.0
    threshold = min_seconds if first_round else max(min_seconds, LATE_ROUND_FRACTION * typical)
    if remaining >= threshold:
        return None
    note = f"时间快到了：只剩{_zh_minutes(remaining)}，不够再跑一轮"
    if typical and not first_round:
        note += f"（每轮大约 {max(1, round(typical / 60))} 分钟）"
    note += "，就在这里停了。"
    if not first_round:
        enriched = api._enrich_goal_dict(goal, iterations)
        note += f"一共跑了 {int(enriched['rounds_total'])} 轮，其中 {int(enriched['rounds_passed'])} 轮通过检查。"
    return note


def _finish_deadline(
    settings: Any,
    goal: dict[str, Any],
    iterations: list[dict[str, Any]] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    iters = iterations if iterations is not None else store._iterations(settings, str(goal["id"]))
    enriched = api._enrich_goal_dict(goal, iters)
    total = int(enriched["rounds_total"])
    passed = int(enriched["rounds_passed"])
    summary = note or f"时间到了：一共跑了 {total} 轮，其中 {passed} 轮通过检查。"
    return _finish_goal(
        settings,
        goal,
        GOAL_EXHAUSTED,
        summary=summary,
        stop_reason=STOP_REASON_DEADLINE,
    )


def _fail_goal(settings: Any, goal: dict[str, Any], reason: str) -> dict[str, Any]:
    return _finish_goal(
        settings,
        goal,
        GOAL_FAILED,
        summary=f"目标已失败：{reason}",
        stop_reason=reason,
    )


def _running_goals(settings: Any) -> list[dict[str, Any]]:
    conn = _connect(settings)
    try:
        rows = conn.execute(
            "SELECT * FROM supervisor_goals WHERE state = ? ORDER BY created_at ASC, id ASC",
            (GOAL_RUNNING,),
        ).fetchall()
    finally:
        conn.close()
    return [_goal_row_to_dict(r) for r in rows]


def _waiting_quota_goals(settings: Any) -> list[dict[str, Any]]:
    conn = _connect(settings)
    try:
        rows = conn.execute(
            "SELECT * FROM supervisor_goals WHERE state = ? ORDER BY created_at ASC, id ASC",
            (GOAL_WAITING_QUOTA,),
        ).fetchall()
    finally:
        conn.close()
    return [_goal_row_to_dict(r) for r in rows]
