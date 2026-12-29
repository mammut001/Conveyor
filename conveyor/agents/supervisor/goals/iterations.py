from __future__ import annotations

import logging
import os
from http import HTTPStatus
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc

from .constants import (
    GOAL_RUNNING,
)
from .lifecycle import (
    _fail_goal,
    _finish_deadline,
)
from .store import (
    _GOAL_ACTIVE_TASK_STATES,
    _clear_iteration_task,
    _deadline_passed,
    _ensure_iteration,
    _set_iteration_task,
)
from . import api
from . import store

log = logging.getLogger("conveyor.supervisor_goals")

def _adopt_orphan_task(settings: Any, worktree_path: str, prompt: str) -> str:
    """Crash recovery: adopt an already-active task on this worktree whose goal
    text matches the iteration prompt exactly (a task created just before a crash)."""
    try:
        tasks = ags.list_tasks(settings, limit=500)
    except Exception:
        return ""
    for task in tasks:
        if str(task.get("state") or "") not in _GOAL_ACTIVE_TASK_STATES:
            continue
        if str(task.get("goal") or "") != prompt:
            continue
        wp = str(task.get("worktree_path") or "")
        if wp and os.path.realpath(wp) != os.path.realpath(worktree_path):
            continue
        return str(task.get("id") or "")
    return ""


def _goal_is_running(settings: Any, goal_id: str) -> bool:
    try:
        return str(store._get_goal_row(settings, goal_id).get("state") or "") == GOAL_RUNNING
    except Exception:
        return False


def _cancel_task_for_stopped_goal(server: Any, settings: Any, goal_id: str, task_id: str) -> None:
    if not task_id:
        return
    try:
        svc.cancel_scoped_task(server, settings, task_id, reason="目标已停止，取消本轮任务")
    except svc.SupervisorServiceError:
        log.warning("goal %s: cancel of task %s after stop failed", goal_id, task_id, exc_info=True)


def _redispatch_iteration_task(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    n: int,
    task_id: str,
) -> str:
    """Dispatch an iteration task that was created (`pending_dispatch`) but never dispatched."""
    goal_id = str(goal["id"])
    if not _goal_is_running(settings, goal_id):
        _cancel_task_for_stopped_goal(server, settings, goal_id, task_id)
        return ""
    if _deadline_passed(goal):
        _cancel_task_for_stopped_goal(server, settings, goal_id, task_id)
        _clear_iteration_task(settings, goal_id, n)
        _finish_deadline(settings, goal)
        return ""

    try:
        _repo_path, wt_path, managed = api._scope_paths(settings, goal)
    except svc.SupervisorServiceError as exc:
        _fail_goal(settings, goal, str(exc.message))
        return ""
    if not managed:
        _fail_goal(settings, goal, "目标的 worktree 不再是托管状态，无法继续执行")
        return ""

    if ags.has_active_task_for_worktree(settings, wt_path, exclude_task_id=task_id):
        return ""

    roles = goal.get("role_overrides") or {}
    try:
        svc.dispatch_scoped_task(
            server,
            settings,
            task_id,
            {"roles": roles} if roles else {},
        )
    except svc.SupervisorServiceError as exc:
        log.warning("goal %s iteration %s: task re-dispatch failed: %s", goal_id, n, exc.message)
        if exc.status == HTTPStatus.CONFLICT:
            return ""
        try:
            svc.cancel_scoped_task(server, settings, task_id, reason="目标派发失败，取消本轮任务")
        except svc.SupervisorServiceError:
            log.warning("goal %s: cleanup of task %s failed", goal_id, task_id, exc_info=True)
        _clear_iteration_task(settings, goal_id, n)
        _fail_goal(settings, goal, f"第 {n} 轮任务派发失败：{exc.message}")
        return ""
    except Exception as exc:
        log.exception("goal %s iteration %s: unexpected re-dispatch error", goal_id, n)
        _fail_goal(settings, goal, f"第 {n} 轮任务派发异常：{type(exc).__name__}")
        return ""

    if not _goal_is_running(settings, goal_id):
        _cancel_task_for_stopped_goal(server, settings, goal_id, task_id)
        return ""

    log.info("goal %s iteration %s re-dispatched pending task %s", goal_id, n, task_id)
    return task_id


def _start_iteration(server: Any, settings: Any, goal: dict[str, Any], n: int, prompt: str) -> str:
    """Ensure iteration `n` has a dispatched task. Returns the task id ('' when deferred)."""
    goal_id = str(goal["id"])
    if not _goal_is_running(settings, goal_id):
        return ""

    iteration = _ensure_iteration(settings, goal_id, n, prompt)
    if iteration["task_id"]:
        existing_tid = str(iteration["task_id"])
        existing_task = ags.get_task(settings, existing_tid)
        if existing_task is not None and str(existing_task.get("state") or "") == "pending_dispatch":
            return _redispatch_iteration_task(server, settings, goal, n, existing_tid)
        return existing_tid

    fresh_goal = store._get_goal_row(settings, goal_id)
    if fresh_goal["state"] != GOAL_RUNNING:
        return ""
    if _deadline_passed(fresh_goal):
        _finish_deadline(settings, fresh_goal)
        return ""

    try:
        _repo_path, wt_path, managed = api._scope_paths(settings, goal)
    except svc.SupervisorServiceError as exc:
        _fail_goal(settings, goal, str(exc.message))
        return ""
    if not managed:
        _fail_goal(settings, goal, "目标的 worktree 不再是托管状态，无法继续执行")
        return ""

    # Never run two tasks of one goal at once, and never start a new task while
    # the worktree still has an active task: just wait for the next tick.
    if ags.has_active_task_for_worktree(settings, wt_path):
        adopted = _adopt_orphan_task(settings, wt_path, prompt)
        if adopted:
            _set_iteration_task(settings, goal_id, n, adopted)
            if not _goal_is_running(settings, goal_id):
                _cancel_task_for_stopped_goal(server, settings, goal_id, adopted)
                return ""
            return adopted
        return ""

    if not _goal_is_running(settings, goal_id):
        return ""

    roles = goal.get("role_overrides") or {}
    task_id = ""
    try:
        task, _created = svc.create_scoped_task(
            settings,
            {
                "goal": prompt,
                "repo_id": goal["repo_id"],
                "worktree_id": goal["worktree_id"],
            },
        )
        task_id = str(task["id"])
        _set_iteration_task(settings, goal_id, n, task_id)
        if not _goal_is_running(settings, goal_id):
            _cancel_task_for_stopped_goal(server, settings, goal_id, task_id)
            return ""
        svc.dispatch_scoped_task(
            server,
            settings,
            task_id,
            {"roles": roles} if roles else {},
        )
        if not _goal_is_running(settings, goal_id):
            _cancel_task_for_stopped_goal(server, settings, goal_id, task_id)
            return ""
    except svc.SupervisorServiceError as exc:
        log.warning("goal %s iteration %s: task dispatch failed: %s", goal_id, n, exc.message)
        if task_id:
            # Task row exists but never ran: drop it so the next tick can retry cleanly.
            try:
                svc.cancel_scoped_task(server, settings, task_id, reason="目标派发失败，取消本轮任务")
            except svc.SupervisorServiceError:
                log.warning("goal %s: cleanup of task %s failed", goal_id, task_id, exc_info=True)
            _clear_iteration_task(settings, goal_id, n)
        if exc.status == HTTPStatus.CONFLICT:
            adopted = _adopt_orphan_task(settings, wt_path, prompt)
            if adopted:
                _set_iteration_task(settings, goal_id, n, adopted)
                if not _goal_is_running(settings, goal_id):
                    _cancel_task_for_stopped_goal(server, settings, goal_id, adopted)
                    return ""
                return adopted
            return ""
        _fail_goal(settings, goal, f"第 {n} 轮任务派发失败：{exc.message}")
        return ""
    except Exception as exc:  # defensive: never let one goal kill the loop
        log.exception("goal %s iteration %s: unexpected dispatch error", goal_id, n)
        _fail_goal(settings, goal, f"第 {n} 轮任务派发异常：{type(exc).__name__}")
        return ""
    log.info("goal %s iteration %s dispatched task %s", goal_id, n, task_id)
    return task_id
