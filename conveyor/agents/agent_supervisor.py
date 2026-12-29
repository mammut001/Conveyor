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
from conveyor.agents.supervisor.runtime.flow import (
    _invoke_role_executor,
    run_supervisor_flow,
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
    active_worktree_paths,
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
from conveyor.agents.supervisor.runtime.recovery import (
    _owner_supervisor_alive,
    cancel_task,
    recover_on_startup,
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
    _build_argv_for_spawn,
    _spawn_cli,
)
from conveyor.agents.supervisor.runtime.spawn_io import (
    _abort_launcher_gate,
    _abort_proc_transports,
    _pump_stdin,
    _read_stream_bounded,
    _record_stream_limit,
    _release_launcher_gate,
)
from conveyor.agents.supervisor.runtime.spawn_outcome import _format_output_limit_error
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
from conveyor.agents.supervisor.runtime.task_reads import (
    get_task,
    task_cancelled,
)
from conveyor.agents.supervisor.runtime.tasks import (
    MAX_CONCURRENT_FLOWS,
    _UNSET,
    claim_task,
    create_task,
    dispatch_task,
    effective_acceptance,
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
    task_states,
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
