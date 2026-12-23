from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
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
    REVIEW_INVALID_ISSUES_DEFAULT,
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
from .tasks import (
    dispatch_task,
    get_task,
    latest_acceptance,
    merge_metadata,
    record_acceptance,
    record_handoff,
    start_repair,
    task_cancelled,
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
        project_notes_snapshot = await run_blocking(
            _resolve_project_notes_snapshot, settings, task_id, meta, repo_path
        )
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled before dispatch")
        project_notes_context = format_project_notes(project_notes_snapshot)

        # Resolve validation command definitions up front. Operator env/settings
        # specs win; otherwise the repository's owner-selected per-repo checks.
        val_specs = load_validation_commands(settings, repo_path=repo_path)
        raw_wp = task.get("worktree_path") or worktree_path or ""
        wp = _canonical_path(raw_wp) if raw_wp else ""
        if not wp:
            flow_error_kind = "worktree_unavailable"
            wp = await run_blocking(create_worktree, settings, repo_path, task_id)
            flow_error_kind = ""
        wp = _canonical_path(wp)

        task = get_task(settings, task_id) or {}
        if task.get("state") in ("cancelled", "interrupted"):
            raise SupervisorCancelledError("cancelled before dispatch")
        from_task_meta = task.get("metadata") or {}
        accepted_criteria = str(from_task_meta.get("acceptance_criteria") or acceptance_criteria)
        ok, reason = await run_blocking(validate_worktree, settings, repo_path, wp)
        if not ok:
            flow_error_kind = "worktree_unavailable"
            raise SupervisorStateError(reason)
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled before dispatch")

        # Verify availability for all CLI-bound roles before running stages.
        for role_name in ("analyst", "implementer", "reviewer"):
            cfg = roles[role_name]
            if cfg.location == "worktree":
                flow_error_kind = "worktree_unavailable"
                _require_location(settings, cfg, wp)
                flow_error_kind = ""
            executor = executors.get_executor(settings, cfg.executor)
            ok, reason = executor.available()
            if not ok:
                flow_error_kind = "executor_unavailable"
                raise SupervisorStateError(f"{role_name} executor '{cfg.executor}' unavailable: {reason}")

        coordinator_cfg = roles["coordinator"]
        if coordinator_cfg.executor != "chat":
            coordinator_available, coord_reason = executors.get_executor(settings, coordinator_cfg.executor).available()
        else:
            coordinator_available, coord_reason = executors.get_executor(settings, "chat").available()

        task = dispatch_task(settings, task_id, worktree_path=wp)
        base_identity = await run_blocking(target_identity, wp)
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled before coordinator")
        base_sha = base_identity["sha"]

        # Coordinator (optional refinement). Failures degrade gracefully; cancellation does not.
        coordinator_summary = ""
        if coordinator_available:
            try:
                coord_executor = executors.get_executor(settings, coordinator_cfg.executor)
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
        analyst_executor = executors.get_executor(settings, analyst_cfg.executor)
        analysis_prompt = (
            "You are the analyst. Inspect the real repository under the current worktree.\n"
            "Read the relevant code and constraints. Produce a concrete implementation plan, "
            "impact scope, and explicit acceptance criteria based on the current content.\n"
            "Do not modify any files: you have read-only access and will be audited against this."
        )
        reading_guide = await run_blocking(build_reading_guide, wp, role="analyst")
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled before analysis")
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

        post_analysis_identity = await run_blocking(target_identity, wp)
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled after analysis")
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
            impl_executor = executors.get_executor(settings, impl_cfg.executor)
            impl_prompt = (
                "You are the implementer.\n"
            )
            reading_guide = await run_blocking(build_reading_guide, wp, role="implementer")
            if task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled before implementation")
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

            new_identity = await run_blocking(target_identity, wp)
            if task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled after implementation")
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
            leak_issues = await run_blocking(
                _scan_round_for_leaks,
                wp,
                base_sha=base_sha,
                repo_path=repo_path,
                settings=settings,
                goal=goal,
            )
            if task_cancelled(settings, task_id):
                raise SupervisorCancelledError("cancelled before review")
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
                rev_executor = executors.get_executor(settings, rev_cfg.executor)
                uses_check_script = any(
                    name == "check-script" or tuple(argv) == ("sh", "scripts/check.sh")
                    for name, argv in val_specs
                )
                reviewer_prompt = await run_blocking(
                    build_reviewer_prompt,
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
                if task_cancelled(settings, task_id):
                    raise SupervisorCancelledError("cancelled before review")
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
                        pre_retry_identity = await run_blocking(target_identity, wp)
                        if task_cancelled(settings, task_id):
                            raise SupervisorCancelledError("cancelled during review")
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

                    review_identity = await run_blocking(target_identity, wp)
                    if task_cancelled(settings, task_id):
                        raise SupervisorCancelledError("cancelled during review")
                    if review_identity["sha"] != candidate_sha or review_identity["fingerprint"] != candidate_fp:
                        flow_error_kind = "worktree_mutated"
                        raise SupervisorStateError("code changed during review; reviewer violation")

                    if not r_result.success:
                        issue_reason = f"review executor failed: {r_result.error}"
                        last_review_error_kind = _execution_error_kind(r_result) or "executor_error"
                        break

                    try:
                        parsed = await run_blocking(
                            parse_review_verdict,
                            r_result.output,
                            expected_sha=review_identity["sha"],
                            expected_fingerprint=review_identity["fingerprint"],
                            worktree_path=wp,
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
                        final_identity = await run_blocking(target_identity, wp)
                        if task_cancelled(settings, task_id):
                            raise SupervisorCancelledError("cancelled before completion")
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
