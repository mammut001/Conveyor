from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc

from .constants import (
    DECISION_ASK_USER,
    DECISION_CONTINUE,
    GOAL_RUNNING,
)
from .decisions import (
    _apply_evaluation_decision,
    _evaluate_iteration,
    _reapply_decision,
)
from .evaluator import (
    _normalize_decision,
    _to_thread,
)
from .iterations import (
    _redispatch_iteration_task,
    _start_iteration,
)
from .lifecycle import (
    _fail_goal,
    _finish_deadline,
    _late_round_note,
    _running_goals,
)
from .prompts import (
    _first_iteration_prompt,
)
from .quota import (
    _resume_due_waiting_quota,
)
from .store import (
    _GOAL_INFLIGHT_STATES,
    _claim_iteration,
    _deadline_passed,
)
from . import api
from . import store

log = logging.getLogger("conveyor.supervisor_goals")

def recover_on_startup(server: Any, settings: Any) -> list[str]:
    """Startup pass for `waiting_quota` goals (called once by `SupervisorWorkerManager`).

    Overdue pauses resume and expired deadlines finish right away; the rest
    keep waiting via their stored `resume_at`, which every later tick checks.
    `running` goals need nothing here: the same tick resumes them as before.
    Returns the ids of goals that are still waiting for quota.
    """
    if settings is None or not svc.is_enabled(settings):
        return []
    try:
        pending = _resume_due_waiting_quota(settings)
    except Exception:
        log.exception("goal quota pause recovery failed")
        return []
    if pending:
        log.info("goal loop: %d goal(s) still waiting for model quota after restart", len(pending))
    return pending


def _recover_interrupted_iteration(
    server: Any, settings: Any, goal: dict[str, Any], iteration: dict[str, Any],
    iterations: list[dict[str, Any]], task: dict[str, Any],
) -> None:
    """Continue after a verified stopped writer, without replaying its task."""
    goal_id, task_id, n = str(goal["id"]), str(iteration["task_id"]), int(iteration["n"])
    if not _claim_iteration(settings, goal_id, n):
        return
    try:
        _, worktree_path, managed = api._scope_paths(settings, goal)
        task_path = str(task.get("worktree_path") or "")
        safe = bool(managed and task_path and os.path.realpath(task_path) == os.path.realpath(worktree_path))
        safe = safe and ags.lock_release_safe(settings, worktree_path, task_id)
        if safe:
            safe = ags.release_worktree_lock(settings, worktree_path, task_id)
    except (OSError, svc.SupervisorServiceError, ags.SupervisorStateError):
        safe = False

    if safe:
        decision = _normalize_decision({
            "decision": DECISION_CONTINUE,
            "reason": "上一轮执行中断，已确认写入进程停止；保留现有改动并继续。",
            "summary": f"第 {n} 轮执行中断，已保留工作目录中的改动。",
            "next_prompt": "上一轮执行中断。先检查工作目录中的现有改动和任务目标，保留已有有效成果；继续完成尚未完成的工作并运行验证。",
        })
    else:
        decision = _normalize_decision({
            "decision": DECISION_ASK_USER,
            "reason": "上一轮执行中断，暂时无法确认原进程已停止或工作目录可安全使用。",
            "summary": f"第 {n} 轮执行中断，现有改动已保留。",
            "question": "无法确认上一轮的写入进程已停止，已暂停继续执行。请检查原进程和工作目录后再继续。",
        })
    _apply_evaluation_decision(server, settings, goal, iteration, iterations, task, decision)


async def _advance_one_goal(server: Any, settings: Any, goal: dict[str, Any]) -> None:
    goal_id = goal["id"]
    goal = await _to_thread(store._get_goal_row, settings, goal_id)
    if goal["state"] != GOAL_RUNNING:
        return

    iterations = await _to_thread(store._iterations, settings, goal_id)
    if not iterations:
        if _deadline_passed(goal):
            await _to_thread(_finish_deadline, settings, goal, iterations)
            return

        late_note = _late_round_note(goal, iterations, first_round=True)
        if late_note:
            await _to_thread(_finish_deadline, settings, goal, iterations, note=late_note)
            return

        await _to_thread(
            _start_iteration,
            server,
            settings,
            goal,
            1,
            _first_iteration_prompt(goal, settings=settings),
        )
        return

    current = iterations[-1]
    if current.get("decision") or current.get("task_final_state") == "cancelled":
        await _to_thread(_reapply_decision, server, settings, goal, current, iterations)
        return

    if not current["task_id"]:
        # Crash between iteration insert and task creation, or resumed from waiting_quota:
        # enforce deadline before dispatching a new task.
        if _deadline_passed(goal):
            await _to_thread(_finish_deadline, settings, goal, iterations)
            return
        await _to_thread(_start_iteration, server, settings, goal, int(current["n"]), current["prompt"])
        return

    task = await _to_thread(ags.get_task, settings, current["task_id"])
    if task is None:
        await _to_thread(
            _fail_goal,
            settings,
            goal,
            f"第 {current['n']} 轮的任务记录缺失（task_id={current['task_id']}），目标无法继续",
        )
        return

    task_state = str(task.get("state") or "")
    if task_state == "pending_dispatch":
        await _to_thread(
            _redispatch_iteration_task,
            server,
            settings,
            goal,
            int(current["n"]),
            str(current["task_id"]),
        )
        return

    if task_state in _GOAL_INFLIGHT_STATES:
        return  # still active (even if deadline passed, let running round finish)

    if task_state == "interrupted":
        await _to_thread(_recover_interrupted_iteration, server, settings, goal, current, iterations, task)
        return

    await _evaluate_iteration(server, settings, goal, current, iterations, task)


async def advance_goals(server: Any, settings: Any) -> None:
    """Drive every `running` goal forward and resume `waiting_quota` goals whose
    pause is over. Called on each SupervisorWorkerManager tick."""
    if settings is None or not svc.is_enabled(settings):
        return
    try:
        await _to_thread(_resume_due_waiting_quota, settings)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("failed to check waiting_quota goals")

    try:
        goals = await _to_thread(_running_goals, settings)
    except Exception:
        log.exception("failed to list running goals")
        return
    for goal in goals:
        try:
            await _advance_one_goal(server, settings, goal)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("goal %s: advance failed", goal.get("id"))
