from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Protocol

from .discussion import (
    _require_location,
    _resolve_project_notes_snapshot,
    format_discussion_context,
    format_project_notes,
    validate_discussion_snapshot,
)
from .executions import (
    _ACTIVE_FLOW_TASKS,
)
from .flow_prompts import (
    analyst_prompt,
    apply_role_overrides,
    coordinator_prompt,
    implementer_prompt,
)
from .flow_verdict import (
    ReviewDecision,
    decide_review,
)
from .leak_scan import (
    _collect_round_diff_text,
    scan_diff_for_leaks,
)
from .locks import (
    lock_release_safe,
    release_worktree_lock,
)
from .models import (
    ExecutionContext,
    ROLES,
    RoleConfig,
    SupervisorCancelledError,
    SupervisorLockError,
    SupervisorStateError,
    TERMINAL_STATES,
    _validate_role_policy,
    execution_context_scope,
)
from .operator_checks import (
    load_validation_commands,
    run_operator_validations,
)
from .reading_guide import (
    build_reading_guide,
)
from .review import (
    REVIEW_FORMAT_FAILED_REASON,
    REVIEW_FORMAT_MAX_RETRIES,
    ReviewEnvelopeError,
    _build_review_evidence_json,
    _build_review_format_retry_prompt,
    _execution_error_kind,
    build_reviewer_prompt,
    parse_review_verdict,
)
from .roles import (
    load_roles,
    max_repair_rounds,
    task_timeout,
)
from .snapshot import (
    target_identity,
)
from .store import (
    _canonical_path,
)
from .task_reads import (
    get_task,
    task_cancelled,
)
from .tasks import (
    dispatch_task,
    latest_acceptance,
    merge_metadata,
    record_acceptance,
    record_handoff,
    start_repair,
    transition,
)
from .threads import (
    run_blocking,
)
from .worktree import (
    create_worktree,
    validate_worktree,
)
from . import executors

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Orchestration: coordinator -> analysis -> implement -> review -> (repair)
# ---------------------------------------------------------------------------


@dataclass
class FlowRun:
    settings: Any
    task_id: str
    goal: str = ""
    repo_path: str = ""
    wp: str = ""
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    timeout: int = 0
    repairs: int = 0
    exec_meta: dict[str, Any] = field(default_factory=dict)
    discussion_context: str = ""
    project_notes_context: str = ""
    accepted_criteria: str = ""
    val_specs: list[Any] = field(default_factory=list)
    base_identity: dict[str, Any] = field(default_factory=dict)
    plan: str = ""
    round_no: int = 0
    issues: list[str] = field(default_factory=list)
    error_kind: str = ""
    review_error_kind: str = ""


def _scan_round_for_leaks(
    worktree_path: str,
    *,
    base_sha: str,
    repo_path: str,
    settings: Any,
    goal: str,
) -> list[str]:
    # Look up flow globals at call time so tests can patch either function on flow.
    round_diff_text = _collect_round_diff_text(worktree_path, base_sha=base_sha)
    return scan_diff_for_leaks(
        round_diff_text,
        worktree_path=worktree_path,
        repo_path=repo_path,
        settings=settings,
        goal=goal,
    )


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


async def _prepare(
    run: FlowRun,
    task: dict[str, Any],
    *,
    goal: str | None,
    worktree_path: str | None,
    acceptance_criteria: str,
) -> FlowRun:
    settings = run.settings
    task_id = run.task_id
    run.goal = (goal or task.get("goal") or "").strip()
    meta = task.get("metadata") or {}

    # Frozen discussion snapshot validation & formatting (fail-closed before executing any role)
    raw_snapshot = meta.get("discussion_snapshot")
    expected_session_id = str(meta.get("session_id") or "").strip() or None
    run.error_kind = "invalid_input"
    validated_snapshot = validate_discussion_snapshot(
        raw_snapshot, expected_session_id=expected_session_id
    )
    run.error_kind = ""
    run.discussion_context = format_discussion_context(validated_snapshot)
    discussion_digest = (
        str(validated_snapshot.get("sha256") or "") if validated_snapshot else ""
    )
    if discussion_digest:
        merge_metadata(settings, task_id, {"discussion_digest": discussion_digest})
    run.exec_meta = {"discussion_digest": discussion_digest} if discussion_digest else {}

    run.roles = apply_role_overrides(run.roles, meta.get("roles"))
    for r_name in ROLES:
        ok_pol, reason_pol = _validate_role_policy(run.roles[r_name])
        if not ok_pol:
            run.error_kind = "invalid_config"
            raise SupervisorStateError(reason_pol)

    acceptance_criteria = acceptance_criteria or str(meta.get("acceptance_criteria") or "")
    run.repo_path = _canonical_path(task.get("repo_path", ""))

    # Frozen per-task project notes snapshot (computed once at task start,
    # stored in task metadata 'project_notes_snapshot' so retries/repairs reuse it).
    project_notes_snapshot = await run_blocking(
        _resolve_project_notes_snapshot, settings, task_id, meta, run.repo_path
    )
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before dispatch")
    run.project_notes_context = format_project_notes(project_notes_snapshot)

    # Resolve validation command definitions up front. Operator env/settings
    # specs win; otherwise the repository's owner-selected per-repo checks.
    run.val_specs = load_validation_commands(settings, repo_path=run.repo_path)
    raw_wp = task.get("worktree_path") or worktree_path or ""
    wp = _canonical_path(raw_wp) if raw_wp else ""
    if not wp:
        run.error_kind = "worktree_unavailable"
        wp = await run_blocking(create_worktree, settings, run.repo_path, task_id)
        run.error_kind = ""
    run.wp = _canonical_path(wp)

    task = get_task(settings, task_id) or {}
    if task.get("state") in ("cancelled", "interrupted"):
        raise SupervisorCancelledError("cancelled before dispatch")
    from_task_meta = task.get("metadata") or {}
    run.accepted_criteria = str(from_task_meta.get("acceptance_criteria") or acceptance_criteria)
    ok, reason = await run_blocking(validate_worktree, settings, run.repo_path, run.wp)
    if not ok:
        run.error_kind = "worktree_unavailable"
        raise SupervisorStateError(reason)
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before dispatch")

    # Verify availability for all CLI-bound roles before running stages.
    for role_name in ("analyst", "implementer", "reviewer"):
        cfg = run.roles[role_name]
        if cfg.location == "worktree":
            run.error_kind = "worktree_unavailable"
            _require_location(settings, cfg, run.wp)
            run.error_kind = ""
        executor = executors.get_executor(settings, cfg.executor)
        ok, reason = executor.available()
        if not ok:
            run.error_kind = "executor_unavailable"
            raise SupervisorStateError(f"{role_name} executor '{cfg.executor}' unavailable: {reason}")

    dispatch_task(settings, task_id, worktree_path=run.wp)
    run.base_identity = await run_blocking(target_identity, run.wp)
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before coordinator")
    return run


async def _run_coordinator(run: FlowRun) -> tuple[str, str]:
    settings = run.settings
    task_id = run.task_id
    coordinator_cfg = run.roles["coordinator"]
    if coordinator_cfg.executor != "chat":
        coordinator_available, coord_reason = executors.get_executor(
            settings, coordinator_cfg.executor
        ).available()
    else:
        coordinator_available, coord_reason = executors.get_executor(settings, "chat").available()

    # Coordinator (optional refinement). Failures degrade gracefully; cancellation does not.
    coordinator_summary = ""
    if coordinator_available:
        try:
            coord_executor = executors.get_executor(settings, coordinator_cfg.executor)
            prompt = coordinator_prompt(
                goal=run.goal,
                repo_path=run.repo_path,
                worktree_path=run.wp,
                accepted_criteria=run.accepted_criteria,
                discussion_context=run.discussion_context,
            )
            coord_ctx = ExecutionContext(
                task_id=task_id,
                repo_path=run.repo_path,
                worktree_path=run.wp,
                stage="coordinator",
                metadata=run.exec_meta,
            )
            coord_result = await _invoke_role_executor(
                coord_executor,
                role=coordinator_cfg,
                prompt=prompt,
                worktree_path=run.wp,
                timeout_seconds=min(run.timeout, 600),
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
        sha=run.base_identity["sha"],
        evidence_path="coordinator",
    )
    return coordinator_summary, coord_reason


async def _run_analyst(run: FlowRun, coordinator_summary: str) -> None:
    # Analyst (read-only; snapshot must remain identical to base_identity).
    settings = run.settings
    task_id = run.task_id
    base_sha = run.base_identity["sha"]
    analyst_cfg = run.roles["analyst"]
    analyst_executor = executors.get_executor(settings, analyst_cfg.executor)
    reading_guide = await run_blocking(build_reading_guide, run.wp, role="analyst")
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before analysis")

    prompt = analyst_prompt(
        goal=run.goal,
        repo_path=run.repo_path,
        worktree_path=run.wp,
        reading_guide=reading_guide,
        coordinator_summary=coordinator_summary,
        accepted_criteria=run.accepted_criteria,
        discussion_context=run.discussion_context,
        project_notes_context=run.project_notes_context,
    )
    analyst_ctx = ExecutionContext(
        task_id=task_id,
        repo_path=run.repo_path,
        worktree_path=run.wp,
        stage="analysis",
        metadata=run.exec_meta,
    )
    a_result = await _invoke_role_executor(
        analyst_executor,
        role=analyst_cfg,
        prompt=prompt,
        worktree_path=run.wp,
        timeout_seconds=run.timeout,
        task_id=task_id,
        context=analyst_ctx,
    )
    if a_result.cancelled or task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled during analysis")
    if not a_result.success:
        run.error_kind = _execution_error_kind(a_result) or "executor_error"
        raise SupervisorStateError(f"analysis failed: {a_result.error}")

    post_analysis_identity = await run_blocking(target_identity, run.wp)
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled after analysis")
    if (
        post_analysis_identity["sha"] != base_sha
        or post_analysis_identity["fingerprint"] != run.base_identity["fingerprint"]
    ):
        run.error_kind = "worktree_mutated"
        raise SupervisorStateError("worktree changed during analysis (rejected before implementation)")

    run.plan = a_result.output
    record_handoff(
        settings,
        task_id,
        from_role="analyst",
        to_role="implementer",
        summary=run.plan,
        sha=base_sha,
        evidence_path=a_result.evidence.get("evidence_path", ""),
    )


async def _implement(run: FlowRun) -> ExecutionResult | None:
    settings = run.settings
    task_id = run.task_id
    transition(settings, task_id, "implementing", stage="implementation")
    impl_cfg = run.roles["implementer"]
    impl_executor = executors.get_executor(settings, impl_cfg.executor)
    reading_guide = await run_blocking(build_reading_guide, run.wp, role="implementer")
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before implementation")

    prev_evidence_path: str | None = None
    if run.round_no > 0:
        prev = latest_acceptance(settings, task_id)
        if prev and not prev.get("passed"):
            prev_evidence_path = str(prev.get("evidence_path", ""))

    prompt = implementer_prompt(
        goal=run.goal,
        worktree_path=run.wp,
        plan=run.plan,
        reading_guide=reading_guide,
        round_no=run.round_no,
        issues=run.issues,
        prev_evidence_path=prev_evidence_path,
        discussion_context=run.discussion_context,
        project_notes_context=run.project_notes_context,
    )
    impl_ctx = ExecutionContext(
        task_id=task_id,
        repo_path=run.repo_path,
        worktree_path=run.wp,
        stage=f"implementation:{run.round_no}",
        metadata=run.exec_meta,
    )
    i_result = await _invoke_role_executor(
        impl_executor,
        role=impl_cfg,
        prompt=prompt,
        worktree_path=run.wp,
        timeout_seconds=run.timeout,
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
        return None
    return i_result


async def _validate(
    run: FlowRun, identity: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    # Separate supervisor-executed operator validation commands (pinned snapshot).
    executed_checks: list[dict[str, Any]] = []
    if run.val_specs:
        executed_checks = await run_operator_validations(
            run.settings,
            task_id=run.task_id,
            repo_path=run.repo_path,
            worktree_path=run.wp,
            expected_sha=identity["sha"],
            expected_fingerprint=identity["fingerprint"],
            metadata=run.exec_meta,
        )
        transition(
            run.settings,
            run.task_id,
            "reviewing",
            stage="review",
            current_sha=identity["sha"],
            fingerprint=identity["fingerprint"],
        )

    failed_validations = [c for c in executed_checks if not c.get("passed")]
    validation_issue_msgs = [
        f"operator validation failed: {c['name']} (exit {c['exit_code']}): "
        f"{(c.get('output') or 'non-zero exit')[:240]}"
        for c in failed_validations
    ]
    return executed_checks, failed_validations, validation_issue_msgs


async def _review(
    run: FlowRun,
    *,
    candidate_identity: dict[str, Any],
    implementer_summary: str,
    executed_checks: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, ExecutionResult | None, dict[str, Any], str, bool]:
    # Independent read-only reviewer with bounded format-retry loop.
    settings = run.settings
    task_id = run.task_id
    candidate_sha = candidate_identity["sha"]
    candidate_fp = candidate_identity["fingerprint"]
    review_identity = candidate_identity

    rev_cfg = run.roles["reviewer"]
    rev_executor = executors.get_executor(settings, rev_cfg.executor)
    uses_check_script = any(
        name == "check-script" or tuple(argv) == ("sh", "scripts/check.sh")
        for name, argv in run.val_specs
    )
    reviewer_prompt = await run_blocking(
        build_reviewer_prompt,
        goal=run.goal,
        worktree_path=run.wp,
        base_sha=run.base_identity["sha"],
        current_sha=candidate_sha,
        fingerprint=candidate_fp,
        analysis_plan=run.plan,
        implementer_summary=implementer_summary,
        acceptance_criteria=run.accepted_criteria,
        validation_results=executed_checks,
        discussion_context=run.discussion_context,
        project_notes=run.project_notes_context,
        uses_check_script=uses_check_script,
    )
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before review")

    rev_ctx = ExecutionContext(
        task_id=task_id,
        repo_path=run.repo_path,
        worktree_path=run.wp,
        stage=f"review:{run.round_no}",
        metadata=run.exec_meta,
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
            pre_retry_identity = await run_blocking(target_identity, run.wp)
            if task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled during review")
            if (
                pre_retry_identity["sha"] != candidate_sha
                or pre_retry_identity["fingerprint"] != candidate_fp
            ):
                run.error_kind = "worktree_mutated"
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
            worktree_path=run.wp,
            timeout_seconds=run.timeout,
            task_id=task_id,
            context=rev_ctx,
        )
        if r_result.cancelled or task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled during review")

        review_identity = await run_blocking(target_identity, run.wp)
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled during review")
        if review_identity["sha"] != candidate_sha or review_identity["fingerprint"] != candidate_fp:
            run.error_kind = "worktree_mutated"
            raise SupervisorStateError("code changed during review; reviewer violation")

        if not r_result.success:
            issue_reason = f"review executor failed: {r_result.error}"
            run.review_error_kind = _execution_error_kind(r_result) or "executor_error"
            break

        try:
            parsed = await run_blocking(
                parse_review_verdict,
                r_result.output,
                expected_sha=review_identity["sha"],
                expected_fingerprint=review_identity["fingerprint"],
                worktree_path=run.wp,
            )
            if task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled during review")
            break
        except ReviewEnvelopeError as exc:
            last_format_error = str(exc)
            last_raw_reply = r_result.output
            issue_reason = f"invalid review evidence: {exc}"
            if format_attempt >= REVIEW_FORMAT_MAX_RETRIES:
                review_format_exhausted = True
                break

    return parsed, r_result, review_identity, issue_reason, review_format_exhausted


def _record_leak_rejection(
    run: FlowRun,
    review_identity: dict[str, Any],
    executed_checks: list[dict[str, Any]],
    leak_issues: list[str],
) -> None:
    record_acceptance(
        run.settings,
        run.task_id,
        sha=review_identity["sha"],
        passed=False,
        issues=run.issues,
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
            if run.val_specs
            else "deterministic_leak_check"
        ),
        provenance_verified=False,
    )


def _fail_format_exhausted(
    run: FlowRun,
    review_identity: dict[str, Any],
    r_result: ExecutionResult,
    executed_checks: list[dict[str, Any]],
    validation_issue_msgs: list[str],
) -> dict[str, Any]:
    run.issues = [REVIEW_FORMAT_FAILED_REASON, *validation_issue_msgs]
    record_acceptance(
        run.settings,
        run.task_id,
        sha=review_identity["sha"],
        passed=False,
        issues=run.issues,
        evidence=r_result.output,
        evidence_path=r_result.evidence.get("evidence_path", ""),
        fingerprint=review_identity["fingerprint"],
        self_reported_checks=[],
        executed_checks=executed_checks,
        evidence_source=(
            "operator_validation+invalid_review"
            if run.val_specs
            else "reviewer_self_report"
        ),
        provenance_verified=False,
    )
    record_handoff(
        run.settings,
        run.task_id,
        from_role="reviewer",
        to_role="user",
        summary=REVIEW_FORMAT_FAILED_REASON,
        sha=review_identity["sha"],
        evidence_path=r_result.evidence.get("evidence_path", ""),
    )
    transition(
        run.settings,
        run.task_id,
        "failed",
        stage="review",
        error=REVIEW_FORMAT_FAILED_REASON,
        current_sha=review_identity["sha"],
        fingerprint=review_identity["fingerprint"],
        metadata={"error_kind": "review_format"},
    )
    return get_task(run.settings, run.task_id) or {}


def _advance_or_fail_repair(
    run: FlowRun,
    review_identity: dict[str, Any],
    failed_validations: list[dict[str, Any]],
) -> dict[str, Any] | None:
    run.round_no += 1
    if run.round_no > run.repairs:
        if not failed_validations and run.review_error_kind:
            repair_error_kind = run.review_error_kind
        elif failed_validations:
            repair_error_kind = "validation_failed"
        else:
            repair_error_kind = "review_rejected"
        transition(
            run.settings,
            run.task_id,
            "failed",
            stage="repair_limit_exceeded",
            error="max repair rounds exceeded; remaining issues reported",
            metadata={"error_kind": repair_error_kind},
        )
        record_handoff(
            run.settings,
            run.task_id,
            from_role="reviewer",
            to_role="user",
            summary="max repair rounds exceeded; remaining issues: " + "; ".join(run.issues),
            sha=review_identity["sha"],
        )
        return get_task(run.settings, run.task_id) or {}
    start_repair(run.settings, run.task_id, run.issues)
    return None


async def _finish_or_repair(
    run: FlowRun,
    decision: ReviewDecision,
    *,
    parsed: dict[str, Any] | None,
    r_result: ExecutionResult | None,
    review_identity: dict[str, Any],
    failed_validations: list[dict[str, Any]],
) -> dict[str, Any] | None:
    settings = run.settings
    task_id = run.task_id
    run.issues = list(decision.issues)

    if parsed is None:
        evidence = (
            r_result.output
            if (r_result and r_result.success)
            else (r_result.error if r_result else "")
        )
        evidence_path = (
            r_result.evidence.get("evidence_path", "")
            if (r_result and r_result.success)
            else ""
        )
    else:
        evidence = _build_review_evidence_json(
            decision.executed_checks,
            decision.self_reported_checks,
            parsed,
            expected_sha=review_identity["sha"],
        )
        evidence_path = r_result.evidence.get("evidence_path", "") if r_result else ""

    record_acceptance(
        settings,
        task_id,
        sha=review_identity["sha"],
        passed=decision.passed,
        issues=decision.issues,
        evidence=evidence,
        evidence_path=evidence_path,
        fingerprint=review_identity["fingerprint"],
        self_reported_checks=decision.self_reported_checks,
        executed_checks=decision.executed_checks,
        evidence_source=decision.evidence_source,
        provenance_verified=decision.provenance_verified,
    )

    if decision.next == "needs_validation":
        transition(
            settings,
            task_id,
            "waiting_user",
            stage="needs_validation",
            error=decision.issues[0],
            current_sha=review_identity["sha"],
            fingerprint=review_identity["fingerprint"],
            metadata={
                "validation_status": "needs_validation",
                "reviewer_verdict_passed": True,
                "provenance_verified": False,
            },
        )
        return get_task(settings, task_id) or {}

    if decision.next == "complete":
        final_identity = await run_blocking(target_identity, run.wp)
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled before completion")
        if (
            final_identity["sha"] != review_identity["sha"]
            or final_identity["fingerprint"] != review_identity["fingerprint"]
        ):
            run.error_kind = "worktree_mutated"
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

    return _advance_or_fail_repair(run, review_identity, failed_validations)


async def _run_round(run: FlowRun) -> dict[str, Any] | None:
    settings = run.settings
    task_id = run.task_id
    base_sha = run.base_identity["sha"]
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before implementation")
    run.review_error_kind = ""

    i_result = await _implement(run)
    if i_result is None:
        return get_task(settings, task_id) or {}

    new_identity = await run_blocking(target_identity, run.wp)
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled after implementation")
    candidate_sha = new_identity["sha"]
    candidate_fp = new_identity["fingerprint"]
    transition(
        settings,
        task_id,
        "reviewing",
        stage="validation" if run.val_specs else "review",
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

    executed_checks, failed_validations, validation_issue_msgs = await _validate(
        run, new_identity
    )
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before review")

    # Deterministic leak check before invoking the model reviewer:
    # any hit fails the round immediately without calling the model reviewer.
    leak_issues = await run_blocking(
        _scan_round_for_leaks,
        run.wp,
        base_sha=base_sha,
        repo_path=run.repo_path,
        settings=settings,
        goal=run.goal,
    )
    if task_cancelled(settings, task_id):
        raise SupervisorCancelledError("cancelled before review")
    if leak_issues:
        run.issues = [*leak_issues, *validation_issue_msgs]
        _record_leak_rejection(run, new_identity, executed_checks, leak_issues)
        return _advance_or_fail_repair(run, new_identity, failed_validations)

    parsed, r_result, review_identity, issue_reason, format_exhausted = await _review(
        run,
        candidate_identity=new_identity,
        implementer_summary=i_result.output,
        executed_checks=executed_checks,
    )
    if format_exhausted and r_result is not None:
        return _fail_format_exhausted(
            run, review_identity, r_result, executed_checks, validation_issue_msgs
        )

    decision = decide_review(
        parsed,
        has_validation=bool(run.val_specs),
        executed_checks=executed_checks,
        validation_issues=validation_issue_msgs,
        issue_reason=issue_reason,
        identity=review_identity,
    )
    return await _finish_or_repair(
        run,
        decision,
        parsed=parsed,
        r_result=r_result,
        review_identity=review_identity,
        failed_validations=failed_validations,
    )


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

    run = FlowRun(
        settings=settings,
        task_id=task_id,
        roles=load_roles(settings),
        timeout=task_timeout(settings),
        repairs=max_repairs if max_repairs is not None else max_repair_rounds(settings),
    )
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

        run = await _prepare(
            run,
            task,
            goal=goal,
            worktree_path=worktree_path,
            acceptance_criteria=acceptance_criteria,
        )
        coordinator_summary, _ = await _run_coordinator(run)
        await _run_analyst(run, coordinator_summary)

        while True:
            done = await _run_round(run)
            if done is not None:
                return done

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
                err_kind = "lock_error" if isinstance(exc, SupervisorLockError) else run.error_kind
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
