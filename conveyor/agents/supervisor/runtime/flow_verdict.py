from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .review import REVIEW_INVALID_ISSUES_DEFAULT

NEEDS_VALIDATION_MSG = (
    "operator validation commands not configured; "
    "awaiting operator validation before completion"
)


@dataclass
class ReviewDecision:
    passed: bool
    issues: list[str]
    evidence_source: str
    provenance_verified: bool
    self_reported_checks: list[dict[str, Any]]
    executed_checks: list[dict[str, Any]]
    next: Literal["complete", "needs_validation", "repair"]


def decide_review(
    parsed: dict[str, Any] | None,
    *,
    has_validation: bool,
    executed_checks: Sequence[dict[str, Any]],
    validation_issues: Sequence[str],
    issue_reason: str,
    identity: dict[str, Any],
) -> ReviewDecision:
    """Turn a parsed reviewer verdict and operator check results into a decision."""
    checks_list = list(executed_checks)
    if parsed is None:
        return ReviewDecision(
            passed=False,
            issues=[issue_reason or REVIEW_INVALID_ISSUES_DEFAULT, *validation_issues],
            evidence_source=(
                "operator_validation+invalid_review"
                if has_validation
                else "reviewer_self_report"
            ),
            provenance_verified=False,
            self_reported_checks=[],
            executed_checks=checks_list,
            next="repair",
        )

    reviewer_checks = list(parsed.get("checks") or [])
    if not has_validation:
        # No operator validation commands configured: NEVER fabricate 'completed'.
        if not parsed["passed"]:
            return ReviewDecision(
                passed=False,
                issues=list(parsed.get("issues") or []),
                evidence_source="reviewer_self_report",
                provenance_verified=False,
                self_reported_checks=reviewer_checks,
                executed_checks=[],
                next="repair",
            )
        return ReviewDecision(
            passed=False,
            issues=[NEEDS_VALIDATION_MSG],
            evidence_source="unverified_no_operator_validation",
            provenance_verified=False,
            self_reported_checks=reviewer_checks,
            executed_checks=[],
            next="needs_validation",
        )

    # Stored provenance_verified checks target/execution matching without requiring
    # c['passed']; effective pass requires both matching and every check passing.
    target_matched = bool(checks_list) and all(
        c.get("target_sha") == identity["sha"]
        and c.get("target_fingerprint") == identity["fingerprint"]
        and bool(c.get("execution_id"))
        for c in checks_list
    )
    all_passed = all(c.get("passed") for c in checks_list)
    effective_passed = bool(parsed["passed"]) and target_matched and all_passed
    if effective_passed:
        issues: list[str] = []
    else:
        issues = [*list(parsed.get("issues") or []), *validation_issues]
        if not issues:
            issues = ["validation provenance check did not pass"]

    return ReviewDecision(
        passed=effective_passed,
        issues=issues,
        evidence_source="operator_validation+independent_review",
        provenance_verified=target_matched,
        self_reported_checks=reviewer_checks,
        executed_checks=checks_list,
        next="complete" if effective_passed else "repair",
    )
