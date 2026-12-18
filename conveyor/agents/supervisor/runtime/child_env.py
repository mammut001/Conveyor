from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from typing import Any, Callable, Iterator, Protocol

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Search tool availability
# ---------------------------------------------------------------------------

_MISSING_TOOLS_CACHE: tuple[float, list[str]] = (0.0, [])
_MISSING_TOOLS_LOCK = threading.Lock()
_MISSING_TOOLS_TTL_SECONDS = 600


def missing_search_tools(settings: Any) -> list[str]:
    """Code-search binaries Pi cannot find ("rg", "fd").

    Pi runs with --offline, so without these its grep/find tools fail and every
    role reads whole files instead (measured: ~1.3M input tokens per review on a
    180 KB repo). Each run gets a fresh isolated PI_CODING_AGENT_DIR with no
    bin/, so the child PATH is what matters.
    """
    global _MISSING_TOOLS_CACHE
    now = time.time()
    with _MISSING_TOOLS_LOCK:
        stamp, cached = _MISSING_TOOLS_CACHE
        if stamp and now - stamp < _MISSING_TOOLS_TTL_SECONDS:
            return list(cached)
        try:
            path = _child_env(settings, executors="pi").get("PATH") or os.environ.get("PATH") or os.defpath
        except Exception:
            path = os.environ.get("PATH") or os.defpath
        missing: list[str] = []
        if not shutil.which("rg", path=path):
            missing.append("rg")
        if not (shutil.which("fd", path=path) or shutil.which("fdfind", path=path)):
            missing.append("fd")
        _MISSING_TOOLS_CACHE = (now, missing)
        return list(missing)


# ---------------------------------------------------------------------------
# Child environment (allowlist; never inherit the full parent env)
# ---------------------------------------------------------------------------

def _child_env(settings: Any, *, executors: str) -> dict[str, str]:
    from conveyor.core import subprocess_env
    from conveyor.browser.egress_proxy import proxy_env
    pi_selection = None
    if executors in ("antigravity", "operator-validation"):
        grants: set[str] = set()
    elif executors == "pi":
        # Grant nothing up front; only the single resolved Pi provider key is
        # injected below (see _apply_pi_child_env), so no other provider key
        # can leak into the child.
        from runner.pi_agent import resolve_pi_provider
        pi_selection = resolve_pi_provider(settings, model_fallback="", chat_model=False)
        grants = set()
    else:
        grants = set(subprocess_env.model_grants(settings, claude=executors == "claude"))
        if executors == "command-code":
            grants = grants | {"DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
    env = proxy_env(subprocess_env.build_child_env(grants=grants), settings)
    if pi_selection is not None:
        _apply_pi_child_env(env, settings, pi_selection)
    if executors == "operator-validation":
        env = dict(env)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    return _without_git_credentials(env)


def _without_git_credentials(env: dict[str, str]) -> dict[str, str]:
    """Stop an executor from pushing with the owner's saved GitHub login.

    HOME is passed through, so ``gh`` and git's credential helper would
    otherwise find the owner's login on disk. Point ``gh`` at an empty config
    dir and clear git's credential helpers. Commits still work (user.name and
    user.email are untouched); only authenticated pushes fail.
    """
    import tempfile
    out = dict(env)
    out["GH_CONFIG_DIR"] = os.path.join(tempfile.gettempdir(), "conveyor-no-gh-config")
    os.makedirs(out["GH_CONFIG_DIR"], mode=0o700, exist_ok=True)
    out["GIT_TERMINAL_PROMPT"] = "0"
    out["GIT_CONFIG_COUNT"] = "1"
    out["GIT_CONFIG_KEY_0"] = "credential.helper"
    out["GIT_CONFIG_VALUE_0"] = ""
    return out


def _apply_pi_child_env(env: dict[str, str], settings: Any, selection: Any) -> Any:
    """Give a Pi child exactly its one provider key and the matching models.json.

    Explicit custom providers, saved 模型设置 providers, and built-in providers
    share ``prepare_pi_child_env``. A bridge uses one deterministic directory
    per non-secret selection and stores ``apiKey`` as ``$ENV``. A built-in run
    with no endpoint uses a private empty config. Neither falls back to
    ``~/.pi/agent`` or another provider when that directory cannot be written.
    """
    from runner.pi_agent import prepare_pi_child_env
    return prepare_pi_child_env(env, settings, selection)
