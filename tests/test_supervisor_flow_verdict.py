from __future__ import annotations

import unittest
from typing import Any

from conveyor.agents.supervisor.runtime.flow_verdict import (
    NEEDS_VALIDATION_MSG,
    ReviewDecision,
    decide_review,
)
from conveyor.agents.supervisor.runtime.review import REVIEW_INVALID_ISSUES_DEFAULT

IDENTITY = {"sha": "a" * 40, "fingerprint": "f" * 64}


def _check(
    *,
    name: str = "unit",
    passed: bool = True,
    target_sha: str | None = None,
    target_fingerprint: str | None = None,
    execution_id: str | None = "exec-1",
) -> dict[str, Any]:
    return {
        "name": name,
        "passed": passed,
        "target_sha": IDENTITY["sha"] if target_sha is None else target_sha,
        "target_fingerprint": (
            IDENTITY["fingerprint"] if target_fingerprint is None else target_fingerprint
        ),
        "execution_id": execution_id,
    }


def _parsed(
    *,
    passed: bool,
    issues: list[str] | None = None,
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "passed": passed,
        "issues": [] if issues is None else issues,
        "checks": [] if checks is None else checks,
    }


class DecideReviewTests(unittest.TestCase):
    def test_table(self) -> None:
        self_checks = [{"cmd": "pytest", "passed": True}]
        val_issue = "operator validation failed: unit (exit 1): boom"

        cases: list[tuple[str, dict[str, Any], ReviewDecision]] = [
            (
                "no parsed review without operator checks",
                dict(
                    parsed=None,
                    has_validation=False,
                    executed_checks=[],
                    validation_issues=[],
                    issue_reason="review executor failed: timeout",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["review executor failed: timeout"],
                    evidence_source="reviewer_self_report",
                    provenance_verified=False,
                    self_reported_checks=[],
                    executed_checks=[],
                    next="repair",
                ),
            ),
            (
                "no parsed review without operator checks uses default issue",
                dict(
                    parsed=None,
                    has_validation=False,
                    executed_checks=[],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=[REVIEW_INVALID_ISSUES_DEFAULT],
                    evidence_source="reviewer_self_report",
                    provenance_verified=False,
                    self_reported_checks=[],
                    executed_checks=[],
                    next="repair",
                ),
            ),
            (
                "no parsed review with operator checks",
                dict(
                    parsed=None,
                    has_validation=True,
                    executed_checks=[_check(passed=False)],
                    validation_issues=[val_issue],
                    issue_reason="invalid review evidence: bad json",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["invalid review evidence: bad json", val_issue],
                    evidence_source="operator_validation+invalid_review",
                    provenance_verified=False,
                    self_reported_checks=[],
                    executed_checks=[_check(passed=False)],
                    next="repair",
                ),
            ),
            (
                "reviewer rejects without operator checks",
                dict(
                    parsed=_parsed(passed=False, issues=["missing test"], checks=self_checks),
                    has_validation=False,
                    executed_checks=[],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["missing test"],
                    evidence_source="reviewer_self_report",
                    provenance_verified=False,
                    self_reported_checks=self_checks,
                    executed_checks=[],
                    next="repair",
                ),
            ),
            (
                "reviewer passes without operator checks never completes",
                dict(
                    parsed=_parsed(passed=True, issues=[], checks=self_checks),
                    has_validation=False,
                    executed_checks=[],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=[NEEDS_VALIDATION_MSG],
                    evidence_source="unverified_no_operator_validation",
                    provenance_verified=False,
                    self_reported_checks=self_checks,
                    executed_checks=[],
                    next="needs_validation",
                ),
            ),
            (
                "all checks pass on right sha and fingerprint",
                dict(
                    parsed=_parsed(passed=True, issues=[], checks=self_checks),
                    has_validation=True,
                    executed_checks=[_check(passed=True)],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=True,
                    issues=[],
                    evidence_source="operator_validation+independent_review",
                    provenance_verified=True,
                    self_reported_checks=self_checks,
                    executed_checks=[_check(passed=True)],
                    next="complete",
                ),
            ),
            (
                "one failed check keeps provenance_verified true",
                dict(
                    parsed=_parsed(passed=True, issues=[], checks=self_checks),
                    has_validation=True,
                    executed_checks=[
                        _check(name="lint", passed=True),
                        _check(name="unit", passed=False),
                    ],
                    validation_issues=[val_issue],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=[val_issue],
                    evidence_source="operator_validation+independent_review",
                    provenance_verified=True,
                    self_reported_checks=self_checks,
                    executed_checks=[
                        _check(name="lint", passed=True),
                        _check(name="unit", passed=False),
                    ],
                    next="repair",
                ),
            ),
            (
                "check on another sha",
                dict(
                    parsed=_parsed(passed=True, issues=[], checks=self_checks),
                    has_validation=True,
                    executed_checks=[_check(passed=True, target_sha="b" * 40)],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["validation provenance check did not pass"],
                    evidence_source="operator_validation+independent_review",
                    provenance_verified=False,
                    self_reported_checks=self_checks,
                    executed_checks=[_check(passed=True, target_sha="b" * 40)],
                    next="repair",
                ),
            ),
            (
                "check on another fingerprint",
                dict(
                    parsed=_parsed(passed=True, issues=[], checks=self_checks),
                    has_validation=True,
                    executed_checks=[_check(passed=True, target_fingerprint="0" * 64)],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["validation provenance check did not pass"],
                    evidence_source="operator_validation+independent_review",
                    provenance_verified=False,
                    self_reported_checks=self_checks,
                    executed_checks=[_check(passed=True, target_fingerprint="0" * 64)],
                    next="repair",
                ),
            ),
            (
                "check with no execution_id",
                dict(
                    parsed=_parsed(passed=True, issues=[], checks=self_checks),
                    has_validation=True,
                    executed_checks=[_check(passed=True, execution_id="")],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["validation provenance check did not pass"],
                    evidence_source="operator_validation+independent_review",
                    provenance_verified=False,
                    self_reported_checks=self_checks,
                    executed_checks=[_check(passed=True, execution_id="")],
                    next="repair",
                ),
            ),
            (
                "empty executed checks with validation configured",
                dict(
                    parsed=_parsed(passed=True, issues=[], checks=self_checks),
                    has_validation=True,
                    executed_checks=[],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["validation provenance check did not pass"],
                    evidence_source="operator_validation+independent_review",
                    provenance_verified=False,
                    self_reported_checks=self_checks,
                    executed_checks=[],
                    next="repair",
                ),
            ),
            (
                "reviewer rejects with empty issues and passing checks",
                dict(
                    parsed=_parsed(passed=False, issues=[], checks=self_checks),
                    has_validation=True,
                    executed_checks=[_check(passed=True)],
                    validation_issues=[],
                    issue_reason="",
                ),
                ReviewDecision(
                    passed=False,
                    issues=["validation provenance check did not pass"],
                    evidence_source="operator_validation+independent_review",
                    provenance_verified=True,
                    self_reported_checks=self_checks,
                    executed_checks=[_check(passed=True)],
                    next="repair",
                ),
            ),
        ]

        for label, kwargs, expected in cases:
            with self.subTest(label=label):
                actual = decide_review(**kwargs, identity=IDENTITY)
                self.assertEqual(actual, expected)
                if label == "reviewer passes without operator checks never completes":
                    self.assertNotEqual(actual.next, "complete")
                if label == "reviewer rejects with empty issues and passing checks":
                    self.assertTrue(actual.issues)


if __name__ == "__main__":
    unittest.main()
