from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Iterator, Protocol

from .models import (
    MAX_REPAIR_ROUNDS_DEFAULT,
    ROLES,
    RoleConfig,
    WORKTREE_ROLES,
)
from .store import (
    _root,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Config compatibility: read generic or legacy fields
# ---------------------------------------------------------------------------

def enabled(settings: Any) -> bool:
    # Generic flag first, then legacy antigravity flag for compatibility.
    if getattr(settings, "agent_supervisor_enabled", None) is not None:
        if getattr(settings, "agent_supervisor_enabled", False):
            return True
    return bool(getattr(settings, "antigravity_supervisor_enabled", False))


def max_repair_rounds(settings: Any) -> int:
    try:
        return max(1, int(getattr(settings, "agent_supervisor_max_repair_rounds",
                                  getattr(settings, "supervisor_max_repair_rounds", MAX_REPAIR_ROUNDS_DEFAULT)) or 3))
    except (TypeError, ValueError):
        return MAX_REPAIR_ROUNDS_DEFAULT


def task_timeout(settings: Any) -> int:
    try:
        return max(1, int(getattr(settings, "agent_supervisor_task_timeout_seconds",
                                  getattr(settings, "supervisor_task_timeout_seconds", 3600)) or 3600))
    except (TypeError, ValueError):
        return 3600


def _field(settings: Any, generic: str, legacy: str, default: Any = None) -> Any:
    v = getattr(settings, generic, None)
    if v is None:
        v = getattr(settings, legacy, None)
    return default if v is None else v


def chat_model(settings: Any) -> str | None:
    return _field(settings, "agent_supervisor_chat_model", "supervisor_chat_model",
                  getattr(settings, "chat_model", None))


def analysis_model(settings: Any) -> str | None:
    return _field(settings, "agent_supervisor_analysis_model", "supervisor_analysis_model", None)


# Automatic default order for a role with no explicit executor: the pool rotates
# over the owner's own workers, the built-in Pi needs no install at all, then the
# external CLIs. ``claude`` stays last so a machine with nothing installed still
# gets the concrete reason why it cannot run instead of a silent substitution.
AUTO_EXECUTOR_ORDER: tuple[str, ...] = ("pool", "pi", "claude", "antigravity", "command-code")


def _executor_is_available(settings: Any, name: str, cache: dict[str, bool]) -> bool:
    """Cheap, network-free availability probe with a per-call cache."""
    from conveyor.agents.agent_supervisor import get_executor, _executable_exists
    if name not in cache:
        try:
            # Auto-pick Pi when the CLI is installed locally; provider/key
            # readiness is reported separately so the UI does not claim "ready"
            # while still showing pi as the default executor on fresh installs.
            if name == "pi":
                exe = get_executor(settings, name)
                cache[name] = bool(_executable_exists(exe.binary))
            else:
                cache[name] = bool(get_executor(settings, name).available()[0])
        except Exception:
            cache[name] = False
    return cache[name]


def auto_executor_name(settings: Any, cache: dict[str, bool] | None = None) -> str:
    """First usable executor for roles that have no explicit configuration.

    Availability checks only look at local binaries / the built-in Pi / the local
    workers table (no network). ``cache`` lets one ``load_roles()`` call probe
    each candidate at most once.
    """
    seen = {} if cache is None else cache
    for name in AUTO_EXECUTOR_ORDER:
        if _executor_is_available(settings, name, seen):
            return name
    return "claude"


def _configured_implementation_executor(settings: Any) -> str:
    """Explicitly configured implementation executor, or "" when none is set.

    ``None``/empty means "not configured" and is what makes the automatic
    default possible: ``config.Settings`` leaves the field ``None`` unless the
    operator sets ``CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTATION_EXECUTOR``. Any
    non-empty value is an explicit choice and always wins, available or not.
    """
    env = (
        os.getenv("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTATION_EXECUTOR")
        or os.getenv("CONVEYOR_SUPERVISOR_IMPLEMENTATION_EXECUTOR")
        or ""
    ).strip()
    if env:
        return env
    configured = _field(
        settings, "agent_supervisor_implementation_executor", "supervisor_implementation_executor", None
    )
    return str(configured).strip() if configured else ""


def implementation_executor_name(settings: Any) -> str:
    """Implementation executor for the worktree roles.

    Explicit configuration always wins, even when that executor is unavailable
    (the owner is then told why). With nothing configured the first usable
    executor is picked automatically, so a machine without Claude Code but with
    the built-in Pi still has working role defaults.
    """
    return _configured_implementation_executor(settings) or auto_executor_name(settings)


def _role_env(settings: Any, role: str, key: str) -> str | None:
    raw = os.getenv(f"CONVEYOR_AGENT_SUPERVISOR_{role.upper()}_{key}")
    return raw.strip() or None if raw else None


# ---------------------------------------------------------------------------
# Role configuration
# ---------------------------------------------------------------------------

def load_roles(settings: Any) -> dict[str, RoleConfig]:
    """Load role configuration from JSON file or env defaults."""
    roles, _sources = load_roles_with_sources(settings)
    return roles


def load_roles_with_sources(settings: Any) -> tuple[dict[str, RoleConfig], dict[str, str]]:
    """Roles plus, per role, where its executor came from.

    ``"explicit"`` when the operator named the executor (the role's own
    ``CONVEYOR_AGENT_SUPERVISOR_<ROLE>_EXECUTOR`` / ``supervisor_roles.json`` /
    settings entry, or the shared implementation executor), ``"auto"`` when the
    server picked the first usable executor for the owner.
    """
    roles: dict[str, RoleConfig] = {}
    sources: dict[str, str] = {}
    path = _root(settings) / "supervisor_roles.json"
    file_cfg: dict[str, Any] = {}
    if path.exists():
        try:
            file_cfg = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            file_cfg = {}
    # One availability probe per load_roles() call; shared by every role that
    # falls back to the automatic default.
    availability: dict[str, bool] = {}
    base_configured = _configured_implementation_executor(settings)
    base_executor = base_configured or auto_executor_name(settings, availability)
    defaults = {
        "coordinator": RoleConfig("coordinator", executor="chat", tools=["read"], location="control_plane"),
        "analyst": RoleConfig("analyst", executor=base_executor, tools=["read"], location="worktree"),
        "implementer": RoleConfig("implementer", executor=base_executor, tools=["read", "write"], location="worktree"),
        "reviewer": RoleConfig("reviewer", executor=base_executor, tools=["read"], location="worktree"),
    }
    for name in ROLES:
        cfg = file_cfg.get(name, {}) if isinstance(file_cfg, dict) else {}
        base = defaults[name]
        env_executor = _role_env(settings, name, "EXECUTOR")
        explicit_executor = (
            env_executor
            or cfg.get("executor")
            or getattr(settings, f"agent_supervisor_{name}_executor", None)
        )
        executor = str(explicit_executor or base.executor)
        # Explicit = the role named its own executor, or it inherited an
        # explicitly configured implementation executor. Everything else is the
        # automatic default, which the owner did not choose.
        sources[name] = (
            "explicit"
            if explicit_executor or (base_configured and name in WORKTREE_ROLES)
            else "auto"
        )
        env_model = _role_env(settings, name, "MODEL")
        model = env_model or cfg.get("model") or getattr(settings, f"agent_supervisor_{name}_model", None) or base.model
        env_location = _role_env(settings, name, "LOCATION")
        location = str(
            env_location
            or cfg.get("location")
            or getattr(settings, f"agent_supervisor_{name}_location", None)
            or base.location
        )
        roles[name] = RoleConfig(
            name=name,
            executor=executor,
            model=model,
            tools=list(cfg.get("tools", base.tools)),
            location=location,
        )
    # Model binding from generic settings: never leak codex_model onto non-codex executors.
    if roles["coordinator"].model is None and roles["coordinator"].executor.strip().lower() == "chat":
        roles["coordinator"].model = chat_model(settings)
    if roles["analyst"].model is None:
        roles["analyst"].model = analysis_model(settings)
    if roles["reviewer"].model is None:
        roles["reviewer"].model = analysis_model(settings)
    for role_cfg in roles.values():
        if role_cfg.model is None and role_cfg.executor.strip().lower() == "codex":
            role_cfg.model = getattr(settings, "codex_model", None)
    return roles, sources


def role_executor_sources(settings: Any) -> dict[str, str]:
    """Per role: ``"explicit"`` when its executor was configured, else ``"auto"``."""
    _, sources = load_roles_with_sources(settings)
    return sources
