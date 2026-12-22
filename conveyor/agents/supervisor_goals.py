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
from conveyor.agents.supervisor.goals.decisions import (
    _apply_evaluation_decision,
    _evaluate_iteration,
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
from conveyor.agents.supervisor.goals.failures import (
    _INFRA_ERROR_KINDS,
    _INFRA_EXECUTION_SUBTYPES,
    _NON_INFRA_ERROR_KINDS,
    _NON_RUNTIME_SUPERVISOR_MARKERS,
    _RUNTIME_ERROR_MARKERS,
    _continuous_failures_question,
    _execution_is_infra_failure,
    _is_infrastructure_failure,
    _last_failure_reason,
    _latest_round_has_failed_validation,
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
from conveyor.agents.supervisor.goals.lessons import (
    _store_goal_lessons,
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
from conveyor.agents.supervisor.goals.loop import (
    _advance_one_goal,
    _recover_interrupted_iteration,
    advance_goals,
    recover_on_startup,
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
from conveyor.agents.supervisor.goals.transitions import (
    _STALE_ACCEPTANCE_NEXT,
    _STALE_ACCEPTANCE_REASON,
    _advance_to_next_iteration_or_stop,
    _reapply_decision,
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
