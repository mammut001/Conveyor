"""agent_supervisor.py — Generic, executor-pluggable supervisor runtime.

This is the generic core. Antigravity is just one optional executor adapter;
nothing here assumes it exists.

The runtime launches REAL CLI subprocesses (explicit argv, allowlist child
environment, process groups, kill+reap), tracks every execution durably with
process identity, and advances task state only from real execution results.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import contextvars
import ctypes
import errno
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

log = logging.getLogger("agent_supervisor")

from conveyor.agents.supervisor.runtime.child_env import (
    _MISSING_TOOLS_CACHE,
    _MISSING_TOOLS_LOCK,
    _MISSING_TOOLS_TTL_SECONDS,
    _apply_pi_child_env,
    _child_env,
    _without_git_credentials,
    missing_search_tools,
)
from conveyor.agents.supervisor.runtime.deployments import (
    _get_stage_statuses,
    create_deployment,
    get_deployment,
    list_deployments,
    update_deployment_stage,
)
from conveyor.agents.supervisor.runtime.discussion import (
    PROJECT_NOTES_HEADER,
    _require_location,
    _resolve_project_notes_snapshot,
    _resolve_task_repo_id,
    format_discussion_context,
    format_project_notes,
    validate_discussion_snapshot,
)
from conveyor.agents.supervisor.runtime.evidence import (
    _PROMPT_VALUE_FLAGS,
    _SCHEMA_VALUE_FLAGS,
    _SECRET_FLAG_RE,
    _evidence_write,
    _prompt_digest_placeholder,
    _redact_record,
    _sanitize_argv_for_evidence,
    write_evidence,
)
from conveyor.agents.supervisor.runtime.executions import (
    _ACTIVE_FLOW_TASKS,
    _LIVE,
    _LiveHandle,
    _execution_row,
    _executions_db_path,
    _register_spawned_execution,
    _update_execution,
    cancel_execution,
    list_executions,
)
from conveyor.agents.supervisor.runtime.executors import (
    AGY_READONLY_DENY_RULES,
    AntigravityExecutor,
    ChatExecutor,
    ClaudeExecutor,
    CodexExecutor,
    CommandCodeExecutor,
    NOT_INSTALLED_REASON,
    PiExecutor,
    REVIEW_VERDICT_JSON_SCHEMA,
    _CLAUDE_READ_TOOLS,
    _CLAUDE_WRITE_TOOLS,
    _NON_TRANSIENT_PROVIDER_ERRORS,
    _TRANSIENT_PROVIDER_ERRORS,
    _executable_exists,
    _is_transient_provider_error,
    build_agy_readonly_settings,
    get_executor,
)
from conveyor.agents.supervisor.runtime.leak_scan import (
    _CONVEYOR_STATIC_INTERNAL_PATHS,
    _DIFF_GIT_PATH_RE,
    _HUNK_HEADER_RE,
    _MAX_LEAK_SCAN_UNTRACKED_BYTES,
    _PATH_TOKEN_STOP_CHARS,
    _SECRET_KIND_BY_PATTERN,
    _add_path_variants,
    _collect_internal_paths,
    _collect_round_diff_text,
    _detect_secret_kind,
    _extract_path_token,
    _is_git_internal_file,
    _parse_added_diff_lines,
    _path_allowed_by_goal,
    _unquote_diff_path,
    scan_diff_for_leaks,
)
from conveyor.agents.supervisor.runtime.locks import (
    _acquire_lock_in_tx,
    _can_takeover_lock_row,
    _clear_lock_writer_if_matches,
    _clear_lock_writer_spawning,
    acquire_worktree_lock,
    has_active_task_for_worktree,
    lock_release_safe,
    record_lock_writer_pgid,
    release_worktree_lock,
)
from conveyor.agents.supervisor.runtime.models import (
    ALLOWED_ROLE_LOCATIONS,
    ALLOWED_ROLE_TOOLS,
    DEPLOYMENT_STAGES,
    ExecutionContext,
    ExecutionResult,
    Executor,
    MAX_EVIDENCE_OUTPUT_CHARS,
    MAX_REPAIR_ROUNDS_DEFAULT,
    MAX_STORED_OUTPUT_CHARS,
    PUBLIC_TRANSITION_STATES,
    RECOVERY_LIMITATIONS,
    ROLES,
    RoleConfig,
    SupervisorCancelledError,
    SupervisorLockError,
    SupervisorStateError,
    TASK_STATES,
    TERMINAL_STATES,
    WORKTREE_ROLES,
    _ACTIVE_STATES,
    _EXECUTION_CONTEXT,
    _INFLIGHT_STAGE_STATES,
    _validate_role_policy,
    current_execution_context,
    execution_context_scope,
    reason_or,
)
from conveyor.agents.supervisor.runtime.operator_checks import (
    _parse_raw_validation_output,
    load_validation_commands,
    run_operator_validations,
    validation_timeout,
)
from conveyor.agents.supervisor.runtime.process import (
    _CACHED_BOOT_ID,
    _DARWIN_LIB,
    _DARWIN_LIB_LOCK,
    _DARWIN_PROC_PIDTBSDINFO,
    _DARWIN_SZOMB,
    _DarwinProcBsdInfo,
    _DarwinTimeval,
    _boot_id,
    _darwin_lib,
    _identity_boot_mismatch,
    _inspect_pid_kernel,
    _parse_identity_parts,
    _pgid_alive,
    _process_identity,
    _reap_direct_children_in_pgid,
    _verify_process_identity,
    _writer_liveness,
    kill_process_group,
    runtime_owner_id,
)
from conveyor.agents.supervisor.runtime.reading_guide import (
    _get_python_outline,
    _git_diff,
    _git_diff_stat,
    _git_head,
    build_reading_guide,
)
from conveyor.agents.supervisor.runtime.review import (
    REVIEW_FORMAT_FAILED_REASON,
    REVIEW_FORMAT_MAX_RETRIES,
    REVIEW_INVALID_ISSUES_DEFAULT,
    ReviewEnvelopeError,
    _FENCED_JSON_RE,
    _REVIEW_CHECK_REQUIRED_KEYS,
    _REVIEW_FORMAT_REPLY_MAX_CHARS,
    _REVIEW_REQUIRED_KEYS,
    _build_review_evidence_json,
    _build_review_format_retry_prompt,
    _contains_json_object,
    _echoed_sha_is_different_commit,
    _execution_error_kind,
    _parse_json_prefix,
    _reject_json_constant,
    _strict_json_pairs,
    build_reviewer_prompt,
    parse_review_verdict,
)
from conveyor.agents.supervisor.runtime.roles import (
    AUTO_EXECUTOR_ORDER,
    _configured_implementation_executor,
    _executor_is_available,
    _field,
    _role_env,
    analysis_model,
    auto_executor_name,
    chat_model,
    enabled,
    implementation_executor_name,
    load_roles,
    load_roles_with_sources,
    max_repair_rounds,
    role_executor_sources,
    task_timeout,
)
from conveyor.agents.supervisor.runtime.snapshot import (
    MAX_HASH_FILE_BYTES,
    _HASH_CHUNK_BYTES,
    _HEX_GIT_SHA_RE,
    _HEX_SHA256_RE,
    _hash_regular_file_no_follow,
    _is_valid_git_sha,
    _is_valid_sha256_hex,
    _run_git_bytes,
    _sha256,
    _snapshot_worktree_entry,
    _validate_internal_symlink,
    target_identity,
)
from conveyor.agents.supervisor.runtime.spawn import (
    OUTPUT_BYTE_LIMIT,
    PI_RAW_STDOUT_LIMIT,
    _abort_launcher_gate,
    _abort_proc_transports,
    _build_argv_for_spawn,
    _format_output_limit_error,
    _pump_stdin,
    _read_stream_bounded,
    _record_stream_limit,
    _release_launcher_gate,
    _spawn_cli,
)
from conveyor.agents.supervisor.runtime.store import (
    SCHEMA_VERSION,
    _INITIALIZED_DBS,
    _LOCK,
    _SCHEMA_LOCK,
    _SCHEMA_MAIN,
    _SCHEMA_META_TABLE,
    _SCHEMA_MIGRATION_COLUMNS,
    _SCHEMA_STATEMENTS,
    _USAGE_RECORDING_SINCE_KEY,
    _canonical_path,
    _connect,
    _connect_ro,
    _db_cache_key,
    _db_path,
    _ensure_schema,
    _evidence_root,
    _parse_iso_ts,
    _root,
    _row_to_dict,
    _stamp_usage_recording_since,
    _time_in,
    _utc_now,
)
from conveyor.agents.supervisor.runtime.stream_parsers import (
    _AGY_ERROR_FINISH_REASONS,
    _PI_STREAM_DROP_TYPES,
    _extract_agy_error_text,
    _parse_agy_stream,
    _parse_claude_stream,
    _parse_ndjson_result,
    _parse_pi_stream,
    _pi_stdout_line_filter,
)
from conveyor.agents.supervisor.runtime.tasks import (
    MAX_CONCURRENT_FLOWS,
    _UNSET,
    claim_task,
    create_task,
    dispatch_task,
    effective_acceptance,
    get_task,
    invalidate_acceptance,
    latest_acceptance,
    list_handoffs,
    list_tasks,
    merge_metadata,
    queue_task,
    record_acceptance,
    record_handoff,
    set_task_goal,
    start_repair,
    summary,
    task_cancelled,
    transition,
)
from conveyor.agents.supervisor.runtime.usage import (
    _USAGE_KEYS,
    _normalize_usage,
    _store_execution_usage,
    _usage_for_tasks,
    _usage_recording_since,
    empty_usage,
    format_tokens,
    list_execution_usage,
    task_usage,
    tasks_usage,
    usage_summary_phrase,
    usage_total_tokens,
)
from conveyor.agents.supervisor.runtime.worktree import (
    _check_worktree_budget,
    _managed_worktree_root,
    create_worktree,
    is_git_worktree,
    managed_roots,
    registered_worktree_of,
    repo_is_git_dir,
    validate_worktree,
)



def cancel_task(settings: Any, task_id: str, reason: str = "cancelled by user") -> dict[str, Any]:
    task = get_task(settings, task_id)
    if task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    # Signal any in-memory live handles bound to this task immediately (even if still spawning).
    live_ids = [eid for eid, h in tuple(_LIVE.items()) if h.task_id == task_id]
    db_running = [
        ex["execution_id"]
        for ex in list_executions(settings, task_id=task_id)
        if ex.get("status") in ("spawning", "running")
    ]
    seen_ids: set[str] = set()
    for eid in [*live_ids, *db_running]:
        if eid not in seen_ids:
            seen_ids.add(eid)
            cancel_execution(settings, eid, reason=reason)

    cur_task = get_task(settings, task_id) or task
    if cur_task.get("state") not in TERMINAL_STATES:
        try:
            transition(settings, task_id, "cancelled", stage="cancelled", error=reason)
        except SupervisorStateError:
            pass

    wp = _canonical_path((get_task(settings, task_id) or cur_task).get("worktree_path", ""))
    if wp and lock_release_safe(settings, wp, task_id):
        release_worktree_lock(settings, wp, task_id)
    return get_task(settings, task_id) or {}


# ---------------------------------------------------------------------------
# Startup & worker reconciliation
# ---------------------------------------------------------------------------

def _owner_supervisor_alive(owner_pid: Any, owner_proc_identity: Any) -> bool | None:
    if not owner_pid or not owner_proc_identity:
        return None
    try:
        pid_i = int(owner_pid)
    except (TypeError, ValueError):
        return None
    if pid_i == os.getpid():
        # Current process: caller checks _LIVE / _ACTIVE_FLOW_TASKS separately.
        return True
    return _verify_process_identity(pid_i, str(owner_proc_identity))


def recover_on_startup(settings: Any, *, owner_alive: Any = None) -> list[dict[str, Any]]:
    """Reconcile in-flight executions and stuck non-queued tasks consistently.

    Guarantees (see ``RECOVERY_LIMITATIONS``):
    - Never restarts or kills an execution actively owned by this process or
      another verified live supervisor owner.
    - Safely terminates and reaps stale orphaned children ONLY when durable
      process identity matches ``row['pid']`` (never kills a reused PID).
    - Retains uncertain writer fences when process/group liveness cannot be
      proven dead (missing/unverifiable identity or surviving unkillable group).
    - Terminalizes orphaned tasks stuck in ``dispatching``, ``analyzing``,
      ``implementing``, ``reviewing``, or ``repair_pending`` to ``interrupted``.
    """
    recovered: list[dict[str, Any]] = []
    try:
        from conveyor.agents import supervisor_service as svc
        removed = svc.clear_stale_project_create_markers(settings)
        if removed > 0:
            log.info("removed %d stale project-create marker(s)", removed)
    except Exception:
        log.debug("stale project marker cleanup failed", exc_info=True)
    running_rows = [
        r for r in list_executions(settings, limit=500)
        if r.get("status") in ("spawning", "running")
    ]
    tasks_with_live_executions: set[str] = set()

    for row in running_rows:
        execution_id = str(row["execution_id"])
        tid = str(row.get("task_id") or "")
        pid = int(row["pid"]) if row.get("pid") else 0
        pgid = int(row["pgid"]) if row.get("pgid") else 0
        identity = str(row.get("process_identity") or "")

        if execution_id in _LIVE:
            if tid:
                tasks_with_live_executions.add(tid)
            continue

        if row.get("status") == "spawning":
            sup_owner_pid = row.get("owner_pid")
            sup_owner_ident = row.get("owner_process_identity") or ""
            sup_alive = None
            if sup_owner_pid:
                sup_alive = _owner_supervisor_alive(sup_owner_pid, sup_owner_ident)
            if sup_alive is True:
                if tid:
                    tasks_with_live_executions.add(tid)
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "kept_running",
                })
                continue
            if tid:
                tasks_with_live_executions.add(tid)
                merge_metadata(settings, tid, {
                    "recovery_limitation": "spawning execution cannot prove child dead; lock fence retained",
                })
            _update_execution(settings, execution_id, metadata={
                "recovery_limitation": "spawning_uncertain_fence_retained",
            })
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "uncertain_fence_retained",
                "limitation": "spawning_uncertain_liveness",
            })
            continue

        # Explicit caller callback overrides default owner/child probe when supplied.
        if owner_alive is not None:
            verdict = owner_alive(pid, identity)
            if verdict is True:
                if tid:
                    tasks_with_live_executions.add(tid)
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "kept_running",
                })
                continue
            if verdict is None:
                if tid:
                    tasks_with_live_executions.add(tid)
                    merge_metadata(settings, tid, {
                        "recovery_limitation": "owner_alive returned unknown (None); writer fence retained",
                    })
                _update_execution(settings, execution_id, metadata={
                    "recovery_limitation": "uncertain_liveness_fence_retained",
                })
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "kept_running",
                    "limitation": "uncertain_liveness_fence_retained",
                })
                continue
            # verdict is False: fall through to safe non-destructive / identity-checked cleanup.

        else:
            sup_owner_pid = row.get("owner_pid")
            sup_owner_ident = row.get("owner_process_identity") or ""
            if sup_owner_pid and int(sup_owner_pid) != os.getpid():
                sup_alive = _owner_supervisor_alive(sup_owner_pid, sup_owner_ident)
                if sup_alive is True:
                    if tid:
                        tasks_with_live_executions.add(tid)
                    recovered.append({
                        "task_id": tid,
                        "execution_id": execution_id,
                        "action": "kept_running",
                    })
                    continue

        # Supervisor owner is NOT holding this execution in _LIVE. Inspect child safely.
        child_match = _verify_process_identity(pid, identity) if (pid and identity) else None
        pg_state = _pgid_alive(pgid) if pgid else False

        if child_match is True:
            # Confirmed OUR stale orphaned child: safe to kill & reap its process group.
            if pgid:
                kill_process_group(pgid, graceful=True, grace_seconds=0.5, reap_children=True)
            pg_after = _pgid_alive(pgid) if pgid else False
            if pg_after is not False:
                if tid:
                    tasks_with_live_executions.add(tid)
                    merge_metadata(settings, tid, {
                        "recovery_limitation": f"stale child pgid {pgid} survived kill; writer fence retained",
                    })
                _update_execution(settings, execution_id, metadata={
                    "recovery_limitation": "pgid_survived_kill_fence_retained",
                })
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "uncertain_fence_retained",
                    "limitation": "pgid_survived_kill",
                })
                continue
            if tid and pgid:
                _clear_lock_writer_if_matches(settings, tid, pgid)
            _update_execution(
                settings,
                execution_id,
                status="failed",
                error="stale owned child terminated during startup recovery",
                metadata={"recovery_action": "stale_child_terminated", "limitations": list(RECOVERY_LIMITATIONS)},
            )
            if tid:
                task_obj = get_task(settings, tid)
                wp = _canonical_path(task_obj.get("worktree_path", "")) if task_obj else ""
                if wp and lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                try:
                    transition(
                        settings,
                        tid,
                        "interrupted",
                        stage="recovered",
                        error="supervisor restarted; stale owned child process terminated",
                    )
                except SupervisorStateError:
                    pass
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "interrupted",
                "detail": "stale_owned_child_terminated",
            })
            continue

        if child_match is False:
            # Either child died (ESRCH / reboot) OR PID was reused by an unrelated process.
            # NEVER signal pid when child_match is False unless pid itself is gone AND
            # same-boot pgid still holds our orphaned descendants.
            pid_kind, _ = _inspect_pid_kernel(pid) if pid else ("dead", {})
            if _identity_boot_mismatch(identity):
                writer_dead = True
                note = "previous_boot"
            elif pid_kind == "alive":
                # PID identity mismatch on live process -> PID was reused! NEVER signal it!
                writer_dead = not pgid or pgid == pid or pg_state is False
                note = "stale_pid_reused_unrelated_untouched"
            elif pg_state is False or not pgid:
                writer_dead = True
                note = "process_gone"
            elif pg_state is True and pid_kind in ("dead", "zombie") and pgid == pid and _parse_identity_parts(identity) is not None:
                # Leader PID is gone on the same boot, so kernel has NOT recycled PID == PGID;
                # surviving processes in pgid are orphaned descendants of our execution.
                kill_process_group(pgid, graceful=True, grace_seconds=0.5, reap_children=True)
                writer_dead = _pgid_alive(pgid) is False
                note = "orphan_descendants_terminated" if writer_dead else "orphan_descendants_survived"
            else:
                writer_dead = False
                note = "uncertain_group_liveness"

            if not writer_dead:
                if tid:
                    tasks_with_live_executions.add(tid)
                    merge_metadata(settings, tid, {
                        "recovery_limitation": f"cannot prove writer dead ({note}); lock fence retained",
                    })
                _update_execution(settings, execution_id, metadata={
                    "recovery_limitation": note,
                })
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "uncertain_fence_retained",
                    "limitation": note,
                })
                continue

            if tid and pgid:
                _clear_lock_writer_if_matches(settings, tid, pgid)
            _update_execution(
                settings,
                execution_id,
                status="failed",
                error=f"executor process ended before result was recorded ({note})",
                metadata={"recovery_action": note},
            )
            if tid:
                task_obj = get_task(settings, tid)
                wp = _canonical_path(task_obj.get("worktree_path", "")) if task_obj else ""
                if wp and lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                try:
                    transition(
                        settings,
                        tid,
                        "interrupted",
                        stage="recovered",
                        error=f"process restarted; executor process proven gone ({note})",
                    )
                except SupervisorStateError:
                    pass
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "interrupted",
                "detail": note,
            })
            continue

        # child_match is None (missing/unverifiable identity or EPERM).
        pid_gone = (not pid) or (_inspect_pid_kernel(pid)[0] == "dead")
        pg_gone = (not pgid) or (pg_state is False)
        if pid_gone and pg_gone and owner_alive is None:
            _update_execution(
                settings,
                execution_id,
                status="failed",
                error="executor process gone at recovery (no live pid/pgid)",
            )
            if tid:
                task_obj = get_task(settings, tid)
                wp = _canonical_path(task_obj.get("worktree_path", "")) if task_obj else ""
                if wp and lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                try:
                    transition(
                        settings,
                        tid,
                        "interrupted",
                        stage="recovered",
                        error="process restarted; executor pid/pgid gone",
                    )
                except SupervisorStateError:
                    pass
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "interrupted",
                "detail": "unidentified_pid_gone",
            })
        else:
            # Unknown liveness: NEVER kill and NEVER release the lock!
            log.warning(
                "supervisor: execution %s has unverifiable process identity; "
                "not restarted, not signalled, and lock fence retained",
                execution_id,
            )
            if tid:
                tasks_with_live_executions.add(tid)
                merge_metadata(settings, tid, {
                    "recovery_limitation": (
                        "execution has unknown/unverifiable process liveness; "
                        "worktree lock fence retained fail-closed"
                    ),
                })
            _update_execution(settings, execution_id, metadata={
                "recovery_limitation": "unknown_process_liveness_fence_retained",
            })
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "kept_running",
                "limitation": "unknown_process_liveness_fence_retained",
            })

    # Reconcile orphaned tasks stuck in any in-flight stage ('dispatching',
    # 'analyzing', 'implementing', 'reviewing', 'repair_pending') without a live flow.
    for stage_state in _INFLIGHT_STAGE_STATES:
        for task in list_tasks(settings, state=stage_state, limit=500):
            tid = task["id"]
            if tid in _ACTIVE_FLOW_TASKS or tid in tasks_with_live_executions:
                continue
            meta = task.get("metadata") or {}
            f_pid = meta.get("flow_owner_pid")
            f_ident = meta.get("flow_owner_identity") or ""
            if owner_alive is None and f_pid and int(f_pid) != os.getpid():
                if _owner_supervisor_alive(f_pid, f_ident) is True:
                    continue
            has_running = any(
                e.get("status") in ("spawning", "running")
                for e in list_executions(settings, task_id=tid)
            )
            if has_running:
                continue
            wp = _canonical_path(task.get("worktree_path", ""))
            lock_freed = True
            if wp:
                if lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                else:
                    lock_freed = False
                    merge_metadata(settings, tid, {
                        "recovery_limitation": "task interrupted but worktree lock retained due to unverified writer",
                    })
            try:
                transition(
                    settings,
                    tid,
                    "interrupted",
                    stage="recovered",
                    error=f"supervisor restarted while task was in '{stage_state}'",
                )
            except SupervisorStateError:
                pass
            recovered.append({
                "task_id": tid,
                "execution_id": "",
                "action": "interrupted",
                "lock_released": lock_freed,
            })
    return recovered


# ---------------------------------------------------------------------------
# Orchestration: coordinator -> analysis -> implement -> review -> (repair)
# ---------------------------------------------------------------------------

async def _invoke_role_executor(
    executor: Any,
    *,
    role: RoleConfig,
    prompt: str,
    worktree_path: str,
    timeout_seconds: int,
    task_id: str,
    context: ExecutionContext,
) -> ExecutionResult:
    """Invoke a role executor with both ContextVar scope and explicit task/context kwargs."""
    kwargs: dict[str, Any] = {
        "role": role,
        "prompt": prompt,
        "worktree_path": worktree_path,
        "timeout_seconds": timeout_seconds,
    }
    try:
        sig = inspect.signature(executor.run)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw or "task_id" in params:
            kwargs["task_id"] = task_id
        if has_varkw or "context" in params:
            kwargs["context"] = context
    except (TypeError, ValueError, AttributeError):
        pass

    with execution_context_scope(context):
        return await executor.run(**kwargs)


async def run_supervisor_flow(settings: Any, task_id: str, *,
                              goal: str | None = None, worktree_path: str | None = None,
                              acceptance_criteria: str = "",
                              max_repairs: int | None = None) -> dict[str, Any]:
    """Run the full supervisor loop, from a task already in 'dispatching'
    state (claimed by the worker). Every stage transition comes from real
    subprocess execution results; cancellation and snapshot pins are enforced.
    """
    if task_id in _ACTIVE_FLOW_TASKS:
        raise SupervisorStateError(f"task {task_id} already has an active in-process supervisor flow")

    roles = load_roles(settings)
    timeout = task_timeout(settings)
    repairs = max_repairs if max_repairs is not None else max_repair_rounds(settings)
    flow_error_kind = ""
    _ACTIVE_FLOW_TASKS.add(task_id)
    try:
        task = get_task(settings, task_id)
        if task is None:
            raise SupervisorStateError(f"task not found: {task_id}")
        if task.get("state") in TERMINAL_STATES:
            return task
        if task.get("state") not in ("dispatching",):
            raise SupervisorStateError(
                f"task {task_id} must be claimed ('dispatching') before the flow runs; got {task.get('state')!r}")

        goal = (goal or task.get("goal") or "").strip()
        meta = task.get("metadata") or {}

        # Frozen discussion snapshot validation & formatting (fail-closed before executing any role)
        raw_snapshot = meta.get("discussion_snapshot")
        expected_session_id = str(meta.get("session_id") or "").strip() or None
        flow_error_kind = "invalid_input"
        validated_snapshot = validate_discussion_snapshot(
            raw_snapshot, expected_session_id=expected_session_id
        )
        flow_error_kind = ""
        discussion_context = format_discussion_context(validated_snapshot)
        discussion_digest = (
            str(validated_snapshot.get("sha256") or "") if validated_snapshot else ""
        )
        if discussion_digest:
            merge_metadata(settings, task_id, {"discussion_digest": discussion_digest})
        exec_meta = {"discussion_digest": discussion_digest} if discussion_digest else {}

        roles_override = meta.get("roles") if isinstance(meta.get("roles"), dict) else None
        if roles_override:
            for name, cfg_json in roles_override.items():
                if name in ROLES and isinstance(cfg_json, dict):
                    base_r = roles[name]
                    exec_over = str(cfg_json.get("executor") or base_r.executor).strip()
                    default_m = base_r.model if exec_over.lower() == base_r.executor.lower() else None
                    model_over = (
                        cfg_json.get("model")
                        if "model" in cfg_json and isinstance(cfg_json.get("model"), (str, type(None)))
                        else default_m
                    )
                    roles[name] = RoleConfig(
                        name=name,
                        executor=exec_over,
                        model=model_over,
                        tools=list(base_r.tools),
                        location=base_r.location,
                    )

        for r_name in ROLES:
            ok_pol, reason_pol = _validate_role_policy(roles[r_name])
            if not ok_pol:
                flow_error_kind = "invalid_config"
                raise SupervisorStateError(reason_pol)

        acceptance_criteria = acceptance_criteria or str(meta.get("acceptance_criteria") or "")
        repo_path = _canonical_path(task.get("repo_path", ""))

        # Frozen per-task project notes snapshot (computed once at task start,
        # stored in task metadata 'project_notes_snapshot' so retries/repairs reuse it).
        project_notes_snapshot = _resolve_project_notes_snapshot(
            settings, task_id, meta, repo_path
        )
        project_notes_context = format_project_notes(project_notes_snapshot)

        # Resolve validation command definitions up front. Operator env/settings
        # specs win; otherwise the repository's owner-selected per-repo checks.
        val_specs = load_validation_commands(settings, repo_path=repo_path)
        raw_wp = task.get("worktree_path") or worktree_path or ""
        wp = _canonical_path(raw_wp) if raw_wp else ""
        if not wp:
            flow_error_kind = "worktree_unavailable"
            wp = create_worktree(settings, repo_path, task_id)
            flow_error_kind = ""
        wp = _canonical_path(wp)

        task = get_task(settings, task_id) or {}
        if task.get("state") in ("cancelled", "interrupted"):
            raise SupervisorCancelledError("cancelled before dispatch")
        from_task_meta = task.get("metadata") or {}
        accepted_criteria = str(from_task_meta.get("acceptance_criteria") or acceptance_criteria)
        ok, reason = validate_worktree(settings, repo_path, wp)
        if not ok:
            flow_error_kind = "worktree_unavailable"
            raise SupervisorStateError(reason)

        # Verify availability for all CLI-bound roles before running stages.
        for role_name in ("analyst", "implementer", "reviewer"):
            cfg = roles[role_name]
            if cfg.location == "worktree":
                flow_error_kind = "worktree_unavailable"
                _require_location(settings, cfg, wp)
                flow_error_kind = ""
            executor = get_executor(settings, cfg.executor)
            ok, reason = executor.available()
            if not ok:
                flow_error_kind = "executor_unavailable"
                raise SupervisorStateError(f"{role_name} executor '{cfg.executor}' unavailable: {reason}")

        coordinator_cfg = roles["coordinator"]
        if coordinator_cfg.executor != "chat":
            coordinator_available, coord_reason = get_executor(settings, coordinator_cfg.executor).available()
        else:
            coordinator_available, coord_reason = get_executor(settings, "chat").available()

        task = dispatch_task(settings, task_id, worktree_path=wp)
        base_identity = target_identity(wp)
        base_sha = base_identity["sha"]

        # Coordinator (optional refinement). Failures degrade gracefully; cancellation does not.
        coordinator_summary = ""
        if coordinator_available:
            try:
                coord_executor = get_executor(settings, coordinator_cfg.executor)
                coordinator_prompt = (
                    "You are the coordinator. Translate the operator goal into a precise "
                    "engineering statement of work, and refine acceptance criteria.\n"
                    f"Goal: {goal}\n"
                    f"Repository: {repo_path}\n"
                    f"Worktree: {wp}\n"
                )
                if accepted_criteria:
                    coordinator_prompt += f"Operator criteria:\n{accepted_criteria}\n"
                if discussion_context:
                    coordinator_prompt += f"\n{discussion_context}\n"
                coord_ctx = ExecutionContext(
                    task_id=task_id, repo_path=repo_path, worktree_path=wp, stage="coordinator",
                    metadata=exec_meta,
                )
                coord_result = await _invoke_role_executor(
                    coord_executor,
                    role=coordinator_cfg,
                    prompt=coordinator_prompt,
                    worktree_path=wp,
                    timeout_seconds=min(timeout, 600),
                    task_id=task_id,
                    context=coord_ctx,
                )
                if coord_result.cancelled or task_cancelled(settings, task_id):
                    raise SupervisorCancelledError("cancelled during coordinator stage")
                coordinator_summary = coord_result.output if coord_result.success else ""
            except (SupervisorCancelledError, asyncio.CancelledError):
                raise
            except Exception as exc:
                log.warning("coordinator stage skipped: %s", type(exc).__name__)

        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled before analysis")

        record_handoff(
            settings,
            task_id,
            from_role="coordinator",
            to_role="analyst",
            summary=coordinator_summary or (
                f"coordinator stage not available: {coord_reason or 'no refinement available'}"
            ),
            sha=base_sha,
            evidence_path="coordinator",
        )

        # Analyst (read-only; snapshot must remain identical to base_identity).
        analyst_cfg = roles["analyst"]
        analyst_executor = get_executor(settings, analyst_cfg.executor)
        analysis_prompt = (
            "You are the analyst. Inspect the real repository under the current worktree.\n"
            "Read the relevant code and constraints. Produce a concrete implementation plan, "
            "impact scope, and explicit acceptance criteria based on the current content.\n"
            "Do not modify any files: you have read-only access and will be audited against this."
        )
        reading_guide = build_reading_guide(wp, role="analyst")
        if reading_guide:
            analysis_prompt += f"\n{reading_guide}\n"
        if coordinator_summary:
            analysis_prompt += f"\nCoordinator refinement:\n{coordinator_summary}\n"
        if accepted_criteria:
            analysis_prompt += f"\nOperator acceptance criteria: {accepted_criteria}\n"
        if discussion_context:
            analysis_prompt += f"\n{discussion_context}\n"
        if project_notes_context:
            analysis_prompt += f"\n{project_notes_context}\n"
        analysis_prompt += (
            f"\nGoal: {goal}\n"
            f"Repository: {repo_path}\n"
            f"Worktree: {wp}\n"
        )

        analyst_ctx = ExecutionContext(
            task_id=task_id, repo_path=repo_path, worktree_path=wp, stage="analysis",
            metadata=exec_meta,
        )
        a_result = await _invoke_role_executor(
            analyst_executor,
            role=analyst_cfg,
            prompt=analysis_prompt,
            worktree_path=wp,
            timeout_seconds=timeout,
            task_id=task_id,
            context=analyst_ctx,
        )
        if a_result.cancelled or task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled during analysis")
        if not a_result.success:
            flow_error_kind = _execution_error_kind(a_result) or "executor_error"
            raise SupervisorStateError(f"analysis failed: {a_result.error}")

        post_analysis_identity = target_identity(wp)
        if (
            post_analysis_identity["sha"] != base_sha
            or post_analysis_identity["fingerprint"] != base_identity["fingerprint"]
        ):
            flow_error_kind = "worktree_mutated"
            raise SupervisorStateError("worktree changed during analysis (rejected before implementation)")

        plan = a_result.output
        record_handoff(
            settings,
            task_id,
            from_role="analyst",
            to_role="implementer",
            summary=plan,
            sha=base_sha,
            evidence_path=a_result.evidence.get("evidence_path", ""),
        )

        round_no = 0
        issues: list[str] = []
        last_review_error_kind = ""
        while True:
            if task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled before implementation")
            last_review_error_kind = ""

            transition(settings, task_id, "implementing", stage="implementation")
            impl_cfg = roles["implementer"]
            impl_executor = get_executor(settings, impl_cfg.executor)
            impl_prompt = (
                "You are the implementer.\n"
            )
            reading_guide = build_reading_guide(wp, role="implementer")
            if reading_guide:
                impl_prompt += f"{reading_guide}\n"
            impl_prompt += (
                f"Goal: {goal}\n"
                f"Worktree: {wp}\n"
                f"Analysis plan:\n{plan}\n"
                "Implement the changes, run the appropriate checks, and commit them "
                "(do not amend unrelated history). Return a concise change summary as "
                "plain text; include files changed, tests added, and the commit SHA."
            )
            if round_no > 0:
                if issues:
                    impl_prompt += "\nPrevious review/validation issues to fix:\n" + "\n".join(
                        f"- {i}" for i in issues
                    )
                prev = latest_acceptance(settings, task_id)
                if prev and not prev.get("passed"):
                    impl_prompt += "\nPrevious review evidence path: " + str(prev.get("evidence_path", ""))
            if discussion_context:
                impl_prompt += f"\n{discussion_context}\n"
            if project_notes_context:
                impl_prompt += f"\n{project_notes_context}\n"

            impl_ctx = ExecutionContext(
                task_id=task_id,
                repo_path=repo_path,
                worktree_path=wp,
                stage=f"implementation:{round_no}",
                metadata=exec_meta,
            )
            i_result = await _invoke_role_executor(
                impl_executor,
                role=impl_cfg,
                prompt=impl_prompt,
                worktree_path=wp,
                timeout_seconds=timeout,
                task_id=task_id,
                context=impl_ctx,
            )
            if i_result.cancelled or task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled during implementation")
            if not i_result.success:
                impl_error_kind = _execution_error_kind(i_result) or "executor_error"
                transition(
                    settings,
                    task_id,
                    "failed",
                    stage="implementation",
                    error=f"implementation failed: {i_result.error}",
                    metadata={"error_kind": impl_error_kind},
                )
                return get_task(settings, task_id) or {}

            new_identity = target_identity(wp)
            candidate_sha = new_identity["sha"]
            candidate_fp = new_identity["fingerprint"]
            transition(
                settings,
                task_id,
                "reviewing",
                stage="validation" if val_specs else "review",
                current_sha=candidate_sha,
                fingerprint=candidate_fp,
            )
            record_handoff(
                settings,
                task_id,
                from_role="implementer",
                to_role="reviewer",
                summary=i_result.output,
                sha=candidate_sha,
                evidence_path=i_result.evidence.get("evidence_path", ""),
            )

            # Separate supervisor-executed operator validation commands (pinned snapshot).
            executed_checks: list[dict[str, Any]] = []
            if val_specs:
                executed_checks = await run_operator_validations(
                    settings,
                    task_id=task_id,
                    repo_path=repo_path,
                    worktree_path=wp,
                    expected_sha=candidate_sha,
                    expected_fingerprint=candidate_fp,
                    metadata=exec_meta,
                )
                transition(
                    settings,
                    task_id,
                    "reviewing",
                    stage="review",
                    current_sha=candidate_sha,
                    fingerprint=candidate_fp,
                )

            if task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled before review")

            failed_validations = [c for c in executed_checks if not c.get("passed")]
            validation_issue_msgs = [
                f"operator validation failed: {c['name']} (exit {c['exit_code']}): "
                f"{(c.get('output') or 'non-zero exit')[:240]}"
                for c in failed_validations
            ]

            # Deterministic leak check before invoking the model reviewer:
            # any hit fails the round immediately without calling the model reviewer.
            review_identity = new_identity
            round_diff_text = _collect_round_diff_text(wp, base_sha=base_sha)
            leak_issues = scan_diff_for_leaks(
                round_diff_text,
                worktree_path=wp,
                repo_path=repo_path,
                settings=settings,
                goal=goal,
            )
            if leak_issues:
                issues = [*leak_issues, *validation_issue_msgs]
                record_acceptance(
                    settings,
                    task_id,
                    sha=review_identity["sha"],
                    passed=False,
                    issues=issues,
                    evidence=json.dumps(
                        {
                            "executed_checks": executed_checks,
                            "leak_issues": leak_issues,
                        },
                        ensure_ascii=False,
                    ),
                    evidence_path="",
                    fingerprint=review_identity["fingerprint"],
                    self_reported_checks=[],
                    executed_checks=executed_checks,
                    evidence_source=(
                        "operator_validation+deterministic_leak_check"
                        if val_specs
                        else "deterministic_leak_check"
                    ),
                    provenance_verified=False,
                )
            else:
                # Independent read-only reviewer.
                rev_cfg = roles["reviewer"]
                rev_executor = get_executor(settings, rev_cfg.executor)
                uses_check_script = any(
                    name == "check-script" or tuple(argv) == ("sh", "scripts/check.sh")
                    for name, argv in val_specs
                )
                reviewer_prompt = build_reviewer_prompt(
                    goal=goal,
                    worktree_path=wp,
                    base_sha=base_sha,
                    current_sha=candidate_sha,
                    fingerprint=candidate_fp,
                    analysis_plan=plan,
                    implementer_summary=i_result.output,
                    acceptance_criteria=accepted_criteria,
                    validation_results=executed_checks,
                    discussion_context=discussion_context,
                    project_notes=project_notes_context,
                    uses_check_script=uses_check_script,
                )
                rev_ctx = ExecutionContext(
                    task_id=task_id,
                    repo_path=repo_path,
                    worktree_path=wp,
                    stage=f"review:{round_no}",
                    metadata=exec_meta,
                )
                parsed: dict[str, Any] | None = None
                issue_reason = ""
                review_format_exhausted = False
                last_format_error = ""
                last_raw_reply = ""
                r_result: ExecutionResult | None = None
                for format_attempt in range(REVIEW_FORMAT_MAX_RETRIES + 1):
                    if format_attempt > 0:
                        if task_cancelled(settings, task_id):
                            raise SupervisorCancelledError("cancelled during review")
                        pre_retry_identity = target_identity(wp)
                        if (
                            pre_retry_identity["sha"] != candidate_sha
                            or pre_retry_identity["fingerprint"] != candidate_fp
                        ):
                            flow_error_kind = "worktree_mutated"
                            raise SupervisorStateError("code changed during review; reviewer violation")
                        attempt_prompt = _build_review_format_retry_prompt(
                            reviewer_prompt,
                            error_message=last_format_error,
                            previous_reply=last_raw_reply,
                        )
                    else:
                        attempt_prompt = reviewer_prompt

                    r_result = await _invoke_role_executor(
                        rev_executor,
                        role=rev_cfg,
                        prompt=attempt_prompt,
                        worktree_path=wp,
                        timeout_seconds=timeout,
                        task_id=task_id,
                        context=rev_ctx,
                    )
                    if r_result.cancelled or task_cancelled(settings, task_id):
                        raise SupervisorCancelledError("cancelled during review")

                    review_identity = target_identity(wp)
                    if review_identity["sha"] != candidate_sha or review_identity["fingerprint"] != candidate_fp:
                        flow_error_kind = "worktree_mutated"
                        raise SupervisorStateError("code changed during review; reviewer violation")

                    if not r_result.success:
                        issue_reason = f"review executor failed: {r_result.error}"
                        last_review_error_kind = _execution_error_kind(r_result) or "executor_error"
                        break

                    try:
                        parsed = parse_review_verdict(
                            r_result.output,
                            expected_sha=review_identity["sha"],
                            expected_fingerprint=review_identity["fingerprint"],
                            worktree_path=wp,
                        )
                        break
                    except ReviewEnvelopeError as exc:
                        last_format_error = str(exc)
                        last_raw_reply = r_result.output
                        issue_reason = f"invalid review evidence: {exc}"
                        if format_attempt >= REVIEW_FORMAT_MAX_RETRIES:
                            review_format_exhausted = True
                            break

                if review_format_exhausted and r_result is not None:
                    issues = [REVIEW_FORMAT_FAILED_REASON, *validation_issue_msgs]
                    record_acceptance(
                        settings,
                        task_id,
                        sha=review_identity["sha"],
                        passed=False,
                        issues=issues,
                        evidence=r_result.output,
                        evidence_path=r_result.evidence.get("evidence_path", ""),
                        fingerprint=review_identity["fingerprint"],
                        self_reported_checks=[],
                        executed_checks=executed_checks,
                        evidence_source=(
                            "operator_validation+invalid_review"
                            if val_specs
                            else "reviewer_self_report"
                        ),
                        provenance_verified=False,
                    )
                    record_handoff(
                        settings,
                        task_id,
                        from_role="reviewer",
                        to_role="user",
                        summary=REVIEW_FORMAT_FAILED_REASON,
                        sha=review_identity["sha"],
                        evidence_path=r_result.evidence.get("evidence_path", ""),
                    )
                    transition(
                        settings,
                        task_id,
                        "failed",
                        stage="review",
                        error=REVIEW_FORMAT_FAILED_REASON,
                        current_sha=review_identity["sha"],
                        fingerprint=review_identity["fingerprint"],
                        metadata={"error_kind": "review_format"},
                    )
                    return get_task(settings, task_id) or {}

                if parsed is None:
                    issues = [issue_reason or REVIEW_INVALID_ISSUES_DEFAULT, *validation_issue_msgs]
                    record_acceptance(
                        settings,
                        task_id,
                        sha=review_identity["sha"],
                        passed=False,
                        issues=issues,
                        evidence=r_result.output if (r_result and r_result.success) else (r_result.error if r_result else ""),
                        evidence_path=r_result.evidence.get("evidence_path", "") if (r_result and r_result.success) else "",
                        fingerprint=review_identity["fingerprint"],
                        self_reported_checks=[],
                        executed_checks=executed_checks,
                        evidence_source="operator_validation+invalid_review" if val_specs else "reviewer_self_report",
                        provenance_verified=False,
                    )
                elif not val_specs:
                    # No operator validation commands configured: NEVER fabricate 'completed'.
                    reviewer_checks = list(parsed.get("checks") or [])
                    if not parsed["passed"]:
                        issues = list(parsed.get("issues") or [])
                        record_acceptance(
                            settings,
                            task_id,
                            sha=review_identity["sha"],
                            passed=False,
                            issues=issues,
                            evidence=_build_review_evidence_json(
                                [],
                                reviewer_checks,
                                parsed,
                                expected_sha=review_identity["sha"],
                            ),
                            evidence_path=r_result.evidence.get("evidence_path", ""),
                            fingerprint=review_identity["fingerprint"],
                            self_reported_checks=reviewer_checks,
                            executed_checks=[],
                            evidence_source="reviewer_self_report",
                            provenance_verified=False,
                        )
                    else:
                        needs_val_msg = (
                            "operator validation commands not configured; "
                            "awaiting operator validation before completion"
                        )
                        record_acceptance(
                            settings,
                            task_id,
                            sha=review_identity["sha"],
                            passed=False,
                            issues=[needs_val_msg],
                            evidence=_build_review_evidence_json(
                                [],
                                reviewer_checks,
                                parsed,
                                expected_sha=review_identity["sha"],
                            ),
                            evidence_path=r_result.evidence.get("evidence_path", ""),
                            fingerprint=review_identity["fingerprint"],
                            self_reported_checks=reviewer_checks,
                            executed_checks=[],
                            evidence_source="unverified_no_operator_validation",
                            provenance_verified=False,
                        )
                        transition(
                            settings,
                            task_id,
                            "waiting_user",
                            stage="needs_validation",
                            error=needs_val_msg,
                            current_sha=review_identity["sha"],
                            fingerprint=review_identity["fingerprint"],
                            metadata={
                                "validation_status": "needs_validation",
                                "reviewer_verdict_passed": True,
                                "provenance_verified": False,
                            },
                        )
                        return get_task(settings, task_id) or {}
                else:
                    reviewer_checks = list(parsed.get("checks") or [])
                    provenance_ok = bool(executed_checks) and all(
                        c.get("passed")
                        and c.get("target_sha") == review_identity["sha"]
                        and c.get("target_fingerprint") == review_identity["fingerprint"]
                        and bool(c.get("execution_id"))
                        for c in executed_checks
                    )
                    effective_passed = bool(parsed["passed"]) and not failed_validations and provenance_ok
                    if effective_passed:
                        issues = []
                    else:
                        issues = [*list(parsed.get("issues") or []), *validation_issue_msgs]
                        if not issues:
                            issues = ["validation provenance check did not pass"]

                    record_acceptance(
                        settings,
                        task_id,
                        sha=review_identity["sha"],
                        passed=effective_passed,
                        issues=issues,
                        evidence=_build_review_evidence_json(
                            executed_checks,
                            reviewer_checks,
                            parsed,
                            expected_sha=review_identity["sha"],
                        ),
                        evidence_path=r_result.evidence.get("evidence_path", ""),
                        fingerprint=review_identity["fingerprint"],
                        self_reported_checks=reviewer_checks,
                        executed_checks=executed_checks,
                        evidence_source="operator_validation+independent_review",
                        provenance_verified=bool(executed_checks) and all(
                            c.get("target_sha") == review_identity["sha"]
                            and c.get("target_fingerprint") == review_identity["fingerprint"]
                            and bool(c.get("execution_id"))
                            for c in executed_checks
                        ),
                    )

                    if effective_passed:
                        final_identity = target_identity(wp)
                        if (
                            final_identity["sha"] != review_identity["sha"]
                            or final_identity["fingerprint"] != review_identity["fingerprint"]
                        ):
                            flow_error_kind = "worktree_mutated"
                            raise SupervisorStateError("target content changed between review and completion")
                        transition(
                            settings,
                            task_id,
                            "completed",
                            stage="completed",
                            current_sha=final_identity["sha"],
                            fingerprint=final_identity["fingerprint"],
                            metadata={
                                "validation_status": "verified",
                                "provenance_verified": True,
                            },
                        )
                        return get_task(settings, task_id) or {}

            # Failure -> bounded repair loop.
            round_no += 1
            if round_no > repairs:
                if not failed_validations and last_review_error_kind:
                    repair_error_kind = last_review_error_kind
                elif failed_validations:
                    repair_error_kind = "validation_failed"
                else:
                    repair_error_kind = "review_rejected"
                transition(
                    settings,
                    task_id,
                    "failed",
                    stage="repair_limit_exceeded",
                    error="max repair rounds exceeded; remaining issues reported",
                    metadata={"error_kind": repair_error_kind},
                )
                record_handoff(
                    settings,
                    task_id,
                    from_role="reviewer",
                    to_role="user",
                    summary="max repair rounds exceeded; remaining issues: " + "; ".join(issues),
                    sha=review_identity["sha"],
                )
                return get_task(settings, task_id) or {}
            start_repair(settings, task_id, issues)

    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            cur = get_task(settings, task_id) or {}
            if cur.get("state") not in TERMINAL_STATES:
                transition(
                    settings,
                    task_id,
                    "cancelled",
                    stage="cancelled",
                    error="supervisor flow coroutine cancelled",
                )
        raise
    except SupervisorCancelledError as exc:
        cur = get_task(settings, task_id) or {}
        if cur.get("state") not in TERMINAL_STATES:
            with contextlib.suppress(SupervisorStateError):
                transition(
                    settings,
                    task_id,
                    "cancelled",
                    stage="cancelled",
                    error=str(exc) or "cancelled during supervisor flow",
                )
        return get_task(settings, task_id) or {}
    except (SupervisorStateError, SupervisorLockError) as exc:
        if not task_cancelled(settings, task_id):
            cur = get_task(settings, task_id) or {}
            if cur.get("state") not in TERMINAL_STATES:
                err_kind = "lock_error" if isinstance(exc, SupervisorLockError) else flow_error_kind
                with contextlib.suppress(SupervisorStateError):
                    transition(
                        settings,
                        task_id,
                        "failed",
                        stage="supervisor_error",
                        error=str(exc),
                        metadata={"error_kind": err_kind} if err_kind else None,
                    )
        return get_task(settings, task_id) or {}
    except Exception as exc:
        log.exception("unexpected error in run_supervisor_flow for task %s", task_id)
        if not task_cancelled(settings, task_id):
            cur = get_task(settings, task_id) or {}
            if cur.get("state") not in TERMINAL_STATES:
                with contextlib.suppress(SupervisorStateError):
                    transition(
                        settings,
                        task_id,
                        "failed",
                        stage="unexpected_error",
                        error=f"{type(exc).__name__}: {exc}",
                        metadata={"error_kind": "unexpected_error"},
                    )
        return get_task(settings, task_id) or {}
    finally:
        _ACTIVE_FLOW_TASKS.discard(task_id)
        with contextlib.suppress(Exception):
            final_task = get_task(settings, task_id) or {}
            if final_task.get("state") in (*TERMINAL_STATES, "waiting_user"):
                wp_final = _canonical_path(final_task.get("worktree_path", ""))
                if wp_final and lock_release_safe(settings, wp_final, task_id):
                    release_worktree_lock(settings, wp_final, task_id)
