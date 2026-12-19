"""supervisor_service.py — Authenticated Web/API service layer for Agent Supervisor.

Provides:
- Canonical repository registration and real git worktree enumeration/creation
  backed by parameterized SQLite state (`state/supervisor_web.sqlite3`).
- Scoped task creation (`request_id` idempotency), server-enforced role override
  validation, durable queue dispatch, and single-worker scheduling on the web
  server's existing asyncio event loop.
- Supervisor-bound read-only chat session resolution (`web:web-console:supwt-*`)
  with real repository/worktree/branch context.
- Honest executor and deployment capabilities reporting.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import tempfile
import threading
import unicodedata
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.subprocess_env import utility_env
from conveyor.core.transcript_store import get_transcript_store, session_identity

log = logging.getLogger("conveyor.supervisor_service")

from conveyor.agents.supervisor.service.capabilities import (
    _source_hostname,
    get_capabilities,
)
from conveyor.agents.supervisor.service.chat_context import (
    build_supervisor_chat_context,
    is_supervisor_session_id,
    resolve_supervisor_chat_session,
)
from conveyor.agents.supervisor.service.common import (
    MAX_BRANCH_CHARS,
    MAX_CRITERIA_CHARS,
    MAX_EXEC_OUTPUT_PREVIEW_CHARS,
    MAX_GOAL_CHARS,
    MAX_MODEL_CHARS,
    MAX_NAME_CHARS,
    MAX_PATH_CHARS,
    MAX_PROJECT_NAME_CHARS,
    MAX_REASON_CHARS,
    MAX_REF_CHARS,
    MAX_REQUEST_ID_CHARS,
    SUPERVISOR_CHAT_PREFIX,
    SUPERVISOR_DURABLE_PREFIX,
    SupervisorServiceError,
    WEB_CHANNEL,
    WEB_OPERATOR_ID,
    WORKTREE_FOLDER_MISSING_MESSAGE,
    _ACTIVE_WORKTREE_STATES,
    _FORBIDDEN_REF_SUBSTRINGS,
    _ID_TOKEN_RE,
    _INFLIGHT_STATES,
    _MODEL_NAME_RE,
    _OVERRIDABLE_ROLES,
    _PROJECT_CREATE_MARKER,
    _PROJECT_NAME_RE,
    _UI_EXPOSED_EXECUTORS,
    _utc_now,
    is_enabled,
    require_enabled,
)
from conveyor.agents.supervisor.service.discussion import (
    DISCUSSION_KINDS,
    MAX_SNAPSHOT_BYTES,
    MAX_SNAPSHOT_TURNS,
    capture_discussion_snapshot,
)
from conveyor.agents.supervisor.service.git_paths import (
    _PATH_FIELD_LABELS,
    _canonical_internal_path,
    _canonicalize_user_path,
    _detect_default_branch,
    _managed_worktree_root,
    _path_label,
    _path_occupied,
    _run_git,
    _validate_base_ref,
    _validate_branch_name,
    _validate_id_token,
    validate_git_repository_root,
)
from conveyor.agents.supervisor.service.projects import (
    _discard_new_project_dir,
    _ensure_projects_root,
    _git_or_raise,
    _init_empty_git_repository,
    _project_create_marker_text,
    _project_git_env,
    _project_path_registered,
    _run_project_git,
    _same_owned_dir,
    _validate_project_name,
    clear_stale_project_create_markers,
    create_managed_project,
)
from conveyor.agents.supervisor.service.repositories import (
    _format_repository,
    _get_repo_row,
    _repo_has_active_task,
    _repo_has_running_goal,
    _repo_validation_source,
    archive_repository,
    list_repositories,
    register_repository,
    unarchive_repository,
)
from conveyor.agents.supervisor.service.scoped_tasks import (
    _collect_task_executions,
    _enrich_task_dict,
    _lookup_scope_ids_by_paths,
    _resolve_repo_and_worktree,
    _safe_read_execution_output,
    _sanitize_role_overrides,
    cancel_scoped_task,
    create_scoped_task,
    dispatch_scoped_task,
    get_scoped_task,
    get_task_diff,
    list_scoped_deployments,
    list_scoped_tasks,
    start_scoped_deployment,
)
from conveyor.agents.supervisor.service.store import (
    _INITIALIZED_DBS,
    _SCHEMA_INIT_LOCK,
    _WEB_SCHEMA_SQL,
    _connect,
    _db_path,
    _migrate_web_schema,
)
from conveyor.agents.supervisor.service.worker import (
    SupervisorWorker,
    SupervisorWorkerManager,
    _SERVER_MANAGER_LOCK,
    _worker_manager_for_server,
    ensure_server_worker,
    stop_server_worker,
)
from conveyor.agents.supervisor.service.worktrees import (
    _active_tasks_by_worktree,
    _branch_commits_ahead_of_default,
    _ensure_worktree_transcript_session,
    _enumerate_git_worktrees,
    _missing_worktree_view,
    _path_inside_managed_root,
    _repo_branch_exists,
    _restore_target_path,
    _sync_repo_worktrees,
    create_managed_worktree,
    restore_missing_worktree,
)
