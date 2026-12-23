from __future__ import annotations

import unittest

from conveyor.agents.supervisor.runtime.flow_prompts import (
    analyst_prompt,
    apply_role_overrides,
    coordinator_prompt,
    implementer_prompt,
)
from conveyor.agents.supervisor.runtime.models import RoleConfig


class FlowPromptsTests(unittest.TestCase):
    def test_coordinator_prompt_minimal(self) -> None:
        actual = coordinator_prompt(
            goal="fix bug",
            repo_path="/repo",
            worktree_path="/wt",
        )
        expected = (
            "You are the coordinator. Translate the operator goal into a precise "
            "engineering statement of work, and refine acceptance criteria.\n"
            "Goal: fix bug\n"
            "Repository: /repo\n"
            "Worktree: /wt\n"
        )
        self.assertEqual(actual, expected)

    def test_coordinator_prompt_all_parts(self) -> None:
        actual = coordinator_prompt(
            goal="fix bug",
            repo_path="/repo",
            worktree_path="/wt",
            accepted_criteria="tests pass",
            discussion_context="DISCUSSION:\n- agree",
        )
        expected = (
            "You are the coordinator. Translate the operator goal into a precise "
            "engineering statement of work, and refine acceptance criteria.\n"
            "Goal: fix bug\n"
            "Repository: /repo\n"
            "Worktree: /wt\n"
            "Operator criteria:\ntests pass\n"
            "\nDISCUSSION:\n- agree\n"
        )
        self.assertEqual(actual, expected)

    def test_analyst_prompt_minimal(self) -> None:
        actual = analyst_prompt(
            goal="fix bug",
            repo_path="/repo",
            worktree_path="/wt",
        )
        expected = (
            "You are the analyst. Inspect the real repository under the current worktree.\n"
            "Read the relevant code and constraints. Produce a concrete implementation plan, "
            "impact scope, and explicit acceptance criteria based on the current content.\n"
            "Do not modify any files: you have read-only access and will be audited against this."
            "\nGoal: fix bug\n"
            "Repository: /repo\n"
            "Worktree: /wt\n"
        )
        self.assertEqual(actual, expected)

    def test_analyst_prompt_all_parts(self) -> None:
        actual = analyst_prompt(
            goal="fix bug",
            repo_path="/repo",
            worktree_path="/wt",
            reading_guide="GUIDE: read a.py",
            coordinator_summary="refined scope",
            accepted_criteria="tests pass",
            discussion_context="DISCUSSION:\n- agree",
            project_notes_context="NOTES:\n- keep API",
        )
        expected = (
            "You are the analyst. Inspect the real repository under the current worktree.\n"
            "Read the relevant code and constraints. Produce a concrete implementation plan, "
            "impact scope, and explicit acceptance criteria based on the current content.\n"
            "Do not modify any files: you have read-only access and will be audited against this."
            "\nGUIDE: read a.py\n"
            "\nCoordinator refinement:\nrefined scope\n"
            "\nOperator acceptance criteria: tests pass\n"
            "\nDISCUSSION:\n- agree\n"
            "\nNOTES:\n- keep API\n"
            "\nGoal: fix bug\n"
            "Repository: /repo\n"
            "Worktree: /wt\n"
        )
        self.assertEqual(actual, expected)

    def test_implementer_prompt_minimal(self) -> None:
        actual = implementer_prompt(
            goal="fix bug",
            worktree_path="/wt",
            plan="1. edit a.py",
        )
        expected = (
            "You are the implementer.\n"
            "Goal: fix bug\n"
            "Worktree: /wt\n"
            "Analysis plan:\n1. edit a.py\n"
            "Implement the changes, run the appropriate checks, and commit them "
            "(do not amend unrelated history). Return a concise change summary as "
            "plain text; include files changed, tests added, and the commit SHA."
        )
        self.assertEqual(actual, expected)

    def test_implementer_prompt_all_parts(self) -> None:
        actual = implementer_prompt(
            goal="fix bug",
            worktree_path="/wt",
            plan="1. edit a.py",
            reading_guide="GUIDE: edit a.py",
            round_no=1,
            issues=["lint failed", "missing test"],
            prev_evidence_path="/ev/r0.json",
            discussion_context="DISCUSSION:\n- agree",
            project_notes_context="NOTES:\n- keep API",
        )
        expected = (
            "You are the implementer.\n"
            "GUIDE: edit a.py\n"
            "Goal: fix bug\n"
            "Worktree: /wt\n"
            "Analysis plan:\n1. edit a.py\n"
            "Implement the changes, run the appropriate checks, and commit them "
            "(do not amend unrelated history). Return a concise change summary as "
            "plain text; include files changed, tests added, and the commit SHA."
            "\nPrevious review/validation issues to fix:\n"
            "- lint failed\n"
            "- missing test"
            "\nPrevious review evidence path: /ev/r0.json"
            "\nDISCUSSION:\n- agree\n"
            "\nNOTES:\n- keep API\n"
        )
        self.assertEqual(actual, expected)

    def test_implementer_prompt_empty_prev_evidence_path_included_on_repair(self) -> None:
        actual = implementer_prompt(
            goal="fix bug",
            worktree_path="/wt",
            plan="1. edit a.py",
            round_no=2,
            issues=[],
            prev_evidence_path="",
        )
        self.assertTrue(actual.endswith("\nPrevious review evidence path: "))

    def test_implementer_prompt_round_zero_skips_repair_context(self) -> None:
        actual = implementer_prompt(
            goal="fix bug",
            worktree_path="/wt",
            plan="1. edit a.py",
            round_no=0,
            issues=["ignored"],
            prev_evidence_path="/ev/ignored.json",
        )
        self.assertNotIn("Previous review", actual)


class ApplyRoleOverridesTests(unittest.TestCase):
    def _base_roles(self) -> dict[str, RoleConfig]:
        return {
            "coordinator": RoleConfig("coordinator", "chat", "chat-model", ["read"], "control_plane"),
            "analyst": RoleConfig("analyst", "claude", "opus", ["read"], "worktree"),
            "implementer": RoleConfig("implementer", "claude", "sonnet", ["read", "write"], "worktree"),
            "reviewer": RoleConfig("reviewer", "codex", "o3", ["read"], "worktree"),
        }

    def test_change_of_executor_drops_default_model(self) -> None:
        base = self._base_roles()
        updated = apply_role_overrides(base, {"analyst": {"executor": "codex"}})
        self.assertEqual(updated["analyst"].executor, "codex")
        self.assertIsNone(updated["analyst"].model)
        self.assertEqual(updated["analyst"].tools, ["read"])
        self.assertEqual(updated["analyst"].location, "worktree")
        # Pure: original dict and RoleConfig are untouched.
        self.assertEqual(base["analyst"].executor, "claude")
        self.assertEqual(base["analyst"].model, "opus")

    def test_same_executor_keeps_default_model(self) -> None:
        base = self._base_roles()
        updated = apply_role_overrides(base, {"analyst": {"executor": "CLAUDE"}})
        self.assertEqual(updated["analyst"].executor, "CLAUDE")
        self.assertEqual(updated["analyst"].model, "opus")

    def test_explicit_model_and_none_override(self) -> None:
        base = self._base_roles()
        updated = apply_role_overrides(
            base,
            {
                "analyst": {"executor": "codex", "model": "o4-mini"},
                "implementer": {"model": None},
            },
        )
        self.assertEqual(updated["analyst"].model, "o4-mini")
        self.assertIsNone(updated["implementer"].model)

    def test_unknown_role_is_ignored(self) -> None:
        base = self._base_roles()
        updated = apply_role_overrides(base, {"planner": {"executor": "codex"}})
        self.assertEqual(updated, base)

    def test_bad_types_are_ignored(self) -> None:
        base = self._base_roles()
        for bad in (None, "codex", ["analyst"], 42):
            with self.subTest(overrides=bad):
                self.assertEqual(apply_role_overrides(base, bad), base)

        updated = apply_role_overrides(
            base,
            {
                "analyst": "codex",
                "implementer": {"executor": "claude", "model": 123},
                "reviewer": {"executor": "claude", "model": True},
            },
        )
        self.assertEqual(updated["analyst"], base["analyst"])
        self.assertEqual(updated["implementer"].model, "sonnet")
        self.assertIsNone(updated["reviewer"].model)


if __name__ == "__main__":
    unittest.main()
