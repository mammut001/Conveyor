from __future__ import annotations

import contextlib
import contextvars
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

log = logging.getLogger("agent_supervisor")

TASK_STATES = (
    "pending_dispatch",
    "queued",        # accepted by the supervisor runtime, waiting for the worker
    "dispatching",   # claimed by a worker, not yet running stages
    "analyzing",
    "implementing",
    "reviewing",
    "repair_pending",
    "completed",
    "failed",
    "cancelled",
    "waiting_user",
    "interrupted",
)

TERMINAL_STATES = ("completed", "failed", "cancelled", "interrupted")

DEPLOYMENT_STAGES = (
    "local_ci",
    "tailscale_transfer",
    "vps_verify",
    "service_switch",
    "health_check",
)

ROLES = ("coordinator", "analyst", "implementer", "reviewer")
# Roles whose default executor is the implementation executor (not the chat tier).
WORKTREE_ROLES = ("analyst", "implementer", "reviewer")
ALLOWED_ROLE_TOOLS = frozenset({"read", "write"})
ALLOWED_ROLE_LOCATIONS = frozenset({"control_plane", "worktree"})

# States the public API may set directly. Everything else is owned by the
# execution flow, so a caller cannot fabricate completed/accepted stages.
PUBLIC_TRANSITION_STATES = ("waiting_user",)

_ACTIVE_STATES = ("queued", "dispatching", "analyzing", "implementing",
                  "reviewing", "repair_pending", "waiting_user")
_INFLIGHT_STAGE_STATES = ("dispatching", "analyzing", "implementing",
                          "reviewing", "repair_pending")

MAX_STORED_OUTPUT_CHARS = 16_000
MAX_EVIDENCE_OUTPUT_CHARS = 512_000
MAX_REPAIR_ROUNDS_DEFAULT = 3

RECOVERY_LIMITATIONS = (
    "Supervisor cannot re-attach stdio pipes of a CLI subprocess across daemon restarts; "
    "orphaned children with verified process identity are terminated and their tasks are "
    "marked 'interrupted' rather than resumed mid-turn.",
    "Executions or locks whose writer liveness cannot be proven dead (missing/unverifiable "
    "process identity or EPERM) retain their worktree fence fail-closed until proven gone.",
)


class SupervisorStateError(ValueError):
    pass


class SupervisorLockError(RuntimeError):
    pass


class SupervisorCancelledError(RuntimeError):
    """Task was cancelled while running; never treated as success."""


@dataclass
class RoleConfig:
    name: str
    executor: str = "claude"
    model: str | None = None
    tools: list[str] = field(default_factory=lambda: ["read"])
    location: str = "control_plane"  # control_plane | worktree


@dataclass(frozen=True)
class ExecutionContext:
    task_id: str
    repo_path: str = ""
    worktree_path: str = ""
    stage: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


_EXECUTION_CONTEXT: contextvars.ContextVar[ExecutionContext | None] = contextvars.ContextVar(
    "supervisor_execution_context", default=None
)


def current_execution_context() -> ExecutionContext | None:
    return _EXECUTION_CONTEXT.get()


@contextlib.contextmanager
def execution_context_scope(ctx: ExecutionContext) -> Iterator[ExecutionContext]:
    token = _EXECUTION_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _EXECUTION_CONTEXT.reset(token)


@dataclass
class ExecutionResult:
    success: bool
    output: str = ""
    error: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""
    sha: str = ""
    fingerprint: str = ""
    execution_id: str = ""
    cancelled: bool = False


class Executor(Protocol):
    name: str

    def available(self) -> tuple[bool, str]: ...

    async def run(
        self,
        *,
        role: RoleConfig,
        prompt: str,
        worktree_path: str,
        timeout_seconds: int,
    ) -> ExecutionResult: ...

    async def cancel(self, execution_id: str) -> bool: ...


def _validate_role_policy(role: RoleConfig) -> tuple[bool, str]:
    """Honor tool and location policy; reject unsupported/unsafe configurations."""
    if role.location not in ALLOWED_ROLE_LOCATIONS:
        return False, f"role '{role.name}' has unsupported location {role.location!r}"
    if not isinstance(role.tools, list) or not role.tools:
        return False, f"role '{role.name}' must declare at least one tool capability"
    unknown_tools = [t for t in role.tools if not isinstance(t, str) or t not in ALLOWED_ROLE_TOOLS]
    if unknown_tools:
        return False, f"role '{role.name}' has unsupported tool capability: {unknown_tools!r}"
    if "write" in role.tools and role.location != "worktree":
        return False, f"role '{role.name}' with write capability requires location 'worktree'"
    if role.name in ("analyst", "reviewer", "coordinator") and "write" in role.tools:
        return False, f"role '{role.name}' is read-only and cannot be configured with write tools"
    if role.model is not None:
        if not isinstance(role.model, str) or not role.model.strip() or role.model.strip().startswith("-"):
            return False, f"role '{role.name}' has invalid model identifier: {role.model!r}"
    return True, "ok"


def reason_or(text: str) -> str:
    return redact_text(truncate(text, 500))
