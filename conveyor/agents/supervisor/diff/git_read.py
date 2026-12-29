"""Read-only git runner for supervisor diffs."""
from __future__ import annotations

import os
import re
import subprocess
from http import HTTPStatus
from typing import Any

from conveyor.agents.supervisor.service import common as service_common
from conveyor.core.subprocess_env import utility_env

GIT_TIMEOUT_SECONDS = 20.0

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

# Env vars that would silently redirect git at another repository/index.
_STRIPPED_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_LITERAL_PATHSPECS",
)


# --------------------------------------------------------------------------
# git plumbing
# --------------------------------------------------------------------------

def _git_env(settings: Any) -> dict[str, str]:
    """Child env for read-only git: inherited/allowlisted base plus safe overrides."""
    base = utility_env(settings)
    env = dict(base) if base else dict(os.environ)
    for key in _STRIPPED_GIT_ENV:
        env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_argv(worktree: str, args: list[str]) -> list[str]:
    # `--no-pager` is a global option, so it leads the argv. `core.fsmonitor=false`
    # is mandatory: an agent working in the worktree can write
    # `core.fsmonitor=<command>` into the shared repository config, and git would
    # then run that command on every diff/ls-files the owner triggers just by
    # viewing changes. `core.hooksPath=/dev/null` and
    # `core.attributesFile=/dev/null` close the other two config-driven
    # surfaces that a single `-c` can neutralise; filter/merge drivers with
    # arbitrary names cannot be overridden this way, which is what
    # `repo_exec_risks` exists for. `core.quotePath=false` keeps non-ASCII
    # paths readable.
    return [
        "git",
        "--no-pager",
        "-C",
        worktree,
        "-c",
        "core.quotePath=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        *args,
    ]


def _git(settings: Any, worktree: str, args: list[str],
         *, timeout: float = GIT_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    """Run one read-only git command inside an already-validated worktree.

    Bytes mode (no universal-newline translation) so CRLF content and `-z`
    NUL-terminated records survive exactly as git emitted them.
    """
    try:
        proc = subprocess.run(
            _git_argv(worktree, args),
            capture_output=True,
            env=_git_env(settings),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise service_common.SupervisorServiceError(
            HTTPStatus.GATEWAY_TIMEOUT,
            "git diff 操作超时",
            code="git_timeout",
        ) from exc
    except OSError as exc:
        raise service_common.SupervisorServiceError(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"git 执行失败: {exc}",
            code="git_unavailable",
        ) from exc

    def _decode(raw: bytes | None) -> str:
        return (raw or b"").decode("utf-8", "replace")

    return proc.returncode, _decode(proc.stdout), _decode(proc.stderr)


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_GIT_SHA_RE.match(value.strip()))


def _commit_exists(settings: Any, worktree: str, sha: str) -> bool:
    rc, out, _ = _git(settings, worktree,
                      ["rev-parse", "--verify", "--quiet", f"{sha.strip()}^{{commit}}"])
    return rc == 0 and bool(out.strip())


def _head_sha(settings: Any, worktree: str) -> str:
    rc, out, _ = _git(settings, worktree, ["rev-parse", "--verify", "HEAD"])
    head = out.strip()
    return head if (rc == 0 and _is_sha(head)) else ""


def _inside(root: str, relative: str) -> bool:
    if not relative or relative.startswith("/") or ".." in relative.split("/"):
        return False
    full = os.path.realpath(os.path.join(root, relative))
    return full == root or full.startswith(root + os.sep)
