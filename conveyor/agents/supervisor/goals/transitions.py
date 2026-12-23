from __future__ import annotations

from typing import Any

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate

from .constants import (
    DECISION_ACHIEVED,
    DECISION_ASK_USER,
    DECISION_CONTINUE,
    DECISION_GIVE_UP,
    EVALUATOR_UNAVAILABLE_QUESTION,
    GOAL_ACHIEVED,
    GOAL_EXHAUSTED,
    GOAL_FAILED,
    GOAL_MODE_CONTINUOUS,
    GOAL_MODE_OUTCOME,
    GOAL_RUNNING,
    GOAL_STOPPED,
    GOAL_WAITING_USER,
    MAX_NEXT_PROMPT_CHARS,
    MAX_SUMMARY_CHARS,
    NO_NEXT_PROMPT_QUESTION,
)
from .evaluator import (
    _completion_is_current,
    _stage_eval_fields,
)
from .iterations import (
    _start_iteration,
)
from .lifecycle import (
    _fail_goal,
    _finish_deadline,
    _finish_goal,
    _late_round_note,
)
from .prompts import (
    _continuation_prompt,
    _continuous_next_prompt,
)
from .reports import (
    _maybe_post_progress_digest,
)
from .store import (
    _deadline_passed,
    _update_goal,
    _utc_now,
)
from . import store

_STALE_ACCEPTANCE_REASON = "本轮验收已失效或无法确认，当前代码需要重新验证。"
_STALE_ACCEPTANCE_NEXT = "上一次验收后代码可能发生变化。检查当前工作目录和目标，保留有效改动，重新运行必要验证并完成独立审阅。"


def _advance_to_next_iteration_or_stop(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    *,
    next_n: int,
    summary: str,
    next_prompt: str,
    iterations: list[dict[str, Any]],
    round_passed: bool,
) -> None:
    goal_id = str(goal["id"])
    fresh_goal = store._get_goal_row(settings, goal_id)
    if fresh_goal["state"] != GOAL_RUNNING:
        return
    if _deadline_passed(fresh_goal):
        _finish_deadline(settings, fresh_goal, iterations)
        return

    late_note = _late_round_note(fresh_goal, iterations)
    if late_note:
        _finish_deadline(settings, fresh_goal, iterations, note=late_note)
        return

    used = len(iterations)
    max_iterations = int(fresh_goal["max_iterations"])
    if used >= max_iterations:
        if next_prompt and len(next_prompt) <= MAX_NEXT_PROMPT_CHARS:
            _update_goal(settings, goal_id, last_next_prompt=next_prompt)
        _finish_goal(
            settings,
            fresh_goal,
            GOAL_EXHAUSTED,
            summary=summary,
            stop_reason=f"迭代预算已用完（{max_iterations} 轮），目标尚未达成",
        )
        return

    is_continuous = str(fresh_goal.get("mode") or GOAL_MODE_OUTCOME) == GOAL_MODE_CONTINUOUS
    if is_continuous and round_passed:
        prompt = _continuous_next_prompt(
            fresh_goal, next_n, iterations, next_suggestion=next_prompt, settings=settings
        )
    else:
        prompt = _continuation_prompt(fresh_goal, next_n, next_prompt, settings=settings)

    updates: dict[str, Any] = {
        "summary": truncate(redact_text(summary), MAX_SUMMARY_CHARS),
        "updated_at": _utc_now(),
    }
    if next_prompt and len(next_prompt) <= MAX_NEXT_PROMPT_CHARS:
        updates["last_next_prompt"] = next_prompt
    _update_goal(settings, goal_id, **updates)
    _start_iteration(server, settings, fresh_goal, next_n, prompt)
    _maybe_post_progress_digest(settings, store._get_goal_row(settings, goal_id), iterations)


def _reapply_decision(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    iteration: dict[str, Any],
    iterations: list[dict[str, Any]],
) -> None:
    """Idempotently finish applying a stored iteration decision when a goal is still
    `running` (recovery after a failure between `_record_decision` and goal transition)."""
    goal_id = str(goal["id"])
    goal = store._get_goal_row(settings, goal_id)
    if goal["state"] != GOAL_RUNNING:
        return

    n = int(iteration["n"])
    is_continuous = str(goal.get("mode") or GOAL_MODE_OUTCOME) == GOAL_MODE_CONTINUOUS
    stored_decision = str(iteration.get("decision") or "").strip().lower()
    reason = str(iteration.get("decision_reason") or "")
    state = str(iteration.get("task_final_state") or "")
    if not state and iteration.get("task_id"):
        task = ags.get_task(settings, str(iteration["task_id"])) or {}
        state = str(task.get("state") or "")
    summary = str(goal.get("summary") or "") or f"第 {n} 轮已结束，任务状态：{state}。"

    if state == "cancelled" and not stored_decision:
        _finish_goal(
            settings,
            goal,
            GOAL_STOPPED,
            summary=summary,
            stop_reason="本轮任务被取消，目标已停止",
        )
        return

    if stored_decision == DECISION_ACHIEVED:
        task_id = str(iteration.get("task_id") or "")
        task = ags.get_task(settings, task_id) if task_id else None
        if task is None:
            if _deadline_passed(goal):
                _finish_deadline(settings, goal, iterations)
                return
            _fail_goal(settings, goal, f"第 {n} 轮的任务记录缺失，无法确认目标结果")
            return
        if not _completion_is_current(settings, task_id):
            _stage_eval_fields(settings, goal_id, summary=_STALE_ACCEPTANCE_REASON,
                               last_next_prompt=_STALE_ACCEPTANCE_NEXT)
            store._record_decision(settings, goal_id, n, decision=DECISION_CONTINUE,
                             reason=_STALE_ACCEPTANCE_REASON, task_state=state)
            updated = dict(iteration, decision=DECISION_CONTINUE, decision_reason=_STALE_ACCEPTANCE_REASON)
            _reapply_decision(server, settings, store._get_goal_row(settings, goal_id), updated, iterations)
            return
    if stored_decision == DECISION_ACHIEVED and not is_continuous:
        _finish_goal(
            settings,
            goal,
            GOAL_ACHIEVED,
            summary=summary,
            stop_reason=reason or "评估器判断目标已达成",
        )
        return

    if _deadline_passed(goal):
        _finish_deadline(settings, goal, iterations)
        return

    if stored_decision == DECISION_GIVE_UP:
        _finish_goal(
            settings,
            goal,
            GOAL_FAILED,
            summary=summary,
            stop_reason=reason or "评估器判断目标无法达成",
        )
        return

    if stored_decision == DECISION_ASK_USER:
        question = str(goal.get("question") or "") or reason or EVALUATOR_UNAVAILABLE_QUESTION
        _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        return

    if stored_decision == DECISION_CONTINUE or (stored_decision == DECISION_ACHIEVED and is_continuous):
        if _deadline_passed(goal):
            _finish_deadline(settings, goal, iterations)
            return

        used = len(iterations)
        max_iterations = int(goal["max_iterations"])
        if used >= max_iterations:
            _finish_goal(
                settings,
                goal,
                GOAL_EXHAUSTED,
                summary=summary,
                stop_reason=f"迭代预算已用完（{max_iterations} 轮），目标尚未达成",
            )
            return

        round_passed = bool(iteration.get("passed")) or (state == "completed" and is_continuous)
        next_prompt = str(goal.get("last_next_prompt") or "").strip()
        if not (is_continuous and round_passed) and (not next_prompt or len(next_prompt) > MAX_NEXT_PROMPT_CHARS):
            _stage_eval_fields(settings, goal_id, summary=summary, question=NO_NEXT_PROMPT_QUESTION)
            store._record_decision(
                settings,
                goal_id,
                n,
                decision=DECISION_ASK_USER,
                reason="continue 缺少可用的 next_prompt",
                task_state=state,
                passed=round_passed,
                round_title=str(iteration.get("round_title") or ""),
            )
            _finish_goal(
                settings,
                goal,
                GOAL_WAITING_USER,
                summary=summary,
                question=NO_NEXT_PROMPT_QUESTION,
            )
            return

        _advance_to_next_iteration_or_stop(
            server,
            settings,
            goal,
            next_n=n + 1,
            summary=summary,
            next_prompt=next_prompt,
            iterations=iterations,
            round_passed=round_passed,
        )
