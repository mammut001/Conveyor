"""Known worker executors and catalog lookups."""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("conveyor.workers")


class ModelsUnsupportedError(Exception):
    pass


class ModelsFetchError(Exception):
    pass


class UnknownModelError(Exception):
    pass


class BadThresholdError(Exception):
    pass


CATALOG: list[dict[str, Any]] = [
    {
        "id": "codex",
        "label": "Codex",
        "bin": "codex",
        "install_command": "npm install -g @openai/codex",
        "login_command": "codex login",
        "auth_type": "cmd",
        "auth_command": ["codex", "login", "status"],
        "runnable": True,
        "backend": "codex",
        "models_command": None,
        "models": None,
    },
    {
        "id": "claude-code",
        "label": "Claude Code",
        "bin": "claude",
        "install_command": "npm install -g @anthropic-ai/claude-code",
        "login_command": "claude auth login",
        "auth_type": "cmd",
        "auth_command": ["claude", "auth", "status"],
        "runnable": True,
        "backend": "claude-code",
        "models_command": None,
        "models": ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
    },
    {
        "id": "pi",
        "label": "Pi（内置）",
        "bin": "pi",
        "install_command": "bash scripts/install_pi.sh",
        # Fixed argv run from the repo root (never user input).
        "install_argv": ["bash", "scripts/install_pi.sh"],
        "login_command": None,
        "auth_type": "none",
        "auth_command": None,
        "runnable": True,
        "backend": "pi",
        "models_command": None,
        # Models come from the saved 模型设置 provider, not from the catalog.
        "models_source": "provider",
        "models": None,
    },
    {
        "id": "agy",
        "label": "Antigravity",
        "bin": "agy",
        "install_command": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
        "login_command": "agy",
        "auth_type": "cmd",
        "auth_command": ["agy", "models"],
        "runnable": True,
        "backend": "agy",
        "models_command": ["agy", "models"],
        "models": None,
    },
    {
        "id": "cmd",
        "label": "Command Code",
        "bin": "cmd",
        "install_command": "npm install -g command-code",
        "login_command": "cmd login",
        "auth_type": "cmd",
        "auth_command": ["cmd", "whoami"],
        "runnable": True,
        "backend": "cmd",
        "models_command": ["cmd", "--list-models"],
        "models": None,
    },
    {
        "id": "grok",
        "label": "Super Grok",
        "bin": "grok",
        "install_command": "curl -fsSL https://x.ai/cli/install.sh | bash",
        "login_command": "grok login",
        "auth_type": "cmd",
        "auth_command": ["grok", "models"],
        "runnable": True,
        "backend": "grok",
        "models_command": ["grok", "models"],
        "models": None,
    },
]

_CATALOG_BY_ID = {item["id"]: item for item in CATALOG}


def get_catalog() -> list[dict[str, Any]]:
    return list(CATALOG)


def get_catalog_ids() -> list[str]:
    return [item["id"] for item in CATALOG]


def get_catalog_worker(worker_id: str) -> dict[str, Any] | None:
    return _CATALOG_BY_ID.get(worker_id)
