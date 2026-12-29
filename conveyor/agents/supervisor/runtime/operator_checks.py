from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

from .models import (
    ExecutionContext,
    RoleConfig,
    SupervisorCancelledError,
    SupervisorStateError,
    execution_context_scope,
)
from .roles import (
    task_timeout,
)
from .snapshot import (
    target_identity,
)
from .store import (
    _canonical_path,
)
from .task_reads import (
    task_cancelled,
)
from . import spawn

log = logging.getLogger("agent_supervisor")

def load_validation_commands(
    settings: Any, repo_path: str | None = None
) -> list[tuple[str, tuple[str, ...]]]:
    """Load validation command specs.

    Precedence:
      1. Operator env/settings specs win unchanged (operator config always wins).
      2. Otherwise, when ``repo_path`` is given, return the repository's stored
         per-repo specs (owner-selected IDs resolved to server-detected argv).

    Never reads argv from task metadata or browser-controllable payloads; the
    browser only selects IDs of server-detected candidates.
    """
    raw = getattr(settings, "agent_supervisor_validation_commands", ()) or ()
    if not isinstance(raw, (list, tuple)):
        raise SupervisorStateError("agent_supervisor_validation_commands must be a sequence of (name, argv) pairs")
    specs: list[tuple[str, tuple[str, ...]]] = []
    for idx, entry in enumerate(raw):
        name = ""
        argv: Any = None
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            argv = entry.get("argv")
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            name = str(entry[0] or "").strip()
            argv = entry[1]
        if (
            not name
            or not isinstance(argv, (list, tuple))
            or not argv
            or any(not isinstance(a, str) or not a for a in argv)
        ):
            raise SupervisorStateError(
                f"invalid operator validation command specification at index {idx}"
            )
        specs.append((name, tuple(argv)))
    if specs:
        return specs
    if repo_path:
        # Lazy import avoids an agent_supervisor <-> supervisor_service cycle.
        from conveyor.agents import supervisor_validation

        return supervisor_validation.load_repo_validation_specs(settings, repo_path)
    return specs


def validation_timeout(settings: Any) -> int:
    try:
        val = int(getattr(settings, "agent_supervisor_validation_timeout_seconds", 300) or 300)
        return max(1, min(val, task_timeout(settings)))
    except (TypeError, ValueError):
        return min(300, task_timeout(settings))


def _parse_raw_validation_output(stdout: str) -> tuple[str, dict[str, Any]]:
    return stdout, {"is_error": False, "subtype": "operator_validation"}


async def run_operator_validations(
    settings: Any,
    *,
    task_id: str,
    repo_path: str,
    worktree_path: str,
    expected_sha: str,
    expected_fingerprint: str,
    timeout_seconds: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Execute bounded operator-configured validation commands in isolated
    process groups and verify that the target worktree snapshot stays pinned."""
    specs = load_validation_commands(settings, repo_path=repo_path)
    if not specs:
        return []
    canon_wp = _canonical_path(worktree_path)
    per_cmd_timeout = timeout_seconds if timeout_seconds is not None else validation_timeout(settings)
    val_role = RoleConfig(
        name="validator",
        executor="operator-validation",
        model=None,
        tools=["read"],
        location="worktree",
    )
    results: list[dict[str, Any]] = []
    for check_name, check_argv in specs:
        if task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled before operator validation command")
        pre_ident = target_identity(canon_wp)
        if pre_ident["sha"] != expected_sha or pre_ident["fingerprint"] != expected_fingerprint:
            raise SupervisorStateError(
                f"worktree content changed before validation command {check_name!r}; snapshot pin violated"
            )
        ctx = ExecutionContext(
            task_id=task_id,
            repo_path=repo_path,
            worktree_path=canon_wp,
            stage=f"validation:{check_name}",
            metadata=dict(metadata or {}),
        )
        with execution_context_scope(ctx):
            res = await spawn._spawn_cli(
                settings,
                role=val_role,
                prompt=f"operator-validation:{check_name}",
                worktree_path=canon_wp,
                timeout_seconds=per_cmd_timeout,
                argv_builder=lambda _r, _cwd, _argv=check_argv: list(_argv),
                executors="operator-validation",
                parser=_parse_raw_validation_output,
                task_id=task_id,
                context=ctx,
                pass_stdin=False,
                allow_empty_output=True,
            )
        if res.cancelled or task_cancelled(settings, task_id):
            raise SupervisorCancelledError("cancelled during operator validation command")
        post_ident = target_identity(canon_wp)
        if post_ident["sha"] != expected_sha or post_ident["fingerprint"] != expected_fingerprint:
            raise SupervisorStateError(
                f"validation command {check_name!r} mutated worktree content; snapshot pin violated"
            )
        out_parts = [
            p for p in (
                res.evidence.get("stdout_excerpt", "").strip(),
                res.evidence.get("stderr_excerpt", "").strip(),
                res.error.strip() if not res.success else "",
            ) if p
        ]
        combined_output = truncate("\n".join(out_parts), 4000)
        rc = res.evidence.get("return_code")
        # Python's unittest exits 0 even when discovery found no tests. Treat
        # an empty suite as a failed check, not evidence that code was tested.
        no_unittest_tests = (
            len(check_argv) >= 4
            and tuple(check_argv[1:4]) == ("-m", "unittest", "discover")
            and re.search(r"(?m)^Ran 0 tests?\b", combined_output) is not None
        )
        if no_unittest_tests:
            combined_output = truncate(combined_output + "\n未发现任何 unittest 测试，检查未通过。", 4000)
        is_check_script = check_name == "check-script" or tuple(check_argv) == ("sh", "scripts/check.sh")
        missing_check_script = is_check_script and not (Path(canon_wp) / "scripts" / "check.sh").is_file()
        if missing_check_script:
            combined_output = "还没有 scripts/check.sh"
        results.append({
            "name": check_name,
            "argv": list(check_argv),
            "command": " ".join(check_argv),
            "exit_code": int(rc) if isinstance(rc, int) else -1,
            "passed": bool(res.success and rc == 0 and not no_unittest_tests and not missing_check_script),
            "output": combined_output,
            "execution_id": res.execution_id,
            "evidence_path": str(res.evidence.get("evidence_path") or ""),
            "target_sha": post_ident["sha"],
            "target_fingerprint": post_ident["fingerprint"],
        })
    return results
