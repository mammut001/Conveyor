"""Git plumbing for supervisor merges."""
from __future__ import annotations

import subprocess
from http import HTTPStatus
from typing import Any

from conveyor.agents import supervisor_diff as diff_mod
from conveyor.agents.supervisor.merge.errors import _error
from conveyor.core.redaction import redact_text

GIT_TIMEOUT_SECONDS = 60.0
GIT_TERMINATE_GRACE_SECONDS = 5.0
# How long to collect output from a git that was killed. A child of git can keep
# the pipes open, so this is capped rather than waiting for end of file.
GIT_PIPE_DRAIN_SECONDS = 0.5
GIT_TIMEOUT_CODE = "git_timeout"

# ---------------------------------------------------------------------------
# git plumbing — every invocation is timeout-bound, hook-free and env-scrubbed
# ---------------------------------------------------------------------------

def _git_env(settings: Any) -> dict[str, str]:
    """Child env copied from `supervisor_diff._git_env`, plus `GIT_EDITOR=true`.

    Strips `GIT_DIR` / `GIT_WORK_TREE` / `GIT_INDEX_FILE` / … so no inherited
    variable can redirect git at another repository, and pins
    `GIT_OPTIONAL_LOCKS=0`, `GIT_TERMINAL_PROMPT=0` and `GIT_EDITOR=true` (no
    editor may block a merge).
    """
    env = diff_mod._git_env(settings)
    env["GIT_EDITOR"] = "true"
    return env


def _git_argv(path: str, args: list[str], *, config: tuple[str, ...] = ()) -> list[str]:
    """`git --no-pager -C <path>` with the command-running surfaces forced off.

    `core.hooksPath=/dev/null` and `commit.gpgsign=false` matter because this is
    the one module that *writes*: an agent that can edit the repository config
    must not be able to run code when the owner merges, and a `gpg.program` /
    `core.sshCommand` in that config must never fire either.

    `config` adds extra `-c key=value` overrides. They must lead the subcommand:
    `git commit -c user.name=…` would be read as `commit --reedit-message=…`.
    """
    forced = (
        "core.hooksPath=/dev/null",
        "core.fsmonitor=false",
        "commit.gpgsign=false",
        "tag.gpgsign=false",
        "core.editor=true",
        "core.quotePath=false",
        # Never read the owner's global attributes file either; repository
        # attributes files are vetted by `_repo_risk_blockers`.
        "core.attributesFile=/dev/null",
    )
    argv = ["git", "--no-pager", "-C", path]
    for item in (*forced, *config):
        argv.extend(["-c", item])
    argv.extend(args)
    return argv


def _run_with_gentle_timeout(
    argv: list[str],
    *,
    env: dict[str, str],
    timeout: float,
    terminate_grace: float,
) -> tuple[int, bytes, bytes]:
    with subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            # Give git a chance to remove index.lock before falling back to SIGKILL.
            if proc.poll() is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                proc.communicate(timeout=terminate_grace)
            except subprocess.TimeoutExpired:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                _drain_briefly(proc)
            raise


def _drain_briefly(proc: subprocess.Popen) -> None:
    """Collect what a dead git left behind, then let go of the pipes.

    Waiting for end of file could hold the repository and worktree locks until a
    child of git that inherited the pipes exits.
    """
    try:
        proc.communicate(timeout=GIT_PIPE_DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        proc.wait()


def _git(
    settings: Any,
    path: str,
    args: list[str],
    *,
    timeout: float = GIT_TIMEOUT_SECONDS,
    config: tuple[str, ...] = (),
    terminate_grace: float = 0.0,
) -> tuple[int, str, str]:
    """Run one git command inside an already-validated worktree / main checkout."""
    argv = _git_argv(path, args, config=config)
    env = _git_env(settings)
    try:
        if terminate_grace > 0:
            returncode, raw_out, raw_err = _run_with_gentle_timeout(
                argv, env=env, timeout=timeout, terminate_grace=terminate_grace,
            )
        else:
            proc = subprocess.run(
                argv,
                capture_output=True,
                env=env,
                timeout=timeout,
                check=False,
            )
            returncode, raw_out, raw_err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        raise _error(
            HTTPStatus.GATEWAY_TIMEOUT,
            "git 操作超时",
            code=GIT_TIMEOUT_CODE,
        ) from exc
    except OSError as exc:
        raise _error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"git 执行失败: {exc}",
            code="git_unavailable",
        ) from exc

    def _decode(raw: bytes | None) -> str:
        return (raw or b"").decode("utf-8", "replace")

    return returncode, _decode(raw_out), _decode(raw_err)


def _git_ok(settings: Any, path: str, args: list[str]) -> str:
    rc, out, err = _git(settings, path, args)
    if rc != 0:
        raise _error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"git {' '.join(args[:2])} 失败: {redact_text((err or out or '').strip())[:200]}",
            code="git_command_failed",
        )
    return out


def _head_sha(settings: Any, path: str) -> str:
    rc, out, _ = _git(settings, path, ["rev-parse", "--verify", "--quiet", "HEAD"])
    return out.strip() if rc == 0 else ""


def _current_branch(settings: Any, path: str) -> str:
    """Branch HEAD finally resolves to, without `--short` disambiguation.

    `symbolic-ref --short` turns `goal-calc` into `heads/goal-calc` as soon as
    a tag of the same name exists; the full ref name is unambiguous.
    """
    rc, out, _ = _git(settings, path, ["symbolic-ref", "-q", "HEAD"])
    ref = out.strip() if rc == 0 else ""
    prefix = "refs/heads/"
    return ref[len(prefix):] if ref.startswith(prefix) else ""


def _branch_exists(settings: Any, path: str, branch: str) -> bool:
    rc, _out, _err = _git(
        settings, path, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    )
    return rc == 0


def _is_clean(settings: Any, path: str) -> bool:
    """No *tracked* modification in the main checkout (untracked files ignored)."""
    rc, out, _ = _git(settings, path, ["status", "--porcelain", "--untracked-files=no"])
    return rc == 0 and not out.strip()


def _has_uncommitted(settings: Any, path: str) -> bool:
    """Anything the worktree still holds outside a commit (untracked included)."""
    rc, out, _ = _git(settings, path, ["status", "--porcelain", "--untracked-files=normal"])
    return rc == 0 and bool(out.strip())
