from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import goal_notify
from conveyor.agents import supervisor_diff as diff_mod
from conveyor.agents import supervisor_service as svc
from conveyor.core.redaction import redact_text, truncate

from .constants import (
    DECISION_ACHIEVED,
    GOAL_ACHIEVED,
    GOAL_EXHAUSTED,
    GOAL_FAILED,
    GOAL_ID_PREFIX,
    GOAL_RUNNING,
    GOAL_STOPPED,
    GOAL_WAITING_USER,
    MAX_EXTEND_MESSAGE_CHARS,
    MAX_EXTEND_ROUNDS,
    MAX_TIMEBOXED_ITERATIONS,
    MIN_EXTEND_ROUNDS,
)
from .inputs import (
    _clamp_duration_minutes,
    _clamp_max_iterations,
    _clean_mode,
    _clean_outcome,
    _clean_title,
)
from .store import (
    _GOAL_ACTIVE_TASK_STATES,
    _connect,
    _deadline_passed,
    _format_utc,
    _goal_reply_lock,
    _goal_row_to_dict,
    _iteration_ran,
    _parse_utc,
    _service_error,
    _update_goal,
    _utc_now,
)
from .wake import (
    _wake_goal_worker,
)
from . import store

log = logging.getLogger("conveyor.supervisor_goals")

def _compute_remaining_seconds(deadline_at: str | None) -> int | None:
    deadline_dt = _parse_utc(deadline_at)
    if deadline_dt is None:
        return None
    delta = (deadline_dt - store._now()).total_seconds()
    if delta <= 0:
        return 0
    return math.ceil(delta)


def _goal_usage(
    settings: Any,
    iterations: list[dict[str, Any]],
    *,
    usage_by_task: dict[str, dict[str, int]] | None = None,
) -> dict[str, int]:
    """Goal total model usage: sum over the tasks of its rounds.

    Rounds that never produced a task contribute nothing, and tasks whose runs
    reported no usage stay at zero (the per-task counts carry that signal).
    ``runs_without_usage`` and ``runs_before_recording`` are summed too, so the
    goal-level copy can tell "an executor stayed silent" from "that round
    predates usage recording".
    """
    task_ids = [str(it.get("task_id") or "") for it in iterations if it.get("task_id")]
    if usage_by_task is None:
        usage_by_task = ags.tasks_usage(settings, task_ids)
    total = ags.empty_usage()
    for tid in dict.fromkeys(task_ids):
        entry = usage_by_task.get(tid)
        if not entry:
            continue
        for key in total:
            total[key] += int(entry.get(key) or 0)
    return total


def _enrich_goal_dict(
    goal: dict[str, Any],
    iterations: list[dict[str, Any]],
    *,
    settings: Any = None,
) -> dict[str, Any]:
    from .reports import INTEGRITY_STATES, _goal_integrity_warnings
    rounds_total = sum(1 for it in iterations if _iteration_ran(it))
    rounds_passed = sum(
        1 for it in iterations
        if bool(it.get("passed")) or it.get("decision") == DECISION_ACHIEVED
    )
    enriched = dict(goal)
    enriched["rounds_passed"] = rounds_passed
    enriched["rounds_total"] = rounds_total
    enriched["remaining_seconds"] = _compute_remaining_seconds(enriched.get("deadline_at"))
    enriched["integrity_warnings"] = []
    if settings is not None and str(enriched.get("state") or "") in INTEGRITY_STATES:
        enriched["integrity_warnings"] = _goal_integrity_warnings(settings, enriched)
    return enriched


def _scope_paths(settings: Any, goal: dict[str, Any]) -> tuple[str, str, bool]:
    """Resolve the goal's `(repo_path, worktree_path, managed)` from the web registry."""
    conn = svc._connect(settings)
    try:
        repo = conn.execute(
            "SELECT canonical_path FROM supervisor_repositories WHERE id = ?",
            (goal["repo_id"],),
        ).fetchone()
        wt = conn.execute(
            "SELECT canonical_path, managed FROM supervisor_worktrees WHERE id = ?",
            (goal["worktree_id"],),
        ).fetchone()
    finally:
        conn.close()
    if repo is None or wt is None:
        raise _service_error(
            HTTPStatus.NOT_FOUND,
            "目标的仓库或 worktree 已不存在，无法继续执行",
            code="goal_scope_missing",
        )
    return str(repo["canonical_path"]), str(wt["canonical_path"]), bool(wt["managed"])


# ---------------------------------------------------------------------------
# Executor preflight (saved 测试 result only; never a live check here)
# ---------------------------------------------------------------------------

EXECUTOR_CHECK_REASON = "执行者上次测试没通过：{message}。请先到 执行者 页面点「测试」，通过后再开始。"


def _goal_roles(settings: Any, role_overrides: dict[str, Any]) -> dict[str, Any]:
    """Roles of this goal: the server defaults with the operator overrides applied.

    Same merge rule `ags.queue_task` uses, so what we check here is what runs.
    """
    roles = ags.load_roles(settings)
    for role_name, spec in (role_overrides or {}).items():
        base = roles.get(role_name)
        if base is None:
            continue
        if isinstance(spec, str):
            exec_name = spec.strip()
            model = None
        elif isinstance(spec, dict):
            exec_name = str(spec.get("executor") or base.executor).strip()
            model = spec.get("model", base.model if exec_name.lower() == base.executor.lower() else None)
        else:
            continue
        if not exec_name:
            continue
        roles[role_name] = ags.RoleConfig(
            name=role_name,
            executor=exec_name,
            model=model,
            tools=list(base.tools),
            location=base.location,
        )
    return roles


def _pool_first_pick_is_pi(settings: Any, role: Any) -> bool:
    """True when the pool would hand this role to Pi first."""
    try:
        from conveyor.agents.agent_supervisor_pool import PoolExecutor

        candidates = PoolExecutor(settings).candidates(role)
    except Exception:
        log.debug("pool first pick lookup failed", exc_info=True)
        return False
    return bool(candidates) and str(candidates[0].get("id") or "") == "pi"


def _goal_uses_pi(settings: Any, role_overrides: dict[str, Any]) -> bool:
    try:
        roles = _goal_roles(settings, role_overrides)
    except Exception:
        log.debug("goal role lookup failed", exc_info=True)
        return False
    for role in roles.values():
        name = str(getattr(role, "executor", "") or "").strip().lower()
        if name == "pi":
            return True
        if name == "pool" and _pool_first_pick_is_pi(settings, role):
            return True
    return False


def _require_executor_check(settings: Any, role_overrides: dict[str, Any]) -> None:
    """Refuse to start a goal whose Pi executor last failed its 测试.

    Only the SAVED result is read: a live check would block the owner's click
    for up to a minute. No saved result means nothing is known yet → allow.
    """
    from conveyor.agents import workers as workers_mod

    try:
        state = workers_mod.load_workers_state(settings)
    except Exception:
        log.debug("workers state lookup failed", exc_info=True)
        return
    last = (state.get("last_check") or {}).get("pi")
    if not isinstance(last, dict) or last.get("ok") is not False:
        return
    if not _goal_uses_pi(settings, role_overrides):
        return
    raise _service_error(
        HTTPStatus.CONFLICT,
        EXECUTOR_CHECK_REASON.format(
            message=str(last.get("message") or "").strip().rstrip("。")
        ),
        code="executor_check_failed",
    )


# ---------------------------------------------------------------------------
# Public API: create / list / get / stop / reply
# ---------------------------------------------------------------------------

def create_goal(server: Any, settings: Any, body: dict[str, Any]) -> dict[str, Any]:
    """Create a `running` goal. The first iteration/task is dispatched by `advance_goals`."""
    svc.require_enabled(settings)
    if not isinstance(body, dict):
        raise _service_error(HTTPStatus.BAD_REQUEST, "request body must be an object", code="invalid_body")

    outcome = _clean_outcome(body.get("outcome"))
    title = _clean_title(body.get("title"), outcome)
    duration_minutes = _clamp_duration_minutes(body.get("duration_minutes"))
    mode = _clean_mode(body.get("mode"))
    if duration_minutes is not None:
        max_iterations = MAX_TIMEBOXED_ITERATIONS
        deadline_at: str | None = _format_utc(store._now() + timedelta(minutes=duration_minutes))
    else:
        max_iterations = _clamp_max_iterations(body.get("max_iterations"))
        deadline_at = None
    role_overrides = svc._sanitize_role_overrides(body.get("role_overrides")) or {}
    raw_origin = body.get("origin_session_id")
    origin_session_id: str | None = None
    if raw_origin is not None:
        if not isinstance(raw_origin, str):
            raise _service_error(HTTPStatus.BAD_REQUEST, "origin_session_id must be a string", code="invalid_origin_session_id")
        cleaned_origin = raw_origin.strip()
        if cleaned_origin:
            if len(cleaned_origin) > 256 or any(ch in cleaned_origin for ch in ("\x00", "\r", "\n")):
                raise _service_error(HTTPStatus.BAD_REQUEST, "origin_session_id is invalid", code="invalid_origin_session_id")
            origin_session_id = cleaned_origin

    repo, wt = svc._resolve_repo_and_worktree(
        settings,
        repo_id=body.get("repo_id"),
        worktree_id=body.get("worktree_id"),
        legacy_repo_path=body.get("repo_path"),
        legacy_worktree_path=body.get("worktree_path"),
    )
    if wt["is_main"] or not wt["managed"]:
        raise _service_error(
            HTTPStatus.CONFLICT,
            "目标只能在托管的 git worktree 里执行；主工作区和外部 worktree 是只读的",
            code="unmanaged_worktree",
        )
    ok_wt, reason_wt = ags.validate_worktree(settings, repo["path"], wt["path"])
    if not ok_wt:
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"worktree 校验失败: {reason_wt}",
            code="invalid_worktree",
        )
    _require_executor_check(settings, role_overrides)

    goal_id = f"{GOAL_ID_PREFIX}{os.urandom(8).hex()}"
    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO supervisor_goals
               (id, repo_id, worktree_id, title, outcome, max_iterations,
                role_overrides_json, state, created_at, updated_at,
                question, summary, stop_reason, last_next_prompt,
                deadline_at, mode, resume_at, consecutive_failures, origin_session_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', '', ?, ?, NULL, 0, ?)""",
            (
                goal_id,
                str(repo["id"]),
                str(wt["id"]),
                title,
                outcome,
                max_iterations,
                json.dumps(role_overrides, ensure_ascii=False),
                GOAL_RUNNING,
                now,
                now,
                deadline_at,
                mode,
                origin_session_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    goal = _enrich_goal_dict(store._get_goal_row(settings, goal_id), [])
    goal["usage"] = _goal_usage(settings, [])
    goal["iterations"] = []
    goal["iterations_used"] = 0
    svc.ensure_server_worker(server, settings, wake=True)
    return goal


def list_goals(settings: Any) -> list[dict[str, Any]]:
    svc.require_enabled(settings)
    conn = _connect(settings)
    try:
        rows = conn.execute(
            "SELECT * FROM supervisor_goals ORDER BY created_at DESC, id DESC"
        ).fetchall()
        raw_entries: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for row in rows:
            raw_goal = _goal_row_to_dict(row)
            iters = store._iterations(settings, raw_goal["id"], conn=conn)
            raw_entries.append((raw_goal, iters))
    finally:
        conn.close()
    all_task_ids = list(dict.fromkeys(
        str(it.get("task_id") or "")
        for _raw_goal, iters in raw_entries
        for it in iters
        if it.get("task_id")
    ))
    usage_by_task: dict[str, dict[str, int]] = {}
    # SQLite builds may cap bind variables at 999.
    for offset in range(0, len(all_task_ids), 400):
        batch = all_task_ids[offset:offset + 400]
        usage_by_task.update(ags.tasks_usage(settings, batch))
    goals: list[dict[str, Any]] = []
    for raw_goal, iters in raw_entries:
        goal = _enrich_goal_dict(raw_goal, iters, settings=settings)
        goal["usage"] = _goal_usage(settings, iters, usage_by_task=usage_by_task)
        goal["iterations_used"] = len(iters)
        goals.append(goal)
    return goals


def get_goal(settings: Any, goal_id: str) -> dict[str, Any]:
    svc.require_enabled(settings)
    raw_goal = store._get_goal_row(settings, goal_id)
    iterations = store._iterations(settings, raw_goal["id"])
    states = ags.task_states(
        settings,
        [item["task_id"] for item in iterations if item["task_id"]],
    )
    for item in iterations:
        task_id = item["task_id"]
        if not task_id:
            item["task_state"] = ""
            continue
        item["task_state"] = states.get(task_id, "missing")
    goal = _enrich_goal_dict(raw_goal, iterations, settings=settings)
    goal["usage"] = _goal_usage(settings, iterations)
    goal["iterations"] = iterations
    goal["iterations_used"] = len(iterations)
    return goal


def get_goal_diff(settings: Any, goal_id: str) -> dict[str, Any]:
    """Whole-goal diff: base of the FIRST iteration task -> current worktree content.

    Because every iteration runs on the same managed worktree, diffing from the
    first task's `base_sha` shows everything the goal changed, not just the last
    iteration. 404 when the goal has not produced a task yet.
    """
    svc.require_enabled(settings)
    goal = store._get_goal_row(settings, goal_id)
    iterations = store._iterations(settings, goal["id"])
    first_task_id = next((str(it.get("task_id") or "") for it in iterations if it.get("task_id")), "")
    if not first_task_id:
        raise _service_error(
            HTTPStatus.NOT_FOUND,
            "目标还没有产生任何任务，暂无 diff 可读",
            code="goal_no_task",
        )
    task = ags.get_task(settings, first_task_id)
    if task is None:
        raise _service_error(
            HTTPStatus.NOT_FOUND,
            f"目标的首个任务不存在: {first_task_id}",
            code="goal_task_missing",
        )
    _repo_path, worktree_path, managed = _scope_paths(settings, goal)
    if not managed:
        raise _service_error(
            HTTPStatus.FORBIDDEN,
            "目标只能在托管的 git worktree 里读取 diff",
            code="unmanaged_worktree",
        )
    meta = task.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
    payload = diff_mod.build_worktree_diff(
        settings,
        worktree_path=worktree_path,
        base_sha=str(task.get("base_sha") or ""),
        fallback_base_sha=str(meta.get("queued_target_sha") or ""),
    )
    return {"goal_id": goal["id"], **payload}


def stop_goal(
    server: Any,
    settings: Any,
    goal_id: str,
    *,
    post_report: bool = True,
) -> dict[str, Any]:
    """User stops the goal: state → `stopped`, and the active task (if any) is cancelled."""
    from .reports import _on_goal_terminal
    svc.require_enabled(settings)
    goal = store._get_goal_row(settings, goal_id)
    if goal["state"] in (GOAL_STOPPED, GOAL_ACHIEVED, GOAL_FAILED, GOAL_EXHAUSTED):
        return get_goal(settings, goal_id)

    reason = "用户手动停止了目标"
    updated = _update_goal(
        settings,
        goal_id,
        state=GOAL_STOPPED,
        question="",
        stop_reason=reason,
        resume_at=None,
        updated_at=_utc_now(),
    )

    iterations = store._iterations(settings, goal_id)
    for item in reversed(iterations):
        tid = str(item.get("task_id") or "")
        if not tid:
            continue
        task = ags.get_task(settings, tid)
        if task is not None and str(task.get("state") or "") in _GOAL_ACTIVE_TASK_STATES:
            try:
                svc.cancel_scoped_task(server, settings, tid, reason=reason)
            except svc.SupervisorServiceError:
                log.warning("goal %s: cancelling task %s failed", goal_id, tid, exc_info=True)

    if post_report:
        _on_goal_terminal(settings, updated)
    _wake_goal_worker(server, settings)
    return get_goal(settings, goal_id)


def _is_reply_already_processing(goal: dict[str, Any], iterations: list[dict[str, Any]]) -> bool:
    if goal.get("state") == GOAL_RUNNING and iterations:
        last = iterations[-1]
        if str(last.get("decision_reason") or "") == "用户补充说明后继续" and not last.get("decision"):
            return True
    return False


def reply_goal(server: Any, settings: Any, goal_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Answer a `waiting_user` goal: confirm achievement, or push it forward with guidance."""
    from .prompts import _reply_prompt
    from .reports import _on_goal_terminal
    svc.require_enabled(settings)
    if not isinstance(body, dict):
        raise _service_error(HTTPStatus.BAD_REQUEST, "request body must be an object", code="invalid_body")

    pre_goal = store._get_goal_row(settings, goal_id)
    gid = pre_goal["id"]
    saw_waiting = pre_goal["state"] == GOAL_WAITING_USER

    raw_achieved = body.get("achieved")
    achieved = bool(raw_achieved) if isinstance(raw_achieved, bool) else False

    raw_message = body.get("message")
    message = ""
    if raw_message is not None:
        if not isinstance(raw_message, str):
            raise _service_error(HTTPStatus.BAD_REQUEST, "message must be a string", code="invalid_message")
        message = redact_text(raw_message).strip()

    lock = _goal_reply_lock(gid)
    if not lock.acquire(blocking=False):
        if saw_waiting:
            raise _service_error(
                HTTPStatus.CONFLICT,
                "已经在处理你的回复",
                code="goal_reply_in_progress",
            )
        lock.acquire()

    try:
        goal = store._get_goal_row(settings, gid)
        iterations = store._iterations(settings, gid)
        if goal["state"] != GOAL_WAITING_USER:
            if saw_waiting or _is_reply_already_processing(goal, iterations):
                raise _service_error(
                    HTTPStatus.CONFLICT,
                    "已经在处理你的回复",
                    code="goal_reply_in_progress",
                )
            raise _service_error(
                HTTPStatus.CONFLICT,
                "目标当前没有在等待用户回复",
                code="goal_not_waiting_user",
            )

        if achieved:
            now = _utc_now()
            conn = _connect(settings)
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """UPDATE supervisor_goals
                       SET state = ?, stop_reason = '用户确认已达成', question = '', updated_at = ?
                       WHERE id = ? AND state = ?""",
                    (GOAL_ACHIEVED, now, gid, GOAL_WAITING_USER),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    raise _service_error(
                        HTTPStatus.CONFLICT,
                        "已经在处理你的回复",
                        code="goal_reply_in_progress",
                    )
                conn.commit()
            except svc.SupervisorServiceError:
                raise
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            updated = store._get_goal_row(settings, gid)
            goal_notify.notify_goal_change(settings, updated, GOAL_ACHIEVED)
            _on_goal_terminal(settings, updated)
            _wake_goal_worker(server, settings)
            return get_goal(settings, gid)

        if not message:
            raise _service_error(
                HTTPStatus.BAD_REQUEST,
                "请用 message 描述这一轮还要改什么（或把 achieved 设为 true 确认达成）",
                code="invalid_message",
            )

        if _deadline_passed(goal):
            raise _service_error(
                HTTPStatus.CONFLICT,
                "这个目标的运行时间已经到了，不能继续跑下一轮",
                code="goal_deadline_passed",
            )

        current = iterations[-1] if iterations else None
        next_n = len(iterations) + 1
        # Documented exception: when the budget is used up the user's explicit reply
        # buys exactly ONE extra iteration; anything beyond that is refused.
        # Check budget BEFORE cancelling the waiting task so a 409 never kills it.
        if next_n > int(goal["max_iterations"]) + 1:
            raise _service_error(
                HTTPStatus.CONFLICT,
                "迭代预算已经用完（用户补充也只允许多跑一轮），请调高 max_iterations 后重试",
                code="goal_iterations_exhausted",
            )

        base_prompt = str(goal.get("last_next_prompt") or "").strip()
        prompt = _reply_prompt(goal, next_n, base_prompt, message, settings=settings)

        now = _utc_now()
        conn = _connect(settings)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """UPDATE supervisor_goals
                   SET state = ?, question = '', resume_at = NULL,
                       consecutive_failures = 0, updated_at = ?
                   WHERE id = ? AND state = ?""",
                (GOAL_RUNNING, now, gid, GOAL_WAITING_USER),
            )
            if cur.rowcount != 1:
                conn.rollback()
                raise _service_error(
                    HTTPStatus.CONFLICT,
                    "已经在处理你的回复",
                    code="goal_reply_in_progress",
                )
            conn.execute(
                """INSERT INTO supervisor_goal_iterations
                   (goal_id, n, task_id, prompt, decision, decision_reason,
                    started_at, finished_at, task_final_state, evaluating, evaluating_since)
                   VALUES (?, ?, '', ?, '', '用户补充说明后继续', ?, '', '', 0, '')""",
                (gid, next_n, prompt, now),
            )
            conn.commit()
        except svc.SupervisorServiceError:
            raise
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise _service_error(
                HTTPStatus.CONFLICT,
                "已经在处理你的回复",
                code="goal_reply_in_progress",
            ) from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        # Release the worktree lock held by a task that is itself waiting for the user.
        if current and current["task_id"]:
            task = ags.get_task(settings, current["task_id"])
            if task is not None and str(task.get("state") or "") == "waiting_user":
                try:
                    svc.cancel_scoped_task(
                        server, settings, current["task_id"], reason="用户回复目标，取消等待中的任务"
                    )
                except svc.SupervisorServiceError:
                    log.warning(
                        "goal %s: cancelling waiting task %s failed",
                        gid,
                        current["task_id"],
                        exc_info=True,
                    )

        _wake_goal_worker(server, settings)
        return get_goal(settings, gid)
    finally:
        lock.release()


def extend_goal(server: Any, settings: Any, goal_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """「再试几轮」 for an `exhausted` or `failed` goal: raise `max_iterations` by
    `rounds` (1-10), set state back to `running`, and start the next round."""
    from .prompts import _extend_prompt
    from .iterations import _start_iteration
    svc.require_enabled(settings)
    if not isinstance(body, dict):
        raise _service_error(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象", code="invalid_body")

    raw_rounds = body.get("rounds")
    if (
        isinstance(raw_rounds, bool)
        or not isinstance(raw_rounds, int)
        or raw_rounds < MIN_EXTEND_ROUNDS
        or raw_rounds > MAX_EXTEND_ROUNDS
    ):
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"再试轮数必须是 {MIN_EXTEND_ROUNDS} 到 {MAX_EXTEND_ROUNDS} 之间的整数",
            code="invalid_rounds",
        )
    rounds = int(raw_rounds)

    raw_message = body.get("message")
    message = ""
    if raw_message is not None:
        if not isinstance(raw_message, str):
            raise _service_error(
                HTTPStatus.BAD_REQUEST,
                f"补充说明必须是不超过 {MAX_EXTEND_MESSAGE_CHARS} 个字的字符串",
                code="invalid_message",
            )
        if "\x00" in raw_message:
            raise _service_error(
                HTTPStatus.BAD_REQUEST,
                "补充说明包含无效字符",
                code="invalid_message",
            )
        cleaned_message = raw_message.strip()
        if len(cleaned_message) > MAX_EXTEND_MESSAGE_CHARS or (
            not cleaned_message and len(raw_message) > MAX_EXTEND_MESSAGE_CHARS
        ):
            raise _service_error(
                HTTPStatus.BAD_REQUEST,
                f"补充说明不能超过 {MAX_EXTEND_MESSAGE_CHARS} 个字",
                code="invalid_message",
            )
        message = redact_text(cleaned_message).strip()

    goal = store._get_goal_row(settings, goal_id)
    if goal["state"] not in (GOAL_EXHAUSTED, GOAL_FAILED):
        raise _service_error(
            HTTPStatus.CONFLICT,
            "只有已用完轮数或失败的目标才能再试几轮",
            code="goal_not_extendable",
        )
    if _deadline_passed(goal):
        raise _service_error(
            HTTPStatus.CONFLICT,
            "这个目标的运行时间已经到了，无法继续再试",
            code="goal_deadline_passed",
        )

    _repo_path, wt_path, managed = _scope_paths(settings, goal)
    if not managed:
        raise _service_error(
            HTTPStatus.CONFLICT,
            "目标只能在托管的 git worktree 里继续执行",
            code="unmanaged_worktree",
        )
    if ags.has_active_task_for_worktree(settings, wt_path):
        raise _service_error(
            HTTPStatus.CONFLICT,
            "当前工作目录还有正在执行的任务，等它结束后再试",
            code="worktree_busy",
        )
    _require_executor_check(settings, goal.get("role_overrides") or {})

    iterations = store._iterations(settings, goal["id"])
    next_n = len(iterations) + 1
    new_max_iterations = int(goal["max_iterations"]) + rounds
    base_prompt = str(goal.get("last_next_prompt") or "").strip()
    prompt = _extend_prompt(goal, next_n, base_prompt, message, settings=settings)

    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO supervisor_goal_iterations
               (goal_id, n, task_id, prompt, decision, decision_reason,
                started_at, finished_at, task_final_state, evaluating, evaluating_since)
               VALUES (?, ?, '', ?, '', '', ?, '', '', 0, '')""",
            (goal["id"], next_n, prompt, now),
        )
        conn.execute(
            """UPDATE supervisor_goals
               SET state = ?, max_iterations = ?, question = '', stop_reason = '',
                   resume_at = NULL, consecutive_failures = 0, updated_at = ?
               WHERE id = ?""",
            (GOAL_RUNNING, new_max_iterations, now, goal["id"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    updated_goal = store._get_goal_row(settings, goal["id"])
    _start_iteration(server, settings, updated_goal, next_n, prompt)
    svc.ensure_server_worker(server, settings, wake=True)
    return get_goal(settings, goal["id"])
