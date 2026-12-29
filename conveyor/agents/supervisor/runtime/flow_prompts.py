from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .models import ROLES, RoleConfig


def apply_role_overrides(
    roles: dict[str, RoleConfig], overrides: Any
) -> dict[str, RoleConfig]:
    """Return a copy of roles with validated metadata['roles'] overrides applied."""
    updated = dict(roles)
    if not isinstance(overrides, dict):
        return updated
    for name, cfg_json in overrides.items():
        if name in ROLES and isinstance(cfg_json, dict):
            base_r = updated[name]
            exec_over = str(cfg_json.get("executor") or base_r.executor).strip()
            default_m = (
                base_r.model if exec_over.lower() == base_r.executor.lower() else None
            )
            model_over = (
                cfg_json.get("model")
                if "model" in cfg_json
                and isinstance(cfg_json.get("model"), (str, type(None)))
                else default_m
            )
            updated[name] = RoleConfig(
                name=name,
                executor=exec_over,
                model=model_over,
                tools=list(base_r.tools),
                location=base_r.location,
            )
    return updated


def coordinator_prompt(
    *,
    goal: str,
    repo_path: str,
    worktree_path: str,
    accepted_criteria: str = "",
    discussion_context: str = "",
) -> str:
    prompt = (
        "You are the coordinator. Translate the operator goal into a precise "
        "engineering statement of work, and refine acceptance criteria.\n"
        f"Goal: {goal}\n"
        f"Repository: {repo_path}\n"
        f"Worktree: {worktree_path}\n"
    )
    if accepted_criteria:
        prompt += f"Operator criteria:\n{accepted_criteria}\n"
    if discussion_context:
        prompt += f"\n{discussion_context}\n"
    return prompt


def analyst_prompt(
    *,
    goal: str,
    repo_path: str,
    worktree_path: str,
    reading_guide: str = "",
    coordinator_summary: str = "",
    accepted_criteria: str = "",
    discussion_context: str = "",
    project_notes_context: str = "",
) -> str:
    prompt = (
        "You are the analyst. Inspect the real repository under the current worktree.\n"
        "Read the relevant code and constraints. Produce a concrete implementation plan, "
        "impact scope, and explicit acceptance criteria based on the current content.\n"
        "Do not modify any files: you have read-only access and will be audited against this."
    )
    if reading_guide:
        prompt += f"\n{reading_guide}\n"
    if coordinator_summary:
        prompt += f"\nCoordinator refinement:\n{coordinator_summary}\n"
    if accepted_criteria:
        prompt += f"\nOperator acceptance criteria: {accepted_criteria}\n"
    if discussion_context:
        prompt += f"\n{discussion_context}\n"
    if project_notes_context:
        prompt += f"\n{project_notes_context}\n"
    prompt += (
        f"\nGoal: {goal}\n"
        f"Repository: {repo_path}\n"
        f"Worktree: {worktree_path}\n"
    )
    return prompt


def implementer_prompt(
    *,
    goal: str,
    worktree_path: str,
    plan: str,
    reading_guide: str = "",
    round_no: int = 0,
    issues: Sequence[str] = (),
    prev_evidence_path: str | None = None,
    discussion_context: str = "",
    project_notes_context: str = "",
) -> str:
    prompt = "You are the implementer.\n"
    if reading_guide:
        prompt += f"{reading_guide}\n"
    prompt += (
        f"Goal: {goal}\n"
        f"Worktree: {worktree_path}\n"
        f"Analysis plan:\n{plan}\n"
        "Implement the changes, run the appropriate checks, and commit them "
        "(do not amend unrelated history). Return a concise change summary as "
        "plain text; include files changed, tests added, and the commit SHA."
    )
    if round_no > 0:
        if issues:
            prompt += "\nPrevious review/validation issues to fix:\n" + "\n".join(
                f"- {i}" for i in issues
            )
        if prev_evidence_path is not None:
            prompt += "\nPrevious review evidence path: " + prev_evidence_path
    if discussion_context:
        prompt += f"\n{discussion_context}\n"
    if project_notes_context:
        prompt += f"\n{project_notes_context}\n"
    return prompt
