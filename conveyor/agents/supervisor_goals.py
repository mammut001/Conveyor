"""supervisor_goals.py — 目标驱动的闭环（goal-driven loop）for the Agent Supervisor.

A *goal* sits above supervisor tasks: the user describes the outcome they want,
and the goal loop keeps running task after task on the same managed worktree
until the outcome is reached, the iteration budget runs out, the user stops it,
or a decision is needed from the user.

Design contract (see docs/agent-supervisor.md 「目标闭环（goals）」):
- Goals and their iterations live in their own SQLite tables in a sibling DB
  file under the same supervisor state root (`supervisor_goals.sqlite3`),
  following the `agent_supervisor._connect` / schema-init pattern.
- Every task is created and dispatched through the existing service functions
  (`supervisor_service.create_scoped_task` / `dispatch_scoped_task`), so all
  scope, role-override and worktree-lock validation is reused, never bypassed.
- The evaluator (coordinator chat model) only *proposes* a decision; the hard
  rules in this module are enforced in code and never trusted from the model.
- When a goal reaches `waiting_user` / `achieved` / `exhausted` / `failed` the owner is
  told on the channels Conveyor already has (`goal_notify.notify_goal_change`,
  non-blocking and deduplicated per transition). `stopped` is silent: the owner
  stopped the goal themselves.
- The owner answers from the phone: `/goals`, `/goal_reply`, `/goal_done` and
  `/goal_stop` (`handlers/goal_commands.py`) resolve a short goal id
  (`short_goal_id` / `resolve_goal_id`) and call `reply_goal` / `stop_goal` with
  **no** server handle, so those two wake the goal loop through the module-level
  wake hook `SupervisorWorkerManager` registers when it starts.
- All user-facing strings (question, summary, errors) are Simplified Chinese.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
import math
from pathlib import Path
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import agent_supervisor_pool as worker_pool
from conveyor.agents import supervisor_diff as diff_mod
from conveyor.agents import supervisor_service as svc
from conveyor.agents import workers
from conveyor.agents import worker_usage
from conveyor.agents.goal_notify import NOTIFY_STATES as GOAL_NOTIFY_STATES
from conveyor.agents.goal_notify import goal_status_label, notify_goal_change, notify_goal_digest
from conveyor.core.redaction import redact_text, truncate

log = logging.getLogger("conveyor.supervisor_goals")

from conveyor.agents.supervisor.goals.api import (
    EXECUTOR_CHECK_REASON,
    _compute_remaining_seconds,
    _enrich_goal_dict,
    _goal_roles,
    _goal_usage,
    _goal_uses_pi,
    _is_reply_already_processing,
    _pool_first_pick_is_pi,
    _require_executor_check,
    _scope_paths,
    create_goal,
    extend_goal,
    get_goal,
    get_goal_diff,
    list_goals,
    reply_goal,
    stop_goal,
)
from conveyor.agents.supervisor.goals.constants import (
    CHECK_SCRIPT_PROMPT_NOTE,
    CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT,
    CONTINUOUS_FAILURES_QUESTION,
    DECISIONS,
    DECISION_ACHIEVED,
    DECISION_ASK_USER,
    DECISION_CONTINUE,
    DECISION_GIVE_UP,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_QUOTA_PAUSE_MINUTES,
    DIGEST_EVERY_ROUNDS,
    DIGEST_INTERVAL_SECONDS,
    DIGEST_RECENT_TITLES,
    EVALUATOR_UNAVAILABLE_QUESTION,
    EVAL_STALE_SECONDS,
    FIRST_ITERATION_NOTE,
    GOAL_ACHIEVED,
    GOAL_EXHAUSTED,
    GOAL_FAILED,
    GOAL_ID_PREFIX,
    GOAL_MODES,
    GOAL_MODE_CONTINUOUS,
    GOAL_MODE_OUTCOME,
    GOAL_RUNNING,
    GOAL_STATES,
    GOAL_STOPPED,
    GOAL_TERMINAL_STATES,
    GOAL_WAITING_QUOTA,
    GOAL_WAITING_USER,
    LATE_ROUND_FRACTION,
    LATE_ROUND_MARKER,
    MAX_DURATION_MINUTES,
    MAX_EVAL_EXCERPT_CHARS,
    MAX_EVAL_ITERATIONS,
    MAX_EXTEND_MESSAGE_CHARS,
    MAX_EXTEND_ROUNDS,
    MAX_FINISH_REPORT_BULLETS,
    MAX_LESSON_CHARS,
    MAX_LESSON_ITEMS,
    MAX_MAX_ITERATIONS,
    MAX_NEXT_PROMPT_CHARS,
    MAX_OUTCOME_CHARS,
    MAX_PASSED_ROUND_TITLES_IN_PROMPT,
    MAX_QUESTION_CHARS,
    MAX_REASON_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_TIMEBOXED_ITERATIONS,
    MAX_TITLE_CHARS,
    MIN_DURATION_MINUTES,
    MIN_EXTEND_ROUNDS,
    MIN_MAX_ITERATIONS,
    NEEDS_VALIDATION_QUESTION,
    NO_NEXT_PROMPT_QUESTION,
    QUOTA_EXCEEDED_DEADLINE_SUMMARY,
    SHORT_ID_CHARS,
    STOP_REASON_DEADLINE,
    STOP_REASON_QUOTA,
    TITLE_ELLIPSIS,
)
from conveyor.agents.supervisor.goals.evaluator import (
    _ask_evaluator,
    _completion_is_current,
    _derive_round_title,
    _normalize_decision,
    _parse_decision,
    _prepare_evaluator_call,
    _stage_eval_fields,
    _strip_code_fences,
    _to_thread,
)
from conveyor.agents.supervisor.goals.inputs import (
    _clamp_duration_minutes,
    _clamp_max_iterations,
    _clean_mode,
    _clean_outcome,
    _clean_title,
    _display_title,
    _title_from_outcome,
)
from conveyor.agents.supervisor.goals.iterations import (
    _adopt_orphan_task,
    _cancel_task_for_stopped_goal,
    _goal_is_running,
    _redispatch_iteration_task,
    _start_iteration,
)
from conveyor.agents.supervisor.goals.lifecycle import (
    GOAL_NOTIFY_STATES,
    _fail_goal,
    _finish_deadline,
    _finish_goal,
    _late_round_note,
    _min_round_start_seconds,
    _running_goals,
    _waiting_quota_goals,
    _zh_minutes,
)
from conveyor.agents.supervisor.goals.prompts import (
    _append_check_script_note,
    _bounded,
    _build_eval_prompt,
    _continuation_prompt,
    _continuous_next_prompt,
    _extend_prompt,
    _first_iteration_prompt,
    _reply_prompt,
    _repo_uses_check_script,
    _task_evidence_excerpt,
)
from conveyor.agents.supervisor.goals.quota import (
    NON_PROVIDER_EXECUTORS,
    _earliest_quota_reset,
    _format_relative_resume_zh,
    _has_cooling_or_over_threshold_worker,
    _is_quota_failure,
    _load_workers_state_for_clock,
    _maybe_handle_quota_failure,
    _resume_due_waiting_quota,
    _resume_waiting_quota_goal,
    _task_failure_texts,
)
from conveyor.agents.supervisor.goals.reports import (
    INTEGRITY_STATES,
    MAX_INTEGRITY_LINES,
    _CHECK_SCRIPT_STATUS_LINES,
    _GOAL_REPORTS_SCHEMA_SQL,
    _INTEGRITY_CACHE,
    _INTEGRITY_CACHE_MAX,
    _INTEGRITY_CATEGORY_NAMES,
    _INTEGRITY_CONFIG_NAMES,
    _INTEGRITY_LINE_CHARS,
    _INTEGRITY_TEST_SUFFIXES,
    _build_finish_report_bundle,
    _claim_finish_report,
    _claim_progress_digest,
    _clip_report_detail,
    _default_report_session_id,
    _digest_usage_line,
    _format_digest_remaining_zh,
    _format_elapsed_zh,
    _format_zh_hm,
    _goal_integrity_warnings,
    _integrity_category,
    _integrity_prompt_lines,
    _integrity_report_lines,
    _is_check_script_entry,
    _last_round_check_script_passed,
    _last_round_check_script_status,
    _maybe_post_progress_digest,
    _on_goal_terminal,
    _positive_int,
    _record_finish_report_card,
    _report_target_session_id,
    _resolve_repo_name,
    _resolve_report_iterations,
    _resolve_report_scope,
    _task_check_script_passed,
    build_finish_report_text,
    build_progress_digest_text,
    goal_status_label,
    integrity_warnings,
    notify_goal_digest,
    post_finish_report,
)
from conveyor.agents.supervisor.goals.store import (
    _GOALS_SCHEMA_SQL,
    _GOAL_ACTIVE_TASK_STATES,
    _GOAL_INFLIGHT_STATES,
    _GOAL_SCHEMA_MIGRATIONS,
    _INITIALIZED_DBS,
    _REPLY_LOCKS,
    _REPLY_LOCKS_GUARD,
    _SCHEMA_INIT_LOCK,
    _claim_iteration,
    _clear_iteration_for_retry,
    _clear_iteration_task,
    _connect,
    _db_path,
    _deadline_passed,
    _decode_json_object,
    _ensure_iteration,
    _format_utc,
    _get_goal_row,
    _goal_reply_lock,
    _goal_row_to_dict,
    _iteration_completed,
    _iteration_ran,
    _iteration_row_to_dict,
    _iterations,
    _migrate_schema,
    _now,
    _parse_utc,
    _record_decision,
    _service_error,
    _set_iteration_task,
    _update_goal,
    _utc_now,
    digests_enabled,
)
from conveyor.agents.supervisor.goals.wake import (
    _WAKE_HOOKS,
    _WAKE_HOOKS_GUARD,
    _wake_goal_worker,
    resolve_goal_id,
    set_goal_wake_hook,
    short_goal_id,
    wake_goal_loop,
    wake_hooks,
)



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
    fresh_goal = _get_goal_row(settings, goal_id)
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
    _maybe_post_progress_digest(settings, _get_goal_row(settings, goal_id), iterations)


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
    goal = _get_goal_row(settings, goal_id)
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
            _record_decision(settings, goal_id, n, decision=DECISION_CONTINUE,
                             reason=_STALE_ACCEPTANCE_REASON, task_state=state)
            updated = dict(iteration, decision=DECISION_CONTINUE, decision_reason=_STALE_ACCEPTANCE_REASON)
            _reapply_decision(server, settings, _get_goal_row(settings, goal_id), updated, iterations)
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
            _record_decision(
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
    fresh_goal = _get_goal_row(settings, goal_id)
    if str(fresh_goal.get("state") or "") != GOAL_RUNNING:
        _record_decision(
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
        _record_decision(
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
            _record_decision(
                settings, goal_id, n,
                decision=DECISION_CONTINUE, reason="已到截止时间", task_state=state, passed=False,
            )
            _finish_deadline(settings, fresh_goal, _iterations(settings, goal_id))
            return
        if stage == "needs_validation":
            question = NEEDS_VALIDATION_QUESTION
        else:
            question = decision["question"] or (
                f"第 {n} 轮的任务在等待用户处理（阶段：{stage or 'waiting_user'}）。"
                "请检查结果后告诉我是否达成，或者还要改什么。"
            )
        _stage_eval_fields(settings, goal_id, summary=summary, question=question)
        _record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason=question, task_state=state,
        )
        _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        return

    if not decision["decision"]:
        if _deadline_passed(fresh_goal):
            _stage_eval_fields(settings, goal_id, summary=summary)
            _record_decision(
                settings, goal_id, n,
                decision=DECISION_CONTINUE, reason="已到截止时间", task_state=state, passed=False,
            )
            _finish_deadline(settings, fresh_goal, _iterations(settings, goal_id))
            return
        # Parse failure / chat unavailable / unusable decision payload.
        # Mark as unparseable for streak logic, but ask user if it's an outcome goal.
        decision = _normalize_decision({"decision": DECISION_ASK_USER, "reason": "evaluator_unparseable"})
        question = EVALUATOR_UNAVAILABLE_QUESTION
        _stage_eval_fields(settings, goal_id, summary=summary, question=question)
        _record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason="评估器无法给出可用的判断", task_state=state,
        )
        if not is_continuous:
            _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        else:
            # For continuous goals, continue despite unparseable evaluator.
            # Infra failure, not counted in failure streak.
            _advance_to_next_iteration_or_stop(server, settings, fresh_goal, next_n=n + 1, summary=summary,
                                               next_prompt="评估器解析失败，自动重试。", iterations=_iterations(settings, goal_id),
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
        _record_decision(
            settings, goal_id, n,
            decision=DECISION_ACHIEVED, reason=reason, task_state=state,
            passed=True, round_title=round_title,
        )
        # Recheck the snapshot after persisting the decision as well.  A crash
        # or concurrent edit in this window uses the same recovery path.
        recorded = dict(iteration, decision=DECISION_ACHIEVED, decision_reason=reason,
                        task_final_state=state)
        _reapply_decision(server, settings, goal, recorded, iterations)
        if _get_goal_row(settings, goal_id)["state"] == GOAL_ACHIEVED:
            _store_goal_lessons(settings, goal, decision.get("lessons"))
        return

    if _deadline_passed(fresh_goal):
        stored_decision = (
            DECISION_ACHIEVED if (decision["decision"] == DECISION_ACHIEVED and is_continuous) else DECISION_CONTINUE
        )
        _stage_eval_fields(settings, goal_id, summary=summary)
        _record_decision(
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
        _finish_deadline(settings, fresh_goal, _iterations(settings, goal_id))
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
        _record_decision(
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
        _record_decision(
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
        _record_decision(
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
        _record_decision(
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
    _record_decision(
        settings, goal_id, n,
        decision=stored_decision,
        reason=decision["reason"] or ("本轮改进已通过检查，继续下一轮改进" if round_passed and is_continuous else ""),
        task_state=state,
        passed=round_passed,
        round_title=round_title,
    )
    if round_passed and is_continuous:
        _store_goal_lessons(settings, goal, decision.get("lessons"))

    updated_iterations = _iterations(settings, goal_id)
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
        repo_path, wt_path, _managed = await _to_thread(_scope_paths, settings, goal)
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


def _recover_interrupted_iteration(
    server: Any, settings: Any, goal: dict[str, Any], iteration: dict[str, Any],
    iterations: list[dict[str, Any]], task: dict[str, Any],
) -> None:
    """Continue after a verified stopped writer, without replaying its task."""
    goal_id, task_id, n = str(goal["id"]), str(iteration["task_id"]), int(iteration["n"])
    if not _claim_iteration(settings, goal_id, n):
        return
    try:
        _, worktree_path, managed = _scope_paths(settings, goal)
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
    goal = await _to_thread(_get_goal_row, settings, goal_id)
    if goal["state"] != GOAL_RUNNING:
        return

    iterations = await _to_thread(_iterations, settings, goal_id)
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
