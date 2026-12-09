"""tests/test_pipishrimp_executor.py — opt-in ``pipishrimp`` Supervisor executor.

Drives the real ``_spawn_cli`` subprocess path against a fake ``pipishrimp``
script (pointed at via ``CONVEYOR_PIPISHRIMP_BIN``). The real binary and the
network are never touched. The fake records its argv, stdin and API-key env
var names to a file so the tests can assert on what the child actually got.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("CONVEYOR_AGENT_SUPERVISOR_ENABLED", "true")

from conveyor.agents import agent_supervisor as ags
from conveyor.agents.agent_supervisor import (
    AUTO_EXECUTOR_ORDER,
    PipishrimpExecutor,
    RoleConfig,
    _parse_pipishrimp_stream,
)
from conveyor.agents.supervisor_service import _UI_EXPOSED_EXECUTORS
from conveyor.core import provider_config
from conveyor.core.config import Settings
from tests.test_supervisor_pi_executor import _make_repo_and_worktree

SECRET = "sk-ant-test-pipishrimp-secret-value"
PROMPT = "PROMPT-MARKER-7431 please look at the parser"

ANALYST = RoleConfig(name="analyst", executor="pipishrimp", tools=["read"], location="worktree")
REVIEWER = RoleConfig(name="reviewer", executor="pipishrimp", tools=["read"], location="worktree")
IMPLEMENTER = RoleConfig(name="implementer", executor="pipishrimp", tools=["read", "write"], location="worktree")
COORDINATOR = RoleConfig(name="coordinator", executor="pipishrimp", tools=["read"], location="control_plane")

_RESULT_OK = {
    "type": "result", "costUsd": 0.0004, "durationMs": 847, "exitCode": 0,
    "filesChanged": ["app.py"], "isError": False, "result": "OK", "sessionId": "sess-1",
    "status": "complete", "toolCalls": 2,
    "usage": {"cacheWriteTokens": 3416, "inputTokens": 3420, "model": "claude-haiku-5-5", "outputTokens": 4},
}

# __MODE__ selects what the fake prints; __DUMP__ is where it records its inputs.
_FAKE = r'''#!__PY__
import json, os, sys
stdin_text = sys.stdin.read()
dump = {
    "argv": sys.argv[1:],
    "stdin": stdin_text,
    "api_key_env_names": sorted(k for k in os.environ if "API_KEY" in k),
    "cwd": os.getcwd(),
}
with open(__DUMP__, "w", encoding="utf-8") as fh:
    json.dump(dump, fh)
mode = __MODE__
result = __RESULT__
if mode == "ok":
    print(json.dumps({"type": "text_delta", "content": "O", "sessionId": "sess-1"}), flush=True)
    print(json.dumps({"type": "turn_complete", "tokenUsage": {}}), flush=True)
    print(json.dumps(result), flush=True)
elif mode == "is_error":
    result = dict(result, isError=True, status="error", result="rate limited upstream", exitCode=0)
    print(json.dumps(result), flush=True)
elif mode == "no_result":
    print(json.dumps({"type": "text_delta", "content": "partial"}), flush=True)
elif mode == "exit3":
    print(json.dumps(result), flush=True)
    sys.stderr.write("boom\n")
    sys.exit(3)
elif mode == "raw_exit1":
    for item in result:
        print(item if isinstance(item, str) else json.dumps(item), flush=True)
    sys.exit(1)
'''


def _write_fake(path: Path, dump: Path, mode: str, result: dict | None = None) -> Path:
    body = (
        _FAKE.replace("__PY__", sys.executable)
        .replace("__DUMP__", repr(str(dump)))
        .replace("__MODE__", repr(mode))
        .replace("__RESULT__", repr(result or _RESULT_OK))
    )
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_settings(tmp: Path) -> Settings:
    return Settings(
        telegram_bot_token="",
        telegram_allowed_user_id=0,
        codex_workspace_root=tmp,
        codex_bin="codex",
        codex_task_root=tmp / "tasks",
        codex_model=None,
        codex_timeout_seconds=60,
        telegram_progress_seconds=3,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=tmp / "memory",
        user_timezone="UTC",
        agent_supervisor_enabled=True,
        agent_supervisor_task_timeout_seconds=30,
    )


def _save_provider(settings: Settings, **overrides: str) -> None:
    payload = {
        "provider_id": "anthropic",
        "provider_name": "Anthropic",
        "model": "claude-haiku-5-5",
        "base_url": "https://api.anthropic.example/v1",
        "wire_api": "chat",
        "env_key": "ANTHROPIC_API_KEY",
        "api_key": SECRET,
    }
    payload.update(overrides)
    provider_config.save_provider_config(settings, payload)


def _base_env(tmp: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp),
        "CONVEYOR_ENV_FILE": str(tmp / ".env"),
    }
    env.update(extra)
    return env


_RESULT_FAILED_EMPTY = {
    "costUsd": None, "durationMs": 255, "exitCode": 1, "filesChanged": [], "isError": True,
    "result": "", "sessionId": "sess-1", "status": "failed", "toolCalls": 0, "type": "result", "usage": None,
}
# Provider rejection as pipishrimp streams it: an error event, then the result record.
_ERR_EVENT_PROVIDER = (
    '{"sessionId":"sess-1","turnId":"turn-1","seq":1,"type":"error","error":"model stream failed: '
    'provider http error: {\\"type\\":\\"error\\",\\"error\\":{\\"type\\":\\"not_found_error\\",'
    '\\"message\\":\\"model: no-such-model-xyz\\"},\\"request_id\\":\\"req_1\\"}"}'
)
_ERR_EVENT_WITH_KEY = (
    '{"sessionId":"sess-1","turnId":"turn-1","seq":1,"type":"error","error":"model stream failed: '
    'provider http error: invalid x-api-key sk-ant-abc123def456ghi789"}'
)
_RESULT_ACCEPTED = dict(_RESULT_OK, status="accepted", isError=False, exitCode=0, result="OK")
_RESULT_ACCEPT_FAILED = dict(_RESULT_OK, status="failed", isError=True, exitCode=1,
                             result="accept check failed: exit status 1")


class PipishrimpExecutorTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pipishrimp-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.settings = _make_settings(self.tmp)
        self.dump = self.tmp / "fake-dump.json"

    def _fake(self, mode: str = "ok", result: dict | None = None) -> Path:
        return _write_fake(self.tmp / f"fake-pipishrimp-{mode}", self.dump, mode, result)

    def _recorded(self) -> dict:
        return json.loads(self.dump.read_text(encoding="utf-8"))


class PipishrimpAvailabilityTests(PipishrimpExecutorTestBase):
    def test_unavailable_when_binary_missing(self) -> None:
        _save_provider(self.settings)
        with patch.dict(os.environ, _base_env(self.tmp, CONVEYOR_PIPISHRIMP_BIN=str(self.tmp / "nope")), clear=True):
            ok, reason = PipishrimpExecutor(self.settings).available()
        self.assertFalse(ok)
        self.assertIn("pi-shrimp", reason)

    def test_unavailable_without_saved_provider(self) -> None:
        fake = self._fake()
        with patch.dict(os.environ, _base_env(self.tmp, CONVEYOR_PIPISHRIMP_BIN=str(fake)), clear=True):
            ok, reason = PipishrimpExecutor(self.settings).available()
        self.assertFalse(ok)
        self.assertIn("模型提供商", reason)

    def test_available_with_binary_and_saved_provider_and_does_not_spawn(self) -> None:
        fake = self._fake()
        with patch.dict(os.environ, _base_env(self.tmp, CONVEYOR_PIPISHRIMP_BIN=str(fake)), clear=True):
            _save_provider(self.settings)
            ok, reason = PipishrimpExecutor(self.settings).available()
        self.assertTrue(ok, reason)
        self.assertEqual(reason, "ok")
        self.assertFalse(self.dump.exists(), "available() must not spawn the CLI")


class PipishrimpArgvTests(PipishrimpExecutorTestBase):
    def _argv(self, role: RoleConfig, cwd: str = "/tmp/wt") -> list[str]:
        with patch.dict(os.environ, _base_env(self.tmp, CONVEYOR_PIPISHRIMP_BIN="/bin/pipishrimp"), clear=True):
            _save_provider(self.settings)
            return PipishrimpExecutor(self.settings)._argv(role, cwd)

    def test_permission_mode_follows_role(self) -> None:
        expect = {"analyst": "allow-read-only", "reviewer": "allow-read-only",
                  "implementer": "allow-all", "coordinator": "deny"}
        for role in (ANALYST, REVIEWER, IMPLEMENTER, COORDINATOR):
            argv = self._argv(role)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], expect[role.name], role.name)

    def test_fixed_flags_provider_model_and_stdin_marker(self) -> None:
        argv = self._argv(ANALYST, "/tmp/wt")
        self.assertEqual(argv[0], "/bin/pipishrimp")
        self.assertEqual(argv[1:3], ["run", "--json"])
        for flag in ("-q", "--no-plugins", "--no-context-files"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("-C") + 1], "/tmp/wt")
        self.assertEqual(argv[argv.index("--provider") + 1], "anthropic")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(argv[argv.index("--base-url") + 1], "https://api.anthropic.example/v1")
        self.assertEqual(argv[-1], "-")

    def test_official_default_host_gets_no_base_url(self) -> None:
        with patch.dict(os.environ, _base_env(self.tmp, CONVEYOR_PIPISHRIMP_BIN="/bin/pipishrimp", DEEPSEEK_API_KEY=SECRET), clear=True):
            _save_provider(self.settings, provider_id="deepseek", provider_name="DeepSeek",
                           base_url="https://api.deepseek.com/v1", env_key="DEEPSEEK_API_KEY")
            argv = PipishrimpExecutor(self.settings)._argv(ANALYST, "/tmp/wt")
        self.assertNotIn("--base-url", argv)

    def test_api_key_never_on_argv(self) -> None:
        for role in (ANALYST, IMPLEMENTER):
            self.assertNotIn(SECRET, " ".join(self._argv(role)))


class PipishrimpParserTests(unittest.TestCase):
    def _ndjson(self, *records: dict, extra: list[str] | None = None) -> str:
        lines = [json.dumps(r) for r in records]
        lines.extend(extra or [])
        return "\n".join(lines) + "\n"

    def test_success_record_maps_meta_and_usage(self) -> None:
        text, meta = _parse_pipishrimp_stream(self._ndjson(
            {"type": "text_delta", "content": "O"}, {"type": "turn_complete"}, _RESULT_OK))
        self.assertEqual(text, "OK")
        self.assertFalse(meta["is_error"])
        self.assertEqual(meta["cost_usd"], 0.0004)
        self.assertEqual(meta["files_changed"], ["app.py"])
        self.assertEqual(meta["tool_calls"], 2)
        self.assertEqual(meta["session_id"], "sess-1")
        self.assertEqual(meta["usage"], {"input_tokens": 3420, "output_tokens": 4})
        self.assertNotIn("cached_input_tokens", meta["usage"])

    def test_last_result_record_wins(self) -> None:
        first = dict(_RESULT_OK, result="first")
        text, _ = _parse_pipishrimp_stream(self._ndjson(first, _RESULT_OK))
        self.assertEqual(text, "OK")

    def test_no_result_record_fails_closed(self) -> None:
        text, meta = _parse_pipishrimp_stream(self._ndjson({"type": "text_delta", "content": "x"}, extra=["not json"]))
        self.assertEqual(text, "")
        self.assertTrue(meta["is_error"])
        self.assertEqual(meta["error_kind"], "executor_error")
        self.assertIn("no result record", meta["error"])

    def test_is_error_and_non_complete_status_fail_with_truncated_text(self) -> None:
        long_text = "x" * 500
        _, meta = _parse_pipishrimp_stream(self._ndjson(dict(_RESULT_OK, isError=True, result=long_text)))
        self.assertTrue(meta["is_error"])
        self.assertEqual(len(meta["error"]), 300)
        _, meta2 = _parse_pipishrimp_stream(self._ndjson(dict(_RESULT_OK, status="cancelled", result="stopped")))
        self.assertTrue(meta2["is_error"])
        self.assertEqual(meta2["error"], "stopped")

    def test_accepted_status_is_success(self) -> None:
        text, meta = _parse_pipishrimp_stream(self._ndjson(_RESULT_ACCEPTED))
        self.assertEqual(text, "OK")
        self.assertFalse(meta["is_error"])
        self.assertEqual(meta["subtype"], "success")
        self.assertNotIn("error_kind", meta)

    def test_accepted_status_with_is_error_still_fails(self) -> None:
        _, meta = _parse_pipishrimp_stream(self._ndjson(dict(_RESULT_ACCEPTED, isError=True)))
        self.assertTrue(meta["is_error"])

    def test_failed_accept_uses_result_text_as_error(self) -> None:
        text, meta = _parse_pipishrimp_stream(self._ndjson(_RESULT_ACCEPT_FAILED))
        self.assertEqual(text, "accept check failed: exit status 1")
        self.assertTrue(meta["is_error"])
        self.assertEqual(meta["error"], "accept check failed: exit status 1")
        self.assertEqual(meta["error_kind"], "executor_error")

    def test_provider_error_event_surfaces_when_result_text_empty(self) -> None:
        text, meta = _parse_pipishrimp_stream(
            _ERR_EVENT_PROVIDER + "\n" + json.dumps(_RESULT_FAILED_EMPTY) + "\n")
        self.assertEqual(text, "")
        self.assertTrue(meta["is_error"])
        self.assertIn("not_found_error", meta["error"])
        self.assertIn("model: no-such-model-xyz", meta["error"])
        self.assertEqual(meta["error_kind"], "provider_error")

    def test_result_text_wins_over_error_event(self) -> None:
        _, meta = _parse_pipishrimp_stream(self._ndjson(
            {"type": "error", "error": "earlier event"}, dict(_RESULT_FAILED_EMPTY, result="real detail")))
        self.assertEqual(meta["error"], "real detail")
        self.assertEqual(meta["error_kind"], "executor_error")

    def test_error_event_without_provider_marker_is_executor_error(self) -> None:
        _, meta = _parse_pipishrimp_stream(self._ndjson(
            {"type": "error", "error": {"code": "boom"}}, _RESULT_FAILED_EMPTY))
        self.assertEqual(meta["error_kind"], "executor_error")
        self.assertIn('"code": "boom"', meta["error"])

    def test_error_event_text_is_redacted(self) -> None:
        _, meta = _parse_pipishrimp_stream(self._ndjson(
            {"type": "error", "error": "provider http error: sk-ant-abc123def456ghi789"}, _RESULT_FAILED_EMPTY))
        self.assertNotIn("sk-ant-abc123def456ghi789", meta["error"])
        self.assertIn("[REDACTED]", meta["error"])

    def test_no_error_event_and_empty_result_keeps_status_fallback(self) -> None:
        _, meta = _parse_pipishrimp_stream(self._ndjson(_RESULT_FAILED_EMPTY))
        self.assertEqual(meta["error"], "pipishrimp status failed")
        self.assertEqual(meta["error_kind"], "executor_error")


class PipishrimpRunTests(PipishrimpExecutorTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo, self.wt, self.head = _make_repo_and_worktree(self.tmp)
        self.task = ags.create_task(self.settings, goal="pipishrimp run",
                                    repo_path=str(self.repo), worktree_path=str(self.wt),
                                    base_sha=self.head)
        ags.dispatch_task(self.settings, self.task["id"], worktree_path=str(self.wt))

    def _run(self, role: RoleConfig, fake: Path, *, prompt: str = PROMPT):
        with patch.dict(os.environ, _base_env(self.tmp, CONVEYOR_PIPISHRIMP_BIN=str(fake),
                                              OPENAI_API_KEY="sk-openai-other",
                                              DEEPSEEK_API_KEY="sk-deepseek-other"), clear=True):
            _save_provider(self.settings)
            return asyncio.run(PipishrimpExecutor(self.settings).run(
                role=role, prompt=prompt, worktree_path=str(self.wt),
                timeout_seconds=30, task_id=self.task["id"]))

    def test_success_path(self) -> None:
        result = self._run(ANALYST, self._fake("ok"))
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.output, "OK")
        meta = result.evidence.get("meta", {})
        self.assertEqual(meta["cost_usd"], 0.0004)
        self.assertEqual(meta["files_changed"], ["app.py"])
        self.assertEqual(meta["tool_calls"], 2)
        self.assertEqual(meta["usage"]["input_tokens"], 3420)

    def test_is_error_run_fails_with_error_text(self) -> None:
        result = self._run(ANALYST, self._fake("is_error"))
        self.assertFalse(result.success)
        self.assertIn("rate limited upstream", result.error)

    def test_no_result_run_fails(self) -> None:
        result = self._run(ANALYST, self._fake("no_result"))
        self.assertFalse(result.success)
        self.assertIn("no result record", result.error)

    def test_accepted_run_succeeds(self) -> None:
        result = self._run(ANALYST, self._fake("ok", _RESULT_ACCEPTED))
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.output, "OK")
        self.assertFalse(result.evidence.get("meta", {}).get("is_error"))

    def test_failed_accept_run_fails_with_result_text(self) -> None:
        result = self._run(ANALYST, self._fake("raw_exit1", [json.dumps(_RESULT_ACCEPT_FAILED)]))
        self.assertFalse(result.success)
        self.assertIn("accept check failed: exit status 1", result.error)

    def test_provider_error_event_reaches_execution_error(self) -> None:
        result = self._run(ANALYST, self._fake("raw_exit1", [_ERR_EVENT_PROVIDER, json.dumps(_RESULT_FAILED_EMPTY)]))
        self.assertFalse(result.success)
        self.assertIn("not_found_error", result.error)
        self.assertIn("model: no-such-model-xyz", result.error)
        self.assertNotEqual(result.error, "pipishrimp status failed")
        meta = result.evidence.get("meta", {})
        self.assertEqual(meta.get("error_kind"), "provider_error")

    def test_provider_error_detail_is_redacted_end_to_end(self) -> None:
        result = self._run(ANALYST, self._fake("raw_exit1", [_ERR_EVENT_WITH_KEY, json.dumps(_RESULT_FAILED_EMPTY)]))
        self.assertFalse(result.success)
        self.assertIn("provider http error", result.error)
        self.assertNotIn("sk-ant-abc123def456ghi789", result.error)
        self.assertNotIn("sk-ant-abc123def456ghi789", json.dumps(result.evidence))

    def test_non_zero_exit_fails(self) -> None:
        result = self._run(IMPLEMENTER, self._fake("exit3"))
        self.assertFalse(result.success)
        self.assertEqual(result.evidence.get("return_code"), 3)

    def test_argv_stdin_cwd_and_secret_handling(self) -> None:
        for role, mode in ((ANALYST, "allow-read-only"), (REVIEWER, "allow-read-only"),
                           (IMPLEMENTER, "allow-all"), (COORDINATOR, "deny")):
            self.dump.unlink(missing_ok=True)
            result = self._run(role, self._fake("ok"))
            self.assertTrue(result.success, result.error)
            rec = self._recorded()
            argv = rec["argv"]
            self.assertEqual(argv[argv.index("--permission-mode") + 1], mode, role.name)
            self.assertEqual(Path(argv[argv.index("-C") + 1]).resolve(), Path(rec["cwd"]).resolve())
            if role.location == "worktree":
                self.assertEqual(Path(rec["cwd"]).resolve(), self.wt.resolve())
            else:
                self.assertNotEqual(Path(rec["cwd"]).resolve(), self.wt.resolve())
            self.assertEqual(argv[-1], "-")
            self.assertIn(PROMPT, rec["stdin"])
            self.assertNotIn(PROMPT, " ".join(argv))
            self.assertNotIn(SECRET, " ".join(argv))
            self.assertNotIn(SECRET, rec["stdin"])

    def test_child_env_gets_only_the_saved_provider_key(self) -> None:
        result = self._run(ANALYST, self._fake("ok"))
        self.assertTrue(result.success, result.error)
        self.assertEqual(self._recorded()["api_key_env_names"], ["ANTHROPIC_API_KEY"])

    def test_child_env_without_saved_provider_has_no_api_key(self) -> None:
        with patch.dict(os.environ, _base_env(self.tmp, ANTHROPIC_API_KEY=SECRET,
                                              OPENAI_API_KEY="sk-openai-other"), clear=True):
            env = ags._child_env(self.settings, executors="pipishrimp")
        self.assertEqual([k for k in env if "API_KEY" in k], [])


class PipishrimpRegistrationTests(unittest.TestCase):
    def test_not_in_auto_order_but_selectable(self) -> None:
        self.assertNotIn("pipishrimp", AUTO_EXECUTOR_ORDER)
        self.assertIn(("pipishrimp", "pi-shrimp"), _UI_EXPOSED_EXECUTORS)

    def test_get_executor_returns_pipishrimp(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="pipishrimp-reg-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        with patch.dict(os.environ, _base_env(tmp, CONVEYOR_PIPISHRIMP_BIN="/bin/pipishrimp"), clear=True):
            self.assertIsInstance(ags.get_executor(_make_settings(tmp), "pipishrimp"), PipishrimpExecutor)


if __name__ == "__main__":
    unittest.main()
