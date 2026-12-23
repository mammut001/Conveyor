"""Hide developer worker CLIs on PATH and drop real provider keys during tests."""
from __future__ import annotations

import functools
import os
import shutil
import sys
from typing import Any

# Matches CATALOG in conveyor/agents/workers_catalog.py, executors in
# conveyor/agents/supervisor/runtime/executors.py, and cursor-agent.
HIDDEN_CLIS = frozenset({
    "agy",
    "claude",
    "cmd",
    "codex",
    "command-code",
    "cursor-agent",
    "grok",
    "pi",
})

# Built from runner/pi_agent.py (incl. pi_models.py / pi_provider.py) and
# conveyor/core/provider_config.py.
PROVIDER_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "AZURE_OPENAI_API_KEY",
    "CONVEYOR_CHAT_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "MINIMAX_API_KEY",
    "MISTRAL_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "STEPFUN_API_KEY",
    "XAI_API_KEY",
)

_GUARD_ATTR = "_worker_cli_guard"


def _recorded_path_dirs() -> frozenset[str]:
    raw_path = os.environ.get("PATH", "")
    dirs = set()
    for entry in raw_path.split(os.pathsep):
        if entry:
            dirs.add(os.path.realpath(entry))
    return frozenset(dirs)


def _strip_provider_keys() -> list[str]:
    removed = []
    for key in PROVIDER_ENV_KEYS:
        if key in os.environ:
            del os.environ[key]
            removed.append(key)
    if removed:
        print(f"worker_cli_guard: removed env keys: {', '.join(removed)}", file=sys.stderr)
    return removed


def install() -> None:
    """Install the PATH CLI guard and strip real provider keys (idempotent)."""
    if getattr(shutil.which, _GUARD_ATTR, False):
        return

    real_which = shutil.which
    recorded_dirs = _recorded_path_dirs()

    @functools.wraps(real_which)
    def _guarded_which(cmd: Any, mode: int = os.F_OK | os.X_OK, path: Any = None) -> Any:
        result = real_which(cmd, mode=mode, path=path)
        if result is None:
            return None
        name = os.path.basename(os.fsdecode(cmd))
        if name in HIDDEN_CLIS:
            resolved_dir = os.path.realpath(os.path.dirname(os.fsdecode(result)))
            if resolved_dir in recorded_dirs:
                return None
        return result

    setattr(_guarded_which, _GUARD_ATTR, True)
    shutil.which = _guarded_which
    _strip_provider_keys()
