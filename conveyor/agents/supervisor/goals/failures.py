from __future__ import annotations

import json
import re
from typing import Any

from conveyor.agents import agent_supervisor as ags

from .constants import (
    CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT,
    CONTINUOUS_FAILURES_QUESTION,
)
from .quota import (
    NON_PROVIDER_EXECUTORS,
    _is_quota_failure,
)
from .reports import (
    _clip_report_detail,
)
from .store import (
    _decode_json_object,
)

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
    "database is locked",
    "index.lock",
    "lock file",
    "could not lock",
)
# Word-bounded so `locked by` does not match inside `blocked by review`.
_LOCKED_BY_RE = re.compile(r"\blocked by\b")
_NON_RUNTIME_SUPERVISOR_MARKERS = (
    "changed during",
    "mutated worktree",
    "discussion_snapshot",
    "unsupported location",
    "unsupported tool",
    "invalid model",
    "cannot be configured with write",
)


def _has_runtime_marker(text: str) -> bool:
    if any(tok in text for tok in _RUNTIME_ERROR_MARKERS):
        return True
    return bool(_LOCKED_BY_RE.search(text))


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
    if status == "failed" and err and _has_runtime_marker(err):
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
        return _has_runtime_marker(task_error) or "worktree" in task_error

    if stage in ("analysis", "implementation"):
        return _has_runtime_marker(task_error)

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
