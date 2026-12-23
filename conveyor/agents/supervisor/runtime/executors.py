from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

from .child_env import (
    _apply_pi_child_env,
    missing_search_tools,
)
from .executions import (
    cancel_execution,
)
from .models import (
    ExecutionResult,
    SupervisorStateError,
    _validate_role_policy,
)
from .store import (
    _canonical_path,
    _utc_now,
)
from .stream_parsers import (
    _parse_agy_stream,
    _parse_claude_stream,
    _parse_ndjson_result,
    _parse_pi_stream,
    _pi_stdout_line_filter,
)
from . import spawn

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Executor adapters
# ---------------------------------------------------------------------------

_CLAUDE_READ_TOOLS = "Read,Glob,Grep"
_CLAUDE_WRITE_TOOLS = "Read,Glob,Grep,Edit,Write,Bash"

REVIEW_VERDICT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "target_sha": {"type": "string"},
        "target_fingerprint": {"type": "string"},
        "issues": {"type": "array", "items": {"type": "string"}},
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "command": {"type": "string"},
                    "passed": {"type": "boolean"},
                    "output": {"type": "string"},
                },
                "required": ["name", "command", "passed", "output"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["passed", "target_sha", "target_fingerprint", "issues", "checks", "summary"],
    "additionalProperties": False,
}

AGY_READONLY_DENY_RULES: tuple[str, ...] = (
    "write_file(*)",
    "command(*)",
    "unsandboxed(*)",
    "mcp(*)",
    "execute_url(*)",
    "read_url(*)",
)


def build_agy_readonly_settings(canonical_workspace: str) -> dict[str, Any]:
    """Session-only Antigravity permission profile enforcing read-only access.

    Verified against real ``agy`` CLI behavior: ``--mode plan`` alone still runs
    with ``permission_mode: always-proceed`` in print mode and permits file writes
    unless explicit per-session ``--settings`` deny rules block ``write_file(*)``,
    ``command(*)``, ``unsandboxed(*)``, ``mcp(*)``, ``execute_url(*)``, and
    ``read_url(*)``, scoping ``allow`` strictly to ``read_file(<canonical_workspace>)``
    with ``allowNonWorkspaceAccess: false``. Passed via ``--settings`` so user's
    global settings on disk are never touched.
    """
    canon = _canonical_path(canonical_workspace)
    if not canon or not Path(canon).is_dir():
        raise SupervisorStateError(
            f"antigravity read-only policy requires an existing canonical directory; got {canonical_workspace!r}"
        )
    return {
        "permissions": {
            "deny": list(AGY_READONLY_DENY_RULES),
            "allow": [f"read_file({canon})"],
            "ask": [],
        },
        "allowNonWorkspaceAccess": False,
    }


def _executable_exists(binary: str) -> bool:
    if not binary or not str(binary).strip():
        return False
    b = str(binary).strip()
    if os.path.sep in b:
        p = Path(b).expanduser()
        return p.is_file() and os.access(str(p), os.X_OK)
    return shutil.which(b) is not None


# Owner-facing reasons: plain Chinese, no binary names or paths. The technical
# detail (which binary, which path) stays in the log line for the operator.
NOT_INSTALLED_REASON = "没有安装 {name}。可以在「执行者」里安装，或改用 Pi（内置）。"


class ClaudeExecutor:
    """Local ``claude`` CLI. Read-only roles are enforced by the CLI itself
    (tool allowlist + plan permission mode), not by prompt text. Auth relies
    on the parent's normal login; --bare is deliberately NOT passed because it
    disables OAuth/keychain auth."""
    name = "claude"

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.binary = (os.getenv("CONVEYOR_CLAUDE_BIN", "claude").strip() or "claude")

    def available(self) -> tuple[bool, str]:
        if not _executable_exists(self.binary):
            log.debug("claude executor unavailable: binary %r not found", self.binary)
            return False, NOT_INSTALLED_REASON.format(name="Claude Code")
        return True, "ok"

    def _argv(self, role: RoleConfig, _cwd: str | None = None) -> list[str]:
        ok_pol, reason_pol = _validate_role_policy(role)
        if not ok_pol:
            raise SupervisorStateError(reason_pol)
        write = "write" in role.tools
        cmd = [self.binary, "-p", "--output-format", "stream-json", "--verbose",
               "--strict-mcp-config", "--no-session-persistence",
               "--tools", _CLAUDE_WRITE_TOOLS if write else _CLAUDE_READ_TOOLS,
               "--permission-mode", "acceptEdits" if write else "plan"]
        if role.model:
            cmd.extend(["--model", role.model.strip()])
        return cmd

    async def run(self, *, role: RoleConfig, prompt: str, worktree_path: str,
                  timeout_seconds: int, task_id: str = "",
                  context: ExecutionContext | None = None) -> ExecutionResult:
        return await spawn._spawn_cli(
            self.settings, role=role, prompt=prompt,
            worktree_path=worktree_path, timeout_seconds=timeout_seconds,
            argv_builder=self._argv, executors="claude",
            parser=_parse_claude_stream, task_id=task_id, context=context)

    async def cancel(self, execution_id: str) -> bool:
        return cancel_execution(self.settings, execution_id)


class CommandCodeExecutor:
    """Local ``command-code`` CLI. Read-only roles run under plan mode, which
    blocks edits; implementer roles use accept-edits. Model selection is
    explicit and surfaced; with --list-models unknown values error on the CLI
    and that error is visible as a failure (never a silent substitute)."""
    name = "command-code"

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.binary = (os.getenv("CONVEYOR_COMMAND_CODE_BIN", "command-code").strip() or "command-code")

    def available(self) -> tuple[bool, str]:
        if not _executable_exists(self.binary):
            log.debug("command-code executor unavailable: binary %r not found", self.binary)
            return False, NOT_INSTALLED_REASON.format(name="Command Code")
        return True, "ok"

    def _argv(self, role: RoleConfig, _cwd: str | None = None) -> list[str]:
        ok_pol, reason_pol = _validate_role_policy(role)
        if not ok_pol:
            raise SupervisorStateError(reason_pol)
        mode = "accept-edits" if "write" in role.tools else "plan"
        cmd = [self.binary, "-p", "--output-format", "json", "--no-session",
               "--skip-onboarding", "--trust", "--permission-mode", mode]
        if role.model:
            cmd.extend(["-m", role.model.strip()])
        return cmd

    async def run(self, *, role: RoleConfig, prompt: str, worktree_path: str,
                  timeout_seconds: int, task_id: str = "",
                  context: ExecutionContext | None = None) -> ExecutionResult:
        return await spawn._spawn_cli(
            self.settings, role=role, prompt=prompt,
            worktree_path=worktree_path, timeout_seconds=timeout_seconds,
            argv_builder=self._argv, executors="command-code",
            parser=_parse_ndjson_result, task_id=task_id, context=context)

    async def cancel(self, execution_id: str) -> bool:
        return cancel_execution(self.settings, execution_id)


class CodexExecutor:
    """codex CLI adapter is intentionally NOT wired in this build: selection
    reports a concrete unavailable reason before any dispatch."""
    name = "codex"

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.binary = os.getenv("CODEX_BIN", getattr(settings, "codex_bin", "codex"))

    def available(self) -> tuple[bool, str]:
        log.debug("codex executor adapter is not wired in this build")
        return False, "这个版本还没有接 Codex，可以选 Pi（内置）、Claude Code、Antigravity 或 Command Code。"

    async def run(self, *, role: RoleConfig, prompt: str, worktree_path: str,
                  timeout_seconds: int, task_id: str = "",
                  context: ExecutionContext | None = None) -> ExecutionResult:
        started = _utc_now()
        ok, reason = self.available()
        return ExecutionResult(
            success=False,
            error=reason,
            evidence={"meta": {"error_kind": "executor_unavailable"}},
            started_at=started,
            finished_at=_utc_now(),
        )

    async def cancel(self, execution_id: str) -> bool:
        return False


class ChatExecutor:
    """Coordinator role: the existing chat-model client (OpenAI-compatible)."""
    name = "chat"

    def __init__(self, settings: Any) -> None:
        self.settings = settings

    def available(self) -> tuple[bool, str]:
        try:
            from runner.chat_client import config_from_settings
            config = config_from_settings(self.settings)
        except Exception as exc:
            log.debug("chat executor configuration error: %s", exc)
            return False, "对话模型还没有配好，请去「设置 → 模型设置」检查接口地址、密钥和模型名称。"
        if config is None:
            return False, "还没有设置对话模型，请去「设置 → 模型设置」填好接口地址、密钥和模型名称。"
        return True, "ok"

    async def run(self, *, role: RoleConfig, prompt: str, worktree_path: str,
                  timeout_seconds: int, task_id: str = "",
                  context: ExecutionContext | None = None) -> ExecutionResult:
        started = _utc_now()
        ok, reason = self.available()
        if not ok:
            return ExecutionResult(
                success=False,
                error=reason,
                evidence={"meta": {"error_kind": "executor_unavailable"}},
                started_at=started,
                finished_at=_utc_now(),
            )
        import runner.chat_client as chat
        config = chat.config_from_settings(self.settings)
        if role.model:
            config = chat.ChatConfig(
                base_url=config.base_url, api_key=config.api_key, model=role.model,
                timeout=config.timeout, max_tokens=config.max_tokens,
                temperature=config.temperature,
                reasoning_effort=config.reasoning_effort)
        messages = [{"role": "user", "content": prompt}]
        try:
            response = await asyncio.wait_for(
                chat.complete_chat(config, messages), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            return ExecutionResult(
                success=False,
                error=f"timed out after {timeout_seconds}s",
                evidence={"meta": {"error_kind": "executor_timeout"}},
                started_at=started,
                finished_at=_utc_now(),
            )
        except chat.ChatError as exc:
            return ExecutionResult(
                success=False,
                error=redact_text(str(exc)),
                evidence={"meta": {"error_kind": "executor_error"}},
                started_at=started,
                finished_at=_utc_now(),
            )
        content = str(response.get("content") or "") if isinstance(response, dict) else ""
        return ExecutionResult(success=bool(content.strip()), output=content,
                               error="" if content.strip() else "empty chat response",
                               started_at=started, finished_at=_utc_now())

    async def cancel(self, execution_id: str) -> bool:
        return False


class AntigravityExecutor:
    """Real ``agy`` CLI executor adapter.

    Authoritative CLI rules verified on local ``agy``:
    - ``--print <prompt>`` requires a non-empty prompt argument (stdin-only or
      empty prompt fails closed before spawn).
    - ``--output-format stream-json`` emits NDJSON ending in ``{"event":"result","result":{...}}``.
    - ``--new-project`` runs inside a validated canonical directory (``cwd``).
    - ``--print-timeout`` requires an explicit duration unit (``<N>s``).
    - Write roles use ``--mode accept-edits`` (never ``--dangerously-skip-permissions``).
    - Read-only roles (``analyst``, ``reviewer``, ``coordinator``) NEVER rely on
      ``--mode plan`` alone (which still permits writes in print mode) and NEVER
      use ``--dangerously-skip-permissions``: they always pass session-only
      ``--settings`` with explicit ``deny`` rules blocking ``write_file(*)``,
      ``command(*)``, ``unsandboxed(*)``, ``mcp(*)``, ``execute_url(*)``, and
      ``read_url(*)``, allowing only ``read_file(<canonical_cwd>)`` with
      ``allowNonWorkspaceAccess: false``.
    - ``reviewer`` additionally passes ``--json-schema`` for structured verdict output.
    """
    name = "antigravity"

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        raw_bin = (
            os.getenv("CONVEYOR_ANTIGRAVITY_BIN")
            or os.getenv("CONVEYOR_AGY_BIN")
            or getattr(settings, "agent_supervisor_antigravity_bin", None)
            or "agy"
        )
        self.binary = str(raw_bin).strip() or "agy"

    def available(self) -> tuple[bool, str]:
        if not _executable_exists(self.binary):
            log.debug("antigravity executor unavailable: binary %r not found", self.binary)
            return False, NOT_INSTALLED_REASON.format(name="Antigravity")
        return True, "ok"

    def _argv(
        self,
        role: RoleConfig,
        cwd: str | None = None,
        *,
        prompt: str,
        timeout_seconds: int,
        json_schema: dict[str, Any] | None = None,
    ) -> list[str]:
        ok_pol, reason_pol = _validate_role_policy(role)
        if not ok_pol:
            raise SupervisorStateError(reason_pol)
        if not isinstance(prompt, str) or not prompt.strip():
            raise SupervisorStateError("antigravity --print requires a non-empty prompt argument")
        if not cwd or not _canonical_path(cwd):
            raise SupervisorStateError("antigravity --new-project requires a validated canonical working directory")

        canon_cwd = _canonical_path(cwd)
        write = "write" in role.tools
        mode = "accept-edits" if write else "plan"
        safe_prompt = ("\n" + prompt) if prompt.startswith("-") else prompt
        timeout_spec = f"{max(1, int(timeout_seconds))}s"

        cmd: list[str] = [
            self.binary,
            "--print",
            safe_prompt,
            "--output-format",
            "stream-json",
            "--mode",
            mode,
            "--new-project",
            "--print-timeout",
            timeout_spec,
        ]
        if not write:
            readonly_profile = build_agy_readonly_settings(canon_cwd)
            cmd.extend([
                "--settings",
                json.dumps(readonly_profile, separators=(",", ":"), ensure_ascii=False),
            ])
        if role.model:
            cmd.extend(["--model", role.model.strip()])

        effective_schema = json_schema
        if effective_schema is None and role.name == "reviewer":
            effective_schema = REVIEW_VERDICT_JSON_SCHEMA
        if effective_schema is not None:
            cmd.extend([
                "--json-schema",
                json.dumps(effective_schema, separators=(",", ":"), ensure_ascii=False),
            ])

        if "--dangerously-skip-permissions" in cmd:
            raise SupervisorStateError("antigravity runtime permission bypass is forbidden")
        return cmd

    async def run(self, *, role: RoleConfig, prompt: str, worktree_path: str,
                  timeout_seconds: int, task_id: str = "",
                  context: ExecutionContext | None = None,
                  json_schema: dict[str, Any] | None = None) -> ExecutionResult:
        ok, reason = self.available()
        if not ok:
            started = _utc_now()
            return ExecutionResult(
                success=False,
                error=reason,
                evidence={"meta": {"error_kind": "executor_unavailable"}},
                started_at=started,
                finished_at=_utc_now(),
            )
        if not isinstance(prompt, str) or not prompt.strip():
            started = _utc_now()
            return ExecutionResult(
                success=False,
                error="antigravity --print requires a non-empty prompt argument",
                started_at=started,
                finished_at=_utc_now(),
            )
        return await spawn._spawn_cli(
            self.settings,
            role=role,
            prompt=prompt,
            worktree_path=worktree_path,
            timeout_seconds=timeout_seconds,
            argv_builder=lambda r, resolved_cwd: self._argv(
                r,
                resolved_cwd,
                prompt=prompt,
                timeout_seconds=timeout_seconds,
                json_schema=json_schema,
            ),
            executors="antigravity",
            parser=_parse_agy_stream,
            task_id=task_id,
            context=context,
            stdin_bytes=None,
        )

    async def cancel(self, execution_id: str) -> bool:
        return cancel_execution(self.settings, execution_id)


# ---------------------------------------------------------------------------
# Transient provider error classification
# ---------------------------------------------------------------------------

_TRANSIENT_PROVIDER_ERRORS = [
    "request timed out", "timed out", "timeout", "econnreset",
    "connection reset", "socket hang up", "502", "503", "504",
    "bad gateway", "service unavailable", "overloaded",
    "temporarily unavailable"
]
_NON_TRANSIENT_PROVIDER_ERRORS = [
    "429", "quota", "rate limit", "insufficient", "401", "403",
    "invalid api key", "unauthorized"
]


def _is_transient_provider_error(text: str | None) -> bool:
    text_lower = str(text or "").lower()
    if any(err in text_lower for err in _NON_TRANSIENT_PROVIDER_ERRORS):
        return False
    return any(err in text_lower for err in _TRANSIENT_PROVIDER_ERRORS)


class PiExecutor:
    """Built-in Pi coding agent (``pi``) as a Supervisor executor.

    Pi runs headlessly (``-p --mode json --no-session``); its NDJSON events are
    parsed by the shared runner.pi_agent logic (``_parse_pi_stream``), so the
    reviewer's JSON verdict flows through the same ``parse_review_verdict``
    path used for command-code (Pi has no ``--json-schema``).

    Read-only roles (analyst, reviewer) are constrained by the CLI tool
    allowlist alone: ``--tools read,grep,find,ls`` (no bash/edit/write). The
    implementer uses ``read,bash,edit,write,grep,find,ls``. Isolation flags
    keep the run away from the operator's global Pi setup, and
    provider/model/credential follow the same precedence as the Pi worker
    (explicit CONVEYOR_PI_* > saved 模型设置 > chat-model bridge > Pi default,
    so a configured chat model also works for the 项目 roles); only the one
    chosen provider key reaches the child, and ``--api-key`` is never on the
    argv.
    """
    name = "pi"
    _warned = False

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        from runner.pi_agent import resolve_pi_bin
        self.binary = resolve_pi_bin(settings)
        # No per-run mutable state here: one PiExecutor may serve several
        # concurrent runs, so the thinking level is passed per call to _argv.

    def get_thinking_level(self, role: RoleConfig) -> str:
        role_name = role.name.upper()
        env_var = f"CONVEYOR_PI_THINKING_{role_name}"
        level = os.getenv(env_var)
        if level in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
            return level
        if role_name == "IMPLEMENTER":
            return "medium"
        return "low"

    def available(self) -> tuple[bool, str]:
        if not _executable_exists(self.binary):
            log.debug("pi executor unavailable: binary %r not found", self.binary)
            return False, NOT_INSTALLED_REASON.format(name="Pi（内置）")
        from runner.pi_agent import describe_pi_provider
        # Same precedence as the child, including not adopting the chat model.
        # Readiness is local only: a present key is not a remote login check.
        status = describe_pi_provider(self.settings, model_fallback="", chat_model=False)
        if not status["configured"]:
            return False, status["hint"] or "Pi 提供商配置不完整。此检查没有验证远程登录。"
        return True, "ok"

    def _argv(self, role: RoleConfig, _cwd: str | None = None, *,
              thinking: str | None = None) -> list[str]:
        ok_pol, reason_pol = _validate_role_policy(role)
        if not ok_pol:
            raise SupervisorStateError(reason_pol)
        write = "write" in role.tools
        tools = "read,bash,edit,write,grep,find,ls" if write else "read,grep,find,ls"
        from runner.pi_agent import resolve_pi_provider
        selection = resolve_pi_provider(self.settings, model_fallback="", chat_model=False)
        # Write the same config _apply_pi_child_env will point at. No secret on argv.
        _apply_pi_child_env({}, self.settings, selection)
        thinking = thinking or self.get_thinking_level(role)
        cmd = [
            self.binary,
            "-p",
            "--mode", "json",
            "--no-session",
            "--no-extensions",
            "--no-mcp",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--no-context-files",
            "--offline",
            "--no-approve",
            "--thinking", thinking,
        ]
        # pi requires --model whenever --provider is given, so pass both or
        # neither. With no model configured, omit both and let Pi pick its own
        # default provider/model.
        if selection.model:
            cmd.extend(["--provider", selection.provider, "--model", selection.model])
        cmd.extend(["--tools", tools])
        return cmd

    async def run(self, *, role: RoleConfig, prompt: str, worktree_path: str,
                  timeout_seconds: int, task_id: str = "",
                  context: ExecutionContext | None = None) -> ExecutionResult:
        if not PiExecutor._warned:
            missing = missing_search_tools(self.settings)
            if missing:
                log.warning("Pi code-search tools missing (%s): grep/find will fail and roles will read whole files", ", ".join(missing))
                PiExecutor._warned = True

        def _argv_with(level: str) -> Any:
            # Per-call builder: the thinking level lives in this closure, not
            # on the shared instance, so concurrent runs never see each other's.
            return lambda r, cwd: self._argv(r, cwd, thinking=level)

        result = await spawn._spawn_cli(
            self.settings, role=role, prompt=prompt,
            worktree_path=worktree_path, timeout_seconds=timeout_seconds,
            argv_builder=_argv_with(self.get_thinking_level(role)), executors="pi",
            parser=_parse_pi_stream, task_id=task_id, context=context,
            stdout_line_filter=_pi_stdout_line_filter)

        meta = result.evidence.get("meta", {})
        first_error = " ".join(str(x) for x in (result.error, meta.get("error")) if x).strip()
        if (not result.success and meta.get("error_kind") != "executor_timeout"
                and meta.get("stop_reason") != "length" and _is_transient_provider_error(first_error)):
            try:
                delay = max(0.0, float(os.getenv("CONVEYOR_PI_TRANSIENT_RETRY_DELAY", "10")))
            except ValueError:
                delay = 10.0
            if delay > 0:
                await asyncio.sleep(delay)

            new_prompt = prompt + "\n\nThe previous attempt was interrupted by a temporary model-service error. The worktree may already contain some of your changes: check `git status`/the files first, keep what is correct, and continue."
            retry_result = await spawn._spawn_cli(
                self.settings, role=role, prompt=new_prompt,
                worktree_path=worktree_path, timeout_seconds=timeout_seconds,
                argv_builder=_argv_with(self.get_thinking_level(role)), executors="pi",
                parser=_parse_pi_stream, task_id=task_id, context=context,
                stdout_line_filter=_pi_stdout_line_filter)

            if not retry_result.success:
                short = (result.error or first_error or "未知错误").strip().rstrip("。.")[:80]
                retry_result.error = f"模型服务两次都暂时出错（{short}），这一轮没做成。"
                ev = dict(retry_result.evidence or {})
                retry_meta = dict(ev.get("meta") or {}) if isinstance(ev.get("meta"), dict) else {}
                retry_meta["error_kind"] = "provider_transient"
                ev["meta"] = retry_meta
                retry_result.evidence = ev

            ev = dict(retry_result.evidence or {})
            final_meta = dict(ev.get("meta") or {}) if isinstance(ev.get("meta"), dict) else {}
            final_meta["transient_retry"] = True
            final_meta["first_error"] = first_error[:200]
            ev["meta"] = final_meta
            retry_result.evidence = ev

            result = retry_result
            meta = result.evidence.get("meta", {})

        if not result.success and meta.get("stop_reason") == "length":
            new_prompt = prompt + "\n\nKeep the answer short: at most 400 words, no long code listings unless required."
            result = await spawn._spawn_cli(
                self.settings, role=role, prompt=new_prompt,
                worktree_path=worktree_path, timeout_seconds=timeout_seconds,
                argv_builder=_argv_with("minimal"), executors="pi",
                parser=_parse_pi_stream, task_id=task_id, context=context,
                stdout_line_filter=_pi_stdout_line_filter)
            if not result.success:
                ev = dict(result.evidence or {})
                retry_meta = dict(ev.get("meta") or {}) if isinstance(ev.get("meta"), dict) else {}
                if retry_meta.get("stop_reason") == "length" or not retry_meta.get("error_kind"):
                    retry_meta["error_kind"] = "pi_length"
                ev["meta"] = retry_meta
                result.evidence = ev
                result.error = "模型两次都因为回答太长被截断，这一轮没做成。"

        if result.success:
            try:
                from conveyor.agents import worker_check
                worker_check.save_pi_real_run(self.settings)
            except Exception as e:
                log.debug("Failed to record real run success: %s", e)

        return result

    async def cancel(self, execution_id: str) -> bool:
        return cancel_execution(self.settings, execution_id)


def get_executor(settings: Any, name: str) -> Executor:
    name = (name or "").strip().lower()
    if name == "claude":
        return ClaudeExecutor(settings)
    if name == "command-code":
        return CommandCodeExecutor(settings)
    if name == "codex":
        return CodexExecutor(settings)
    if name == "chat":
        return ChatExecutor(settings)
    if name == "antigravity":
        return AntigravityExecutor(settings)
    if name == "pi":
        return PiExecutor(settings)
    if name == "pool":
        from conveyor.agents.agent_supervisor_pool import PoolExecutor

        return PoolExecutor(settings)

    class _Unknown:
        def available(self):
            return False, f"不知道的执行者：{name}"

        async def run(self, *, role, prompt, worktree_path, timeout_seconds, task_id="", context=None):
            return ExecutionResult(
                success=False,
                error=f"unknown executor: {name}",
                evidence={"meta": {"error_kind": "executor_unavailable"}},
                started_at=_utc_now(),
                finished_at=_utc_now(),
            )

        async def cancel(self, execution_id):
            return False

    return _Unknown()
