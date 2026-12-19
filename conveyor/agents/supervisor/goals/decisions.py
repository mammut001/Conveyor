from __future__ import annotations

import json
import logging
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc
from conveyor.core.redaction import redact_text, truncate

from .constants import (
    CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT,
    CONTINUOUS_FAILURES_QUESTION,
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
    MAX_LESSON_CHARS,
    MAX_LESSON_ITEMS,
    MAX_NEXT_PROMPT_CHARS,
    MAX_SUMMARY_CHARS,
    NEEDS_VALIDATION_QUESTION,
    NO_NEXT_PROMPT_QUESTION,
)
from .evaluator import (
    _ask_evaluator,
    _completion_is_current,
    _derive_round_title,
    _normalize_decision,
    _stage_eval_fields,
    _to_thread,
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
from .quota import (
    NON_PROVIDER_EXECUTORS,
    _is_quota_failure,
    _maybe_handle_quota_failure,
)
from .reports import (
    _clip_report_detail,
    _maybe_post_progress_digest,
)
from .store import (
    _claim_iteration,
    _deadline_passed,
    _decode_json_object,
    _update_goal,
    _utc_now,
)
from . import api
from . import store

log = logging.getLogger("conveyor.supervisor_goals")

def _store_goal_lessons(settings: Any, goal: dict[str, Any], raw_lessons: Any) -> None:
    """Persist up to 3 short repository lessons when a goal ends as achieved.

    Model output derived from repository content is marked ``source="untrusted"``.
    Duplicates, cap overflows, secret rejections, and storage errors are skipped
    silently (logging a redacted warning) and never fail the goal.
    """
    if not isinstance(raw_lessons, list) or not raw_lessons:
        return
    repo_id = str(goal.get("repo_id") or "").strip()
    if not repo_id:
        return
    try:
        from conveyor.agents import agent_memory
    except Exception:
        return
    if getattr(settings, "agent_notes_enabled", None) is False:
        return
    scope = f"{agent_memory.REPO_PREFIX}{repo_id}"
    if len(raw_lessons) > MAX_LESSON_ITEMS:
        log.warning(
            "goal %s: evaluator returned %d lessons; capping to %d",
            goal.get("id"),
            len(raw_lessons),
            MAX_LESSON_ITEMS,
        )
    seen: set[str] = set()
    count = 0
    for item in raw_lessons:
        if count >= MAX_LESSON_ITEMS:
            break
        if not isinstance(item, str):
            continue
        count += 1
        text = item.strip()
        if not text:
            continue
        if len(text) > MAX_LESSON_CHARS:
            log.warning(
                "goal %s: skipping lesson over %d chars (%d chars): %s",
                goal.get("id"),
                MAX_LESSON_CHARS,
                len(text),
                truncate(redact_text(text), 120),
            )
            continue
        norm = " ".join(text.split())
        if norm in seen:
            continue
        seen.add(norm)
        try:
            agent_memory.add_note(settings, scope, text, source="untrusted")
        except agent_memory.AgentMemoryError as exc:
            log.warning(
                "goal %s: skipping lesson (%s): %s",
                goal.get("id"),
                exc.code,
                truncate(redact_text(text), 120),
            )
        except Exception as exc:
            log.warning(
                "goal %s: failed to store lesson (%s)",
                goal.get("id"),
                type(exc).__name__,
            )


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


_INFRA_ERROR_KINDS = frozenset({
    "pi_length",
    "length",
    "max_tokens",
    "executor_timeout",
    "timeout",
    "quota",
    "rate_limit",
    "executor_unavailable",
    "unavailable",
    "runtime_error",
    "lock_error",
    "unexpected_error",
    "worktree_unavailable",
    "executor_error",
    "runtime",
    "review_format",
})
_NON_INFRA_ERROR_KINDS = frozenset({
    "code_error",
    "validation_failed",
    "review_rejected",
    "worktree_mutated",
    "invalid_input",
    "invalid_config",
})
_INFRA_EXECUTION_SUBTYPES = frozenset({
    "timeout",
    "aborted",
    "missing_result",
    "malformed_result",
    "ambiguous_result",
    "stream_error",
    "parser_exception",
})
_RUNTIME_ERROR_MARKERS = (
    "unavailable",
    "timed out",
    "timeout",
    "failed to spawn",
    "rate limit",
    "quota",
    "usage limit",
    "output byte limit",
    "analysis failed:",
    "cannot resolve",
    "lock",
)
_NON_RUNTIME_SUPERVISOR_MARKERS = (
    "changed during",
    "mutated worktree",
    "discussion_snapshot",
    "unsupported location",
    "unsupported tool",
    "invalid model",
    "cannot be configured with write",
)


def _execution_is_infra_failure(execution: dict[str, Any]) -> bool:
    if not isinstance(execution, dict):
        return False
    status = str(execution.get("status") or "").strip().lower()
    if status == "timeout":
        return True
    meta = execution.get("meta")
    if not isinstance(meta, dict):
        meta = _decode_json_object(execution.get("metadata_json"))
    err_kind = str(meta.get("error_kind") or "").strip().lower()
    if err_kind in _INFRA_ERROR_KINDS:
        return True
    if err_kind in _NON_INFRA_ERROR_KINDS:
        return False
    if str(meta.get("stop_reason") or "").strip().lower() == "length":
        return True
    if str(meta.get("finished_reason") or "").strip().lower() in ("length", "max_tokens"):
        return True
    subtype = str(meta.get("subtype") or "").strip().lower()
    if status == "failed" and subtype in _INFRA_EXECUTION_SUBTYPES:
        return True
    err = str(execution.get("error") or "").strip().lower()
    if status == "failed" and err and any(tok in err for tok in _RUNTIME_ERROR_MARKERS):
        return True
    return False


def _latest_round_has_failed_validation(settings: Any, task_id: str) -> bool:
    if not task_id or settings is None or not getattr(settings, "codex_memory_root", ""):
        return False
    try:
        acc = ags.latest_acceptance(settings, task_id)
    except Exception:
        return False
    if not isinstance(acc, dict):
        return False
    checks = acc.get("executed_checks")
    if checks is None and isinstance(acc.get("executed_checks_json"), str):
        try:
            decoded = json.loads(acc["executed_checks_json"])
            checks = decoded if isinstance(decoded, list) else []
        except Exception:
            checks = []
    if isinstance(checks, list) and any(isinstance(c, dict) and not c.get("passed") for c in checks):
        return True
    return False


def _is_infrastructure_failure(
    settings: Any,
    task: dict[str, Any],
    executions: list[dict[str, Any]] | None = None,
) -> bool:
    """Classify from structured task/execution fields whether a failed round was
    caused by the executor/runtime (not the code). Never matches Chinese text."""
    if not isinstance(task, dict):
        return False
    state = str(task.get("state") or "").strip().lower()
    if state not in ("failed", "blocked"):
        return False

    meta = task.get("metadata")
    if not isinstance(meta, dict):
        meta = _decode_json_object(task.get("metadata_json"))
    error_kind = str(meta.get("error_kind") or "").strip().lower()
    if error_kind in _NON_INFRA_ERROR_KINDS:
        return False
    if error_kind in _INFRA_ERROR_KINDS:
        return True

    if _is_quota_failure(settings, task):
        return True

    stage = str(task.get("stage") or "").strip().lower()
    if stage == "unexpected_error":
        return True

    task_id = str(task.get("id") or "").strip()
    if executions is None:
        if task_id and settings is not None and getattr(settings, "codex_memory_root", ""):
            try:
                executions = ags.list_executions(settings, task_id=task_id, limit=20)
            except Exception:
                executions = []
        else:
            executions = []

    provider_execs = [
        ex for ex in executions
        if isinstance(ex, dict) and str(ex.get("executor") or "").strip().lower() not in NON_PROVIDER_EXECUTORS
    ]
    latest_provider_infra = bool(provider_execs) and _execution_is_infra_failure(provider_execs[0])

    if stage == "repair_limit_exceeded":
        if _latest_round_has_failed_validation(settings, task_id):
            return False
        return latest_provider_infra

    if latest_provider_infra:
        return True

    task_error = str(task.get("error") or "").strip().lower()
    if stage == "supervisor_error":
        if any(tok in task_error for tok in _NON_RUNTIME_SUPERVISOR_MARKERS):
            return False
        return any(tok in task_error for tok in _RUNTIME_ERROR_MARKERS) or "worktree" in task_error

    if stage in ("analysis", "implementation"):
        return any(tok in task_error for tok in _RUNTIME_ERROR_MARKERS)

    return False


def _last_failure_reason(
    settings: Any,
    task: dict[str, Any],
    decision: dict[str, Any],
) -> str:
    reason = str(decision.get("reason") or "").strip()
    if reason:
        return reason
    summary = str(decision.get("summary") or "").strip()
    if summary and not (summary.startswith("第 ") and "任务状态：" in summary):
        return summary
    task_id = str(task.get("id") or "").strip()
    if task_id and settings is not None and getattr(settings, "codex_memory_root", ""):
        try:
            acc = ags.latest_acceptance(settings, task_id)
        except Exception:
            acc = None
        if isinstance(acc, dict):
            issues = acc.get("issues")
            if isinstance(issues, list):
                joined = "；".join(str(i).strip() for i in issues if str(i or "").strip())
                if joined:
                    return joined
    err = str(task.get("error") or "").strip()
    if err:
        return err
    return ""


def _continuous_failures_question(
    settings: Any,
    task: dict[str, Any],
    decision: dict[str, Any],
) -> str:
    detail = _clip_report_detail(_last_failure_reason(settings, task, decision), 200)
    if detail:
        return f"最近 {CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT} 轮都没通过检查：{detail}"
    return CONTINUOUS_FAILURES_QUESTION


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


def _apply_evaluation_decision(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    iteration: dict[str, Any],
    iterations: list[dict[str, Any]],
    task: dict[str, Any],
    decision: dict[str, Any],
) -> None:
    goal_id = str(goal["id"])
    n = int(iteration["n"])
    task_id = str(iteration["task_id"])
    state = str(task.get("state") or "")
    stage = str(task.get("stage") or "")

    # The operator may have stopped / resolved the goal while we were evaluating.
    fresh_goal = store._get_goal_row(settings, goal_id)
    if str(fresh_goal.get("state") or "") != GOAL_RUNNING:
        store._record_decision(
            settings, goal_id, n,
            decision="", reason="评估期间目标状态已变化，本轮结论已丢弃", task_state=state,
        )
        return

    # Re-read the task: it may have been cancelled while the evaluator was running.
    fresh = ags.get_task(settings, task_id) or {}
    fresh_state = str(fresh.get("state") or "") or state
    fresh_stage = str(fresh.get("stage") or "") or stage
    state, stage = fresh_state, fresh_stage

    is_continuous = str(fresh_goal.get("mode") or GOAL_MODE_OUTCOME) == GOAL_MODE_CONTINUOUS
    summary = decision.get("summary") or f"第 {n} 轮已结束，任务状态：{state}。"

    # ---- hard rules enforced in code, never trusted from the model -------
    if state == "cancelled":
        # No evaluator decision is recorded: the round never produced a result.
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings, goal_id, n,
            decision="", reason="本轮任务已被取消，未产生评估结论", task_state=state,
        )
        _finish_goal(
            settings, goal, GOAL_STOPPED,
            summary=summary,
            stop_reason="本轮任务被取消，目标已停止",
        )
        return

    if state == "waiting_user":
        if _deadline_passed(fresh_goal):
            _stage_eval_fields(settings, goal_id, summary=summary)
            store._record_decision(
                settings, goal_id, n,
                decision=DECISION_CONTINUE, reason="已到截止时间", task_state=state, passed=False,
            )
            _finish_deadline(settings, fresh_goal, store._iterations(settings, goal_id))
            return
        if stage == "needs_validation":
            question = NEEDS_VALIDATION_QUESTION
        else:
            question = decision["question"] or (
                f"第 {n} 轮的任务在等待用户处理（阶段：{stage or 'waiting_user'}）。"
                "请检查结果后告诉我是否达成，或者还要改什么。"
            )
        _stage_eval_fields(settings, goal_id, summary=summary, question=question)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason=question, task_state=state,
        )
        _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        return

    if not decision["decision"]:
        if _deadline_passed(fresh_goal):
            _stage_eval_fields(settings, goal_id, summary=summary)
            store._record_decision(
                settings, goal_id, n,
                decision=DECISION_CONTINUE, reason="已到截止时间", task_state=state, passed=False,
            )
            _finish_deadline(settings, fresh_goal, store._iterations(settings, goal_id))
            return
        # Parse failure / chat unavailable / unusable decision payload.
        # Mark as unparseable for streak logic, but ask user if it's an outcome goal.
        decision = _normalize_decision({"decision": DECISION_ASK_USER, "reason": "evaluator_unparseable"})
        question = EVALUATOR_UNAVAILABLE_QUESTION
        _stage_eval_fields(settings, goal_id, summary=summary, question=question)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason="评估器无法给出可用的判断", task_state=state,
        )
        if not is_continuous:
            _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        else:
            # For continuous goals, continue despite unparseable evaluator.
            # Infra failure, not counted in failure streak.
            _advance_to_next_iteration_or_stop(server, settings, fresh_goal, next_n=n + 1, summary=summary,
                                               next_prompt="评估器解析失败，自动重试。", iterations=store._iterations(settings, goal_id),
                                               round_passed=False)
        return

    if decision["decision"] == DECISION_ACHIEVED and state != "completed":
        # Downgrade: only a genuinely completed task may count as achieved.
        downgrade_reason = decision["reason"] or (
            f"模型判断已达成，但本轮任务状态是 {state}（不是 completed），已降级处理。"
        )
        decision = dict(decision)
        decision["decision"] = DECISION_CONTINUE
        decision["reason"] = downgrade_reason

    if decision["decision"] == DECISION_ACHIEVED and not _completion_is_current(settings, task_id):
        decision = dict(decision)
        decision["decision"] = DECISION_CONTINUE
        decision["reason"] = _STALE_ACCEPTANCE_REASON
        decision["summary"] = _STALE_ACCEPTANCE_REASON
        decision["next_prompt"] = _STALE_ACCEPTANCE_NEXT
        summary = _STALE_ACCEPTANCE_REASON

    round_passed = state == "completed" and decision["decision"] in (DECISION_ACHIEVED, DECISION_CONTINUE)
    round_title = _derive_round_title(decision, iteration, fresh or task, n) if round_passed else ""

    infra_failure = False
    if not round_passed and state in ("failed", "blocked"):
        infra_failure = _is_infrastructure_failure(settings, fresh or task) or "evaluator_unparseable" in decision["reason"]

    if round_passed:
        consec_failures = 0
    elif infra_failure:
        consec_failures = int(fresh_goal.get("consecutive_failures") or 0)
    elif state in ("failed", "blocked") or (state != "completed" and decision["decision"] != DECISION_ASK_USER):
        consec_failures = int(fresh_goal.get("consecutive_failures") or 0) + 1
    else:
        consec_failures = int(fresh_goal.get("consecutive_failures") or 0)
    _update_goal(settings, goal_id, consecutive_failures=consec_failures, updated_at=_utc_now())

    if decision["decision"] == DECISION_ACHIEVED and not is_continuous:
        reason = decision["reason"] or "评估器判断目标已达成"
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ACHIEVED, reason=reason, task_state=state,
            passed=True, round_title=round_title,
        )
        # Recheck the snapshot after persisting the decision as well.  A crash
        # or concurrent edit in this window uses the same recovery path.
        recorded = dict(iteration, decision=DECISION_ACHIEVED, decision_reason=reason,
                        task_final_state=state)
        _reapply_decision(server, settings, goal, recorded, iterations)
        if store._get_goal_row(settings, goal_id)["state"] == GOAL_ACHIEVED:
            _store_goal_lessons(settings, goal, decision.get("lessons"))
        return

    if _deadline_passed(fresh_goal):
        stored_decision = (
            DECISION_ACHIEVED if (decision["decision"] == DECISION_ACHIEVED and is_continuous) else DECISION_CONTINUE
        )
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings,
            goal_id,
            n,
            decision=stored_decision,
            reason=decision["reason"] or "已到截止时间",
            task_state=state,
            passed=round_passed,
            round_title=round_title,
        )
        if round_passed and is_continuous:
            _store_goal_lessons(settings, goal, decision.get("lessons"))
        _finish_deadline(settings, fresh_goal, store._iterations(settings, goal_id))
        return

    if is_continuous and not round_passed and consec_failures >= CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT and decision["decision"] != DECISION_ASK_USER:
        next_suggestion = decision["next_prompt"].strip()
        streak_question = _continuous_failures_question(settings, fresh or task, decision)
        _stage_eval_fields(
            settings,
            goal_id,
            summary=summary,
            question=streak_question,
            last_next_prompt=next_suggestion if next_suggestion else None,
        )
        store._record_decision(
            settings,
            goal_id,
            n,
            decision=DECISION_ASK_USER,
            reason=f"连续 {consec_failures} 轮未通过检查，暂停等待用户指导",
            task_state=state,
            passed=False,
        )
        _finish_goal(
            settings,
            goal,
            GOAL_WAITING_USER,
            summary=summary,
            question=streak_question,
        )
        return

    if decision["decision"] == DECISION_GIVE_UP:
        reason = decision["reason"] or "评估器判断目标无法达成"
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_GIVE_UP, reason=reason, task_state=state, passed=False,
        )
        if decision["next_prompt"].strip() and len(decision["next_prompt"].strip()) <= MAX_NEXT_PROMPT_CHARS:
            _update_goal(settings, goal_id, last_next_prompt=decision["next_prompt"].strip())
        _finish_goal(
            settings, goal, GOAL_FAILED,
            summary=summary,
            stop_reason=reason,
        )
        return

    if decision["decision"] == DECISION_ASK_USER:
        question = decision["question"] or (
            "评估器需要你确认这一轮的结果，请检查后告诉我是否达成或还要改什么。"
        )
        next_suggestion = decision["next_prompt"].strip()
        _stage_eval_fields(
            settings,
            goal_id,
            summary=summary,
            question=question,
            last_next_prompt=next_suggestion if next_suggestion else None,
        )
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason=decision["reason"] or question,
            task_state=state, passed=round_passed, round_title=round_title,
        )
        # Keep the evaluator's suggestion so an operator reply can build on it.
        if next_suggestion:
            _update_goal(settings, goal_id, last_next_prompt=next_suggestion)
        _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        return

    # decision == continue (or achieved in continuous mode: keep improving!)
    used = len(iterations)
    max_iterations = int(fresh_goal["max_iterations"])
    next_prompt = decision["next_prompt"].strip()
    if len(next_prompt) > MAX_NEXT_PROMPT_CHARS:
        next_prompt = ""
    if infra_failure and not next_prompt:
        next_prompt = "上一轮因为执行器或运行环境异常未能完成，请重试并继续完成上一轮的工作。"

    if not (is_continuous and round_passed) and used < max_iterations and not _deadline_passed(fresh_goal) and not next_prompt:
        _stage_eval_fields(settings, goal_id, summary=summary, question=NO_NEXT_PROMPT_QUESTION)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason="continue 缺少可用的 next_prompt",
            task_state=state, passed=round_passed, round_title=round_title,
        )
        _finish_goal(
            settings, goal, GOAL_WAITING_USER,
            summary=summary,
            question=NO_NEXT_PROMPT_QUESTION,
        )
        return

    stored_decision = (
        DECISION_ACHIEVED if (decision["decision"] == DECISION_ACHIEVED and is_continuous) else DECISION_CONTINUE
    )
    _stage_eval_fields(
        settings,
        goal_id,
        summary=summary,
        last_next_prompt=next_prompt if (used < max_iterations and next_prompt) else None,
    )
    store._record_decision(
        settings, goal_id, n,
        decision=stored_decision,
        reason=decision["reason"] or ("本轮改进已通过检查，继续下一轮改进" if round_passed and is_continuous else ""),
        task_state=state,
        passed=round_passed,
        round_title=round_title,
    )
    if round_passed and is_continuous:
        _store_goal_lessons(settings, goal, decision.get("lessons"))

    updated_iterations = store._iterations(settings, goal_id)
    _advance_to_next_iteration_or_stop(
        server,
        settings,
        fresh_goal,
        next_n=n + 1,
        summary=summary,
        next_prompt=next_prompt,
        iterations=updated_iterations,
        round_passed=round_passed,
    )


async def _evaluate_iteration(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    iteration: dict[str, Any],
    iterations: list[dict[str, Any]],
    task: dict[str, Any],
) -> None:
    goal_id = goal["id"]
    n = int(iteration["n"])
    task_id = str(iteration["task_id"])

    claimed = await _to_thread(_claim_iteration, settings, goal_id, n)
    if not claimed:
        return  # another tick owns it, or it was already evaluated

    handled_quota = await _to_thread(
        _maybe_handle_quota_failure, server, settings, goal, iteration, iterations, task
    )
    if handled_quota:
        return

    try:
        repo_path, wt_path, _managed = await _to_thread(api._scope_paths, settings, goal)
    except svc.SupervisorServiceError as exc:
        await _to_thread(_fail_goal, settings, goal, str(exc.message))
        return

    decision = await _ask_evaluator(
        settings,
        goal,
        iterations,
        worktree_path=wt_path,
        repo_path=repo_path,
        task_id=task_id,
    )

    # Retry logic
    retry_count = 0
    while not decision.get("decision") and retry_count < 2:
        retry_count += 1
        raw_output = decision.get("_raw_output") or ""
        retry_message = (
            "Your previous reply could not be parsed as the required JSON decision. "
            "Reply with ONLY the JSON object with keys decision, reason, next_prompt, question, summary "
            "(decision is one of achieved, continue, give_up, ask_user). "
            f"Previous reply: {truncate(raw_output, 2000)}"
        )
        decision = await _ask_evaluator(
            settings,
            goal,
            iterations,
            worktree_path=wt_path,
            repo_path=repo_path,
            task_id=task_id,
            retry_message=retry_message,
        )

    # Fallback for continuous goals
    is_continuous = str(goal.get("mode") or GOAL_MODE_OUTCOME) == GOAL_MODE_CONTINUOUS
    if not decision.get("decision") and is_continuous:
        state = str(task.get("state") or "")
        passed = state == "completed" and _completion_is_current(settings, task_id)
        
        reason = "evaluator_unparseable: 评估器没给出可用判断，按验收通过继续下一轮" if passed else "evaluator_unparseable: 评估器没给出可用判断，按失败轮次继续"
        decision = _normalize_decision({
            "decision": DECISION_CONTINUE,
            "reason": reason,
            "summary": f"评估器无响应，按自动逻辑处理，状态：{state}",
            "next_prompt": "上一轮评估器无法解析，根据自动兜底策略进入下一轮。"
        })
        # Add metadata for failure classification
        # Need to record this somewhere so _is_infrastructure_failure sees it.
        # I will use the reason or a special flag if I could, but I can only pass decision dict.
        # Maybe I can add it to the reason and parse it in _is_infrastructure_failure?

    await _to_thread(
        _apply_evaluation_decision,
        server,
        settings,
        goal,
        iteration,
        iterations,
        task,
        decision,
    )
