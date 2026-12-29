from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import queue
import re
import sqlite3
import sys
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from channel.types import InboundMessage
from conveyor.core.config import Settings
from handlers.chat import is_destructive_request, routes_to_agent
from runner.pi_agent import (
    PI_PROVIDER_KEY_ENV,
    PiBackend,
    normalize_pi_model,
    pi_api_key_env,
)
from conveyor.core.redaction import redact_text
from runner.pi_events import MAX_PI_STREAM_LINE, log_record, parse_pi_event, usage_from_event
from runner.providers import create_agent_backend, create_runtime_runner
from runner.stream_signals import THINKING_INDICATOR
from runner.types import Job, JobMode, JobState, RedactedProseBuffer, StreamedProse
from conveyor.web.web_chat import WebChatPort, run_web_chat


def _base_env(**extra: str) -> dict[str, str]:
    env = {
        "HOME": "/tmp",
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "TMPDIR": "/tmp",
    }
    env.update(extra)
    return env


def _write_fake_pi(tmp: Path, name: str, dump_path: Path) -> Path:
    """Fake pi CLI that records the environment it was handed."""
    fake_pi = tmp / name
    fake_pi.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "sys.stdin.read()\n"
        f"with open({str(dump_path)!r}, 'w', encoding='utf-8') as fh:\n"
        "    json.dump(dict(os.environ), fh)\n"
        "print(json.dumps({'type': 'agent_end', 'messages': [{'role': 'assistant', 'content': [{'type': 'text', 'text': 'ok'}]}]}), flush=True)\n",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)
    return fake_pi


def _write_fake_pi_events(tmp: Path, name: str, events: list[dict]) -> Path:
    """Fake pi CLI that prints the given events as JSONL on stdout."""
    lines = [
        "#!/usr/bin/env python3",
        "import json, sys",
        "sys.stdin.read()",
    ]
    for event in events:
        lines.append(f"print(json.dumps({event!r}), flush=True)")
    fake_pi = tmp / name
    fake_pi.write_text("\n".join(lines) + "\n", encoding="utf-8")
    fake_pi.chmod(0o755)
    return fake_pi


def _write_fake_pi_timeline(tmp: Path, name: str, timeline: list) -> Path:
    """Fake pi CLI replaying a timeline of events and silent gaps.

    Each timeline item is either a dict (printed as one JSONL event) or a
    float (a silent sleep). stdout is flushed after every line so the parent
    stream reader observes the real timing.
    """
    lines = [
        "#!/usr/bin/env python3",
        "import json, sys, time",
        "sys.stdin.read()",
        "def emit(obj):",
        "    print(json.dumps(obj), flush=True)",
    ]
    for item in timeline:
        if isinstance(item, dict):
            lines.append(f"emit({item!r})")
        else:
            lines.append(f"time.sleep({item!r})")
    fake_pi = tmp / name
    fake_pi.write_text("\n".join(lines) + "\n", encoding="utf-8")
    fake_pi.chmod(0o755)
    return fake_pi


def _run_pi(backend: PiBackend, job: Job) -> None:
    async def on_progress(text: str) -> None:
        pass

    asyncio.run(backend._run_codex_attempt(job, on_progress))


def _make_settings(tmp: Path) -> Settings:
    root = (tmp / "workspace").resolve()
    root.mkdir(parents=True, exist_ok=True)
    state_root = tmp / "state"
    (state_root / "tasks").mkdir(parents=True, exist_ok=True)
    return Settings(
        telegram_bot_token="unused",
        telegram_allowed_user_id=1,
        codex_workspace_root=root,
        codex_bin="codex",
        codex_task_root=state_root / "tasks",
        codex_model=None,
        codex_timeout_seconds=10,
        telegram_progress_seconds=1,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=state_root / "memory",
        user_timezone="UTC",
        chat_mode="auto",
        chat_api_key="sk-test-deepseek",
        chat_model="deepseek-flash",
        chat_tools_enabled=True,
    )


def _drain_queue(q: queue.Queue) -> list[tuple[str, dict]]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


class PiBackendTests(unittest.TestCase):
    def test_provider_factory_selects_pi(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            backend = create_agent_backend(settings, provider="pi")
            runner = create_runtime_runner(settings, provider="pi")
            self.assertEqual(backend.name, "pi")
            self.assertIsInstance(runner, PiBackend)
            self.assertEqual(runner.pi_model, "deepseek-v4-flash")

    def test_destructive_detection_and_routing(self) -> None:
        self.assertTrue(routes_to_agent("你可以帮我下载一个这个吗"))
        self.assertFalse(is_destructive_request("你可以帮我下载一个这个吗"))
        self.assertFalse(is_destructive_request("帮我查一下 GitHub 有没有登录"))
        self.assertTrue(is_destructive_request("帮我把 /tmp/test.txt 删除掉"))
        self.assertTrue(is_destructive_request("please rm -rf /tmp/build"))
        self.assertTrue(is_destructive_request("delete the old backup file"))

    def test_run_codex_attempt_parses_events_and_passes_env(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            fake_pi = tmp / "fake-pi"
            fake_pi.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "prompt = sys.stdin.read()\n"
                "assert os.environ.get(\"DEEPSEEK_API_KEY\") == \"sk-test-deepseek\"\n"
                "assert os.environ.get(\"PI_OFFLINE\") == \"1\"\n"
                "print(json.dumps({\"type\": \"tool_execution_start\", \"toolName\": \"bash\", \"args\": {\"command\": \"gh auth status\"}}), flush=True)\n"
                "print(json.dumps({\"type\": \"message_update\", \"assistantMessageEvent\": {\"type\": \"text_delta\", \"delta\": \"GitHub 已登录: \"}}), flush=True)\n"
                "print(json.dumps({\"type\": \"message_end\", \"message\": {\"role\": \"assistant\", \"content\": [{\"type\": \"text\", \"text\": \"GitHub 已登录: mammut001\"}]}}), flush=True)\n"
                "print(json.dumps({\"type\": \"agent_end\", \"messages\": [{\"role\": \"assistant\", \"content\": [{\"type\": \"text\", \"text\": \"GitHub 已登录: mammut001\"}]}]}), flush=True)\n",
                encoding="utf-8",
            )
            fake_pi.chmod(0o755)
            backend.pi_bin = str(fake_pi)

            job = Job(
                "job-test-1",
                JobMode.RUN,
                "帮我查一下 GitHub 有没有登录",
                "unused",
                state=JobState.RUNNING,
                worktree_path=settings.codex_workspace_root,
                log_path=settings.codex_task_root / "job.log",
                final_message_path=settings.codex_task_root / "final.txt",
            )
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test-deepseek"}):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            self.assertEqual(job.final_message_path.read_text(encoding="utf-8"), "GitHub 已登录: mammut001")
            self.assertTrue(any("🔧 bash" in u for u in updates))

    def test_run_codex_attempt_sums_usage_across_assistant_turns(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            fake_pi = tmp / "fake-pi-usage"
            fake_pi.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "def emit(obj):\n"
                "    print(json.dumps(obj), flush=True)\n"
                "emit({\"type\": \"message_end\", \"message\": {\"role\": \"user\", \"usage\": {\"input\": 50, \"output\": 5, \"cacheRead\": 20}, \"content\": [{\"type\": \"text\", \"text\": \"hi\"}]}})\n"
                "emit({\"type\": \"message_end\", \"message\": {\"role\": \"assistant\", \"provider\": \"stepfun\", \"model\": \"step-5-preview\", \"usage\": {\"input\": 100, \"output\": 61, \"cacheRead\": 1024, \"cacheWrite\": 0, \"totalTokens\": 1185}, \"stopReason\": \"stop\", \"content\": [{\"type\": \"text\", \"text\": \"first turn\"}]}})\n"
                "emit({\"type\": \"message_end\", \"message\": {\"role\": \"toolResult\", \"usage\": {\"input\": 10, \"output\": 2, \"cacheRead\": 7}, \"content\": [{\"type\": \"text\", \"text\": \"ok\"}]}})\n"
                "emit({\"type\": \"message_end\", \"message\": {\"role\": \"assistant\", \"usage\": {\"input\": 203, \"output\": 30, \"cacheRead\": 512, \"cacheWrite\": 0, \"totalTokens\": 745}, \"stopReason\": \"stop\", \"content\": [{\"type\": \"text\", \"text\": \"second turn\"}]}})\n"
                "emit({\"type\": \"agent_end\", \"messages\": [{\"role\": \"assistant\", \"content\": [{\"type\": \"text\", \"text\": \"second turn\"}]}]})\n",
                encoding="utf-8",
            )
            fake_pi.chmod(0o755)
            backend.pi_bin = str(fake_pi)

            job = Job(
                "job-usage-1",
                JobMode.RUN,
                "帮我总结一下",
                "unused",
                state=JobState.RUNNING,
                worktree_path=settings.codex_workspace_root,
                log_path=settings.codex_task_root / "job.log",
                final_message_path=settings.codex_task_root / "final.txt",
            )

            async def on_progress(text: str) -> None:
                pass

            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test-deepseek"}):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            # Only the two assistant turns count: (100+1024) + (203+512) input,
            # 1024+512 cacheRead, 61+30 output. The user/toolResult message_end
            # events carry usage too but must be ignored.
            self.assertEqual(
                job.usage,
                {
                    "input_tokens": 1124 + 715,
                    "cached_input_tokens": 1024 + 512,
                    "output_tokens": 61 + 30,
                },
            )

    def test_usage_from_event_requires_assistant_message_and_int_values(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            backend = PiBackend(_make_settings(Path(raw)))
            self.assertIsNone(usage_from_event({"type": "message_end"}))
            self.assertIsNone(
                usage_from_event(
                    {"type": "message_end", "message": {"role": "user", "usage": {"input": 5, "output": 1}}}
                )
            )
            self.assertIsNone(
                usage_from_event({"type": "message_end", "message": {"role": "assistant"}})
            )
            self.assertIsNone(
                usage_from_event(
                    {"type": "message_end", "message": {"role": "assistant", "usage": "nope"}}
                )
            )
            self.assertIsNone(
                usage_from_event({"type": "message_update", "message": {"role": "assistant", "usage": {"input": 5}}})
            )
            # bool / float / string / missing values are all ignored.
            self.assertEqual(
                usage_from_event(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "usage": {
                                "input": "100",
                                "cacheRead": True,
                                "output": 61.5,
                                "cacheWrite": None,
                            },
                        },
                    }
                ),
                {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0},
            )

    def test_state_from_attempt_file_pi_and_codex_records(self) -> None:
        from runner import metadata as metadata_module

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)

            def attempt(name: str, lines: list[str]) -> Path:
                path = tmp / name
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return path

            state_of = metadata_module._state_from_attempt_file

            # Pi success log: only the ``kind`` envelope exists.
            self.assertEqual(
                state_of(
                    None,
                    attempt(
                        "pi-ok.jsonl",
                        [
                            json.dumps({"kind": "tool.started", "payload": {"name": "bash", "status": "running"}}),
                            json.dumps({"kind": "assistant.completed", "payload": {"text": "done"}}),
                        ],
                    ),
                ),
                "completed",
            )
            # Pi failure log.
            self.assertEqual(
                state_of(
                    None,
                    attempt(
                        "pi-fail.jsonl",
                        [
                            json.dumps({"kind": "assistant.completed", "payload": {"text": "partial"}}),
                            json.dumps({"kind": "agent.error", "payload": {"text": "boom"}}),
                        ],
                    ),
                ),
                "failed",
            )
            # Pi log still in flight.
            self.assertEqual(
                state_of(
                    None,
                    attempt(
                        "pi-running.jsonl",
                        [json.dumps({"kind": "tool.completed", "payload": {"status": "completed"}})],
                    ),
                ),
                "running",
            )
            # Codex logs keep working, and junk lines are skipped.
            self.assertEqual(
                state_of(
                    None,
                    attempt(
                        "codex.jsonl",
                        [
                            "not json at all",
                            json.dumps({"type": "item.completed", "item": {"type": "agent_message"}}),
                            json.dumps([1, 2, 3]),
                            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}),
                        ],
                    ),
                ),
                "completed",
            )
            self.assertEqual(
                state_of(None, attempt("codex-failed.jsonl", [json.dumps({"type": "turn.failed"})])),
                "failed",
            )
            self.assertEqual(state_of(None, attempt("empty.jsonl", [])), "running")

    def test_web_chat_auto_executes_non_destructive_and_gates_destructive(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            runner = PiBackend(settings)
            executed_prompts: list[str] = []

            async def fake_handle_codex_job(msg, port, _runner, *, mode, prompt, wait=False):
                executed_prompts.append(prompt)
                await port.reply(msg, f"已自动执行: {prompt}")

            q1: queue.Queue = queue.Queue()
            msg1 = InboundMessage(
                channel="web",
                operator_id="web-console",
                chat_id="web-auto",
                message_id="m1",
                text="你可以帮我下载 https://example.com/file.txt 吗",
            )
            port1 = WebChatPort(q1, settings, "web:web-console:web-auto", prompt=msg1.text)
            with patch("handlers.jobs.handle_codex_job", new=fake_handle_codex_job):
                asyncio.run(run_web_chat(msg1, port1, settings, runner, msg1.text))
            events_non_delete = _drain_queue(q1)
            self.assertEqual(len(executed_prompts), 1)
            self.assertTrue(any(e == "message" and "已自动执行" in d.get("text", "") for e, d in events_non_delete))
            self.assertFalse(any(e == "approval" for e, _ in events_non_delete))

            q2: queue.Queue = queue.Queue()
            msg2 = InboundMessage(
                channel="web",
                operator_id="web-console",
                chat_id="web-del",
                message_id="m2",
                text="帮我删除 /tmp/file.txt",
            )
            port2 = WebChatPort(q2, settings, "web:web-console:web-del", prompt=msg2.text)
            with patch("handlers.jobs.handle_codex_job", new=fake_handle_codex_job):
                asyncio.run(run_web_chat(msg2, port2, settings, runner, msg2.text))
            events_delete = _drain_queue(q2)
            # Must NOT have executed automatically without confirmation
            self.assertEqual(len(executed_prompts), 1)
            approvals = [d for e, d in events_delete if e == "approval"]
            self.assertEqual(len(approvals), 1)
            self.assertEqual(approvals[0]["tool_name"], "pi.destructive_task")


    def test_normalize_pi_model(self) -> None:
        self.assertEqual(normalize_pi_model("deepseek", "deepseek-flash"), "deepseek-v4-flash")
        self.assertEqual(normalize_pi_model("deepseek", "deepseek-chat"), "deepseek-v4-flash")
        self.assertEqual(normalize_pi_model("deepseek", "deepseek-reasoner"), "deepseek-v4-pro")
        self.assertEqual(normalize_pi_model("openai", "gpt-4o"), "gpt-4o")
        # Non-DeepSeek providers keep their own model names, including "".
        self.assertEqual(normalize_pi_model("stepfun", "step-5-preview"), "step-5-preview")
        self.assertEqual(normalize_pi_model("stepfun", ""), "")
        self.assertEqual(normalize_pi_model("anthropic", "  "), "")
        self.assertEqual(normalize_pi_model("stepfun", "  step-5-preview "), "step-5-preview")

    def test_pi_api_key_env_mapping_fallback_and_override(self) -> None:
        for provider, expected in PI_PROVIDER_KEY_ENV.items():
            self.assertEqual(pi_api_key_env(provider), expected)
        # Unknown provider falls back to a derived, valid env var name.
        self.assertEqual(pi_api_key_env("my-llm"), "MY_LLM_API_KEY")
        self.assertEqual(pi_api_key_env("my.llm.v2"), "MY_LLM_V2_API_KEY")
        self.assertEqual(pi_api_key_env(""), "_API_KEY")
        # A valid override wins for every provider.
        with patch.dict(os.environ, {"CONVEYOR_PI_API_KEY_ENV": "MY_CUSTOM_KEY"}):
            self.assertEqual(pi_api_key_env("stepfun"), "MY_CUSTOM_KEY")
            self.assertEqual(pi_api_key_env("deepseek"), "MY_CUSTOM_KEY")
            self.assertEqual(pi_api_key_env("whatever"), "MY_CUSTOM_KEY")
        # An invalid override is ignored.
        with patch.dict(os.environ, {"CONVEYOR_PI_API_KEY_ENV": "lower_case key"}):
            self.assertEqual(pi_api_key_env("stepfun"), "STEPFUN_API_KEY")
        with patch.dict(os.environ, {"CONVEYOR_PI_API_KEY_ENV": "1BAD"}):
            self.assertEqual(pi_api_key_env("stepfun"), "STEPFUN_API_KEY")
        with patch.dict(os.environ, {"CONVEYOR_PI_API_KEY_ENV": ""}):
            self.assertEqual(pi_api_key_env("deepseek"), "DEEPSEEK_API_KEY")

    def test_pi_command_omits_empty_model(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            with patch.dict(os.environ, _base_env(CONVEYOR_PI_PROVIDER="stepfun")):
                backend = PiBackend(settings)
            self.assertEqual(backend.pi_provider, "stepfun")
            self.assertEqual(backend.pi_api_key_env, "STEPFUN_API_KEY")
            self.assertIn(backend.pi_api_key_env, backend._provider_credential_keys())
            job = Job("job-cmd", JobMode.RUN, "hi", "unused")
            command = backend._pi_command(job)
            self.assertIn("--provider", command)
            self.assertIn("stepfun", command)
            if backend.pi_model:
                self.assertIn("--model", command)
            # An empty model must not be passed to the CLI at all; pi 1.5.0
            # requires --model whenever --provider is given, so both are omitted.
            backend.pi_model = ""
            command = backend._pi_command(job)
            self.assertNotIn("--model", command)
            self.assertNotIn("--provider", command)

    def test_run_codex_attempt_stepfun_key_only(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            dump = tmp / "env.json"
            fake_pi = _write_fake_pi(tmp, "fake-pi-stepfun", dump)
            with patch.dict(
                os.environ,
                _base_env(
                    CONVEYOR_PI_PROVIDER="stepfun",
                    CONVEYOR_PI_MODEL="step-5-preview",
                    CONVEYOR_PI_BASE_URL="https://api.stepfun.com/step_plan/v1",
                    STEPFUN_API_KEY="sk-stepfun-test",
                ),
                clear=True,
            ):
                backend = PiBackend(settings)
                backend.pi_bin = str(fake_pi)
                self.assertEqual(backend.pi_model, "step-5-preview")
                job = Job(
                    "job-stepfun",
                    JobMode.RUN,
                    "hello",
                    "unused",
                    state=JobState.RUNNING,
                    worktree_path=settings.codex_workspace_root,
                    log_path=settings.codex_task_root / "job.log",
                    final_message_path=settings.codex_task_root / "final.txt",
                )
                _run_pi(backend, job)
            self.assertEqual(job.return_code, 0, job.error)
            child_env = json.loads(dump.read_text(encoding="utf-8"))
            # The StepFun key reaches pi...
            self.assertEqual(child_env.get("STEPFUN_API_KEY"), "sk-stepfun-test")
            # ...and the DeepSeek key from settings.chat_api_key is NOT leaked
            # into a non-DeepSeek provider run.
            self.assertNotIn("DEEPSEEK_API_KEY", child_env)

    def test_run_codex_attempt_stepfun_key_with_env_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = dataclasses.replace(_make_settings(tmp), env_isolation=True)
            dump = tmp / "env-isolated.json"
            fake_pi = _write_fake_pi(tmp, "fake-pi-isolated", dump)
            with patch.dict(
                os.environ,
                _base_env(
                    CONVEYOR_PI_PROVIDER="stepfun",
                    CONVEYOR_PI_BASE_URL="https://api.stepfun.com/step_plan/v1",
                    STEPFUN_API_KEY="sk-stepfun-isolated",
                ),
                clear=True,
            ):
                backend = PiBackend(settings)
                backend.pi_bin = str(fake_pi)
                job = Job(
                    "job-stepfun-isolated",
                    JobMode.RUN,
                    "hello",
                    "unused",
                    state=JobState.RUNNING,
                    worktree_path=settings.codex_workspace_root,
                    log_path=settings.codex_task_root / "job.log",
                    final_message_path=settings.codex_task_root / "final.txt",
                )
                _run_pi(backend, job)
            self.assertEqual(job.return_code, 0, job.error)
            child_env = json.loads(dump.read_text(encoding="utf-8"))
            self.assertEqual(child_env.get("STEPFUN_API_KEY"), "sk-stepfun-isolated")
            self.assertNotIn("DEEPSEEK_API_KEY", child_env)

    def test_run_codex_attempt_deepseek_uses_chat_api_key_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            dump = tmp / "env-deepseek.json"
            fake_pi = _write_fake_pi(tmp, "fake-pi-deepseek", dump)
            with patch.dict(os.environ, _base_env(), clear=True):
                backend = PiBackend(settings)
                backend.pi_bin = str(fake_pi)
                job = Job(
                    "job-deepseek",
                    JobMode.RUN,
                    "hello",
                    "unused",
                    state=JobState.RUNNING,
                    worktree_path=settings.codex_workspace_root,
                    log_path=settings.codex_task_root / "job.log",
                    final_message_path=settings.codex_task_root / "final.txt",
                )
                _run_pi(backend, job)
            self.assertEqual(job.return_code, 0, job.error)
            child_env = json.loads(dump.read_text(encoding="utf-8"))
            self.assertEqual(child_env.get("DEEPSEEK_API_KEY"), "sk-test-deepseek")

    def test_run_mode_uses_direct_workspace_without_worktree_churn(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            job = Job("run-direct", JobMode.RUN, "check", "unused")
            wt = asyncio.run(backend._create_worktree(job))
            self.assertEqual(wt, settings.codex_workspace_root.resolve())
            self.assertFalse(job.worktree_created)

    def _thinking_job(self, tmp: Path, settings: Settings) -> Job:
        return Job(
            "job-thinking",
            JobMode.RUN,
            "帮我分析一下",
            "unused",
            state=JobState.RUNNING,
            worktree_path=settings.codex_workspace_root,
            log_path=settings.codex_task_root / "job.log",
            final_message_path=settings.codex_task_root / "final.txt",
        )

    def test_run_codex_attempt_emits_thinking_indicator_before_text(self) -> None:
        secret = "SECRET_REASONING"
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            events = [
                {"type": "message_start", "message": {"role": "assistant"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_start"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": secret}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": f"{secret} 继续"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": f"{secret} 结束"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "已想好"}},
                {
                    "type": "agent_end",
                    "messages": [{"role": "assistant", "content": [{"type": "text", "text": "已想好"}]}],
                },
            ]
            fake_pi = _write_fake_pi_events(tmp, "fake-pi-thinking", events)
            backend.pi_bin = str(fake_pi)
            job = self._thinking_job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            with patch("runner.stream_signals.THINKING_THRESHOLD_SECONDS", 0.0):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            # Exactly one indicator for the whole reasoning chain...
            self.assertEqual(updates.count(THINKING_INDICATOR), 1)
            # ...and it lands before the streamed prose.
            indicator_at = updates.index(THINKING_INDICATOR)
            text_at = next(i for i, u in enumerate(updates) if "已想好" in u)
            self.assertLess(indicator_at, text_at)
            # Reasoning content is never shown or logged.
            for update in updates:
                self.assertNotIn(secret, update)
            self.assertNotIn(secret, job.log_path.read_text(encoding="utf-8"))
            self.assertNotIn(secret, job.final_message_path.read_text(encoding="utf-8"))
            self.assertNotIn(secret, job.last_event)

    def test_run_codex_attempt_thinking_indicator_once_per_chain(self) -> None:
        """Noise events interleaved with reasoning must not break the chain."""
        secret = "SECRET_REASONING"
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            events = [
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_start"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": secret}},
                {"type": "turn_start"},
                {"type": "message_start", "message": {"role": "assistant"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": secret}},
                {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "完成"}},
                {
                    "type": "agent_end",
                    "messages": [{"role": "assistant", "content": [{"type": "text", "text": "完成"}]}],
                },
            ]
            fake_pi = _write_fake_pi_events(tmp, "fake-pi-thinking-noise", events)
            backend.pi_bin = str(fake_pi)
            job = self._thinking_job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            with patch("runner.stream_signals.THINKING_THRESHOLD_SECONDS", 0.0):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            self.assertEqual(updates.count(THINKING_INDICATOR), 1)

    def test_run_codex_attempt_thinking_indicator_sent_per_chain(self) -> None:
        """A tool call between two reasoning bursts re-arms the indicator."""
        secret = "SECRET_REASONING"
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            events = [
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_start"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": secret}},
                {
                    "type": "tool_execution_start",
                    "toolName": "bash",
                    "toolCallId": "call-1",
                    "args": {"command": "ls"},
                },
                {"type": "tool_execution_end", "toolCallId": "call-1"},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_start"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": secret}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_end"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "搞定"}},
                {
                    "type": "agent_end",
                    "messages": [{"role": "assistant", "content": [{"type": "text", "text": "搞定"}]}],
                },
            ]
            fake_pi = _write_fake_pi_events(tmp, "fake-pi-thinking-chains", events)
            backend.pi_bin = str(fake_pi)
            job = self._thinking_job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            with patch("runner.stream_signals.THINKING_THRESHOLD_SECONDS", 0.0):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            self.assertEqual(updates.count(THINKING_INDICATOR), 2)
            for update in updates:
                self.assertNotIn(secret, update)
            self.assertNotIn(secret, job.log_path.read_text(encoding="utf-8"))

    def _tool_pulse_job(self, tmp: Path, settings: Settings) -> Job:
        return Job(
            "job-tool-pulse",
            JobMode.RUN,
            "跑一个长命令",
            "unused",
            state=JobState.RUNNING,
            worktree_path=settings.codex_workspace_root,
            log_path=settings.codex_task_root / "job.log",
            final_message_path=settings.codex_task_root / "final.txt",
        )

    _TOOL_START = {
        "type": "tool_execution_start",
        "toolName": "bash",
        "toolCallId": "call-1",
        "args": {"command": "sleep 30"},
    }
    _TOOL_END = {"type": "tool_execution_end", "toolCallId": "call-1"}
    _AGENT_END = {
        "type": "agent_end",
        "messages": [{"role": "assistant", "content": [{"type": "text", "text": "done"}]}],
    }

    def test_run_codex_attempt_pulses_during_silent_tool_call(self) -> None:
        """A silent tool call (pi emits nothing) must pulse on a timer."""
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            fake_pi = _write_fake_pi_timeline(
                tmp,
                "fake-pi-tool-pulse",
                [
                    self._TOOL_START,
                    0.6,
                    self._TOOL_END,
                    # Silent gap after the tool finished: no pulse may land
                    # here, the arm is disarmed by tool_execution_end.
                    0.6,
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "done"},
                    },
                    self._AGENT_END,
                ],
            )
            backend.pi_bin = str(fake_pi)
            job = self._tool_pulse_job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            with patch("runner.stream_signals.TOOL_PULSE_THRESHOLD_SECONDS", 0.1), patch(
                "runner.stream_signals.TOOL_PULSE_INTERVAL_SECONDS", 0.1
            ):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            pulses = [
                u for u in updates if re.fullmatch(r"\U0001f527 bash: sleep .* \(\d+s\)\.\.\.", u)
            ]
            # The tool runs 0.6s with a 0.1s threshold / 0.1s interval, so a
            # handful of pulses must reach the chat...
            self.assertGreaterEqual(len(pulses), 2)
            # ...and they stop at tool_execution_end. Had the disarm failed
            # the extra 0.6s of silence would double the count (~12).
            self.assertLessEqual(len(pulses), 8)
            start_at = updates.index("\U0001f527 bash: sleep 30")
            for pulse in pulses:
                self.assertGreater(updates.index(pulse), start_at)
            # Nothing pulses after the tool finished and the prose resumed.
            self.assertEqual(updates[-1], "done \u258d")
            # Final message / result unaffected by the pulse.
            self.assertEqual(job.final_message_path.read_text(encoding="utf-8"), "done")

    def test_a_command_that_keeps_printing_shows_its_seconds_too(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            printed = {"type": "tool_execution_update", "toolCallId": "call-1", "partialResult": {}}
            backend.pi_bin = str(_write_fake_pi_timeline(
                tmp, "fake-pi-printing", [self._TOOL_START, *[0.02, printed] * 30, self._TOOL_END, self._AGENT_END]))
            job = self._tool_pulse_job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            with patch("runner.stream_signals.TOOL_PULSE_THRESHOLD_SECONDS", 0.1), patch(
                "runner.stream_signals.TOOL_PULSE_INTERVAL_SECONDS", 0.1
            ):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            pulses = [u for u in updates if re.fullmatch(r"\U0001f527 bash: sleep 30 \(\d+s\)\.\.\.", u)]
            self.assertGreaterEqual(len(pulses), 2)
            self.assertLessEqual(len(pulses), 12)

    def test_the_last_event_of_a_long_job_repeats_everything_and_still_fits(self) -> None:
        read = {"role": "toolResult", "content": [{"type": "text", "text": "x" * 50_000}]}
        end = {"type": "agent_end", "messages": [*[read] * 100, *self._AGENT_END["messages"]]}
        for room, error in ((MAX_PI_STREAM_LINE, ""), (1_000_000, "Pi output event exceeded the safe size limit.")):
            with self.subTest(room=room), tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                settings = _make_settings(tmp)
                backend = PiBackend(settings)
                backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-long", [end]))
                job = self._tool_pulse_job(tmp, settings)
                with patch("runner.pi_agent.MAX_PI_STREAM_LINE", room):
                    _run_pi(backend, job)
                self.assertEqual((job.error, job.return_code == 0), (error, not error))
                self.assertEqual(job.final_message_path.exists(), not error)

    def test_half_an_emoji_does_not_end_the_job(self) -> None:
        def said(text: str, **more: str) -> dict:
            return {"type": "agent_end", "messages": [
                {"role": "assistant", "content": [{"type": "text", "text": text}], **more}]}

        delta = PiStreamedProsePersistenceTests._delta
        for events, answer, error in (
            ([delta("ok \ud83d"), delta("\ude00 yes"), said("ok \U0001f600 yes")], "ok \U0001f600 yes", ""),
            ([delta("cut \ud83d"), said("cut \ud83d")], "cut \ufffd", ""),
            ([{**self._TOOL_START, "args": {"command": "echo \ud83d"}}, said("done")], "done", ""),
            ([said("", stopReason="error", errorMessage="bad \ud83d")], "", "bad \ufffd"),
        ):
            with self.subTest(answer=answer, error=error), tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                settings = _make_settings(tmp)
                backend = PiBackend(settings)
                backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-emoji", events))
                job = self._tool_pulse_job(tmp, settings)
                shown: list[str] = []

                async def on_progress(text: str) -> None:
                    shown.append(text)

                asyncio.run(backend._run_codex_attempt(job, on_progress))
                self.assertEqual(job.error, error)
                self.assertEqual(job.final_message_path.read_text("utf-8") if not error else "", answer)
                "".join(shown).encode("utf-8")  # whatever was shown can be stored
                self.assertTrue(answer != "ok \U0001f600 yes" or shown[-1] == "ok \U0001f600 yes ▍")

    def test_pi_is_stopped_when_its_output_cannot_be_read(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            backend.pi_bin = str(_write_fake_pi_timeline(tmp, "fake-pi-unread", [self._TOOL_START, 60.0]))
            job = self._tool_pulse_job(tmp, settings)

            async def on_progress(_text: str) -> None:
                raise OSError("No space left on device")

            began = time.monotonic()
            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertLess(time.monotonic() - began, 5)
            self.assertEqual(job.error, "Pi 输出读取失败：OSError")

    def test_run_codex_attempt_no_pulse_for_fast_tool_call(self) -> None:
        """A tool call that completes immediately must not pulse."""
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            fake_pi = _write_fake_pi_timeline(
                tmp,
                "fake-pi-tool-fast",
                [self._TOOL_START, self._TOOL_END, self._AGENT_END],
            )
            backend.pi_bin = str(fake_pi)
            job = self._tool_pulse_job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            with patch("runner.stream_signals.TOOL_PULSE_THRESHOLD_SECONDS", 0.1), patch(
                "runner.stream_signals.TOOL_PULSE_INTERVAL_SECONDS", 0.1
            ):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            self.assertEqual(updates, ["\U0001f527 bash: sleep 30"])
            self.assertEqual(job.final_message_path.read_text(encoding="utf-8"), "done")
            self.assertEqual(job.error, "")

    def test_parse_pi_event_flattens_a_multiline_grep_pattern(self) -> None:
        """A progress label is one line: the web port reads a newline as prose."""
        with tempfile.TemporaryDirectory() as raw:
            backend = PiBackend(_make_settings(Path(raw)))
            parsed = parse_pi_event({
                "type": "tool_execution_start",
                "toolName": "grep",
                "toolCallId": "call-1",
                "args": {"pattern": "def foo\n    return"},
            })
            self.assertEqual(parsed.progress, "🔧 grep: def foo return")

    def test_parse_pi_event_thinking_marker(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            backend = PiBackend(_make_settings(Path(raw)))
            for ame_type in ("thinking_start", "thinking_delta"):
                parsed = parse_pi_event(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": ame_type,
                            "delta": "SECRET_REASONING",
                        },
                    }
                )
                self.assertTrue(parsed.thinking)
                self.assertEqual(parsed.progress, "")
                self.assertEqual(parsed.result, "")
                self.assertEqual(parsed.error, "")
                self.assertEqual(parsed.kind, "")
                self.assertIsNone(parsed.payload)
            # thinking_end carries no reasoning either and breaks the chain.
            end = parse_pi_event(
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_end"}}
            )
            self.assertFalse(end.thinking)
            self.assertEqual(end.progress, "")
            self.assertEqual(end.kind, "")


class RedactedProseBufferTests(unittest.TestCase):
    """The buffer redacts what it stores and still returns every character."""

    SECRET = "sk-abcdefghijklmnopqrstuvwxyz012345"

    def test_secret_split_at_every_position_is_redacted(self) -> None:
        text = f"key {self.SECRET} done"
        for cut in range(1, len(self.SECRET)):
            with self.subTest(cut=cut):
                buffer = RedactedProseBuffer()
                stored = buffer.feed(text[: cut + 4]) + buffer.feed(text[cut + 4:])
                stored += buffer.flush()
                self.assertNotIn("abcdefghijklmnop", stored)
                self.assertEqual(stored, redact_text(text))

    # (text, secret value, words that must survive)
    LABELLED = (
        ("password: hunter2secret ok", "hunter2secret", ("password", "ok")),
        ("Authorization: Bearer abcdefghijklmnop1234 ok", "abcdefghijklmnop1234", ("Authorization", "ok")),
        ("API_KEY = sk-abcdefghijklmnopqrstuvwxyz123456 done", "abcdefghijklmnop", ("API_KEY", "done")),
        ("use sk-abcdefghijklmnopqrstuvwxyz123456 now", "abcdefghijklmnop", ("use", "now")),
        (
            "password: hunter2secret ok\nthen Bearer abcdefghijklmnop1234 end\n",
            "hunter2secret",
            ("password", "ok", "then", "end"),
        ),
    )

    @staticmethod
    def _stream(pieces: list[str]) -> str:
        buffer = RedactedProseBuffer()
        stored = "".join(buffer.feed(piece) for piece in pieces)
        return stored + buffer.flush()

    def test_secret_labelled_by_the_words_before_it_is_redacted(self) -> None:
        for text, secret, words in self.LABELLED:
            splits = [[text[:cut], text[cut:]] for cut in range(len(text) + 1)]
            for pieces in [*splits, list(text)]:
                with self.subTest(text=text, pieces=pieces[:2]):
                    stored = self._stream(pieces)
                    self.assertNotIn(secret, stored)
                    self.assertNotIn("abcdefghijklmnop1234", stored)
                    for word in words:
                        self.assertIn(word, stored)
                    self.assertEqual(stored, redact_text(text))

    def test_prose_comes_out_unchanged(self) -> None:
        for text in ("今天天气很好，我们去公园玩。\n\n第二段 has English too.\n  indented\n", "Plain words, one by one.\n"):
            with self.subTest(text=text):
                self.assertEqual(self._stream(list(text)), text)
                self.assertEqual(self._stream([text[:7], text[7:]]), text)

    def test_long_paragraph_starts_to_come_out_before_it_ends(self) -> None:
        buffer = RedactedProseBuffer()
        paragraph = "lorem ipsum dolor sit amet " * 400
        stored = "".join(buffer.feed(paragraph[i:i + 10]) for i in range(0, len(paragraph), 10))
        self.assertGreater(len(stored), len(paragraph) // 2)
        self.assertEqual(stored + buffer.flush(), paragraph)

    def test_context_stays_bounded_on_a_long_line(self) -> None:
        seen: list[int] = []

        def counting_redact(text: str) -> str:
            seen.append(len(text))
            return redact_text(text)

        buffer = RedactedProseBuffer()
        with patch("runner.types.redact_text", counting_redact):
            for _ in range(2000):
                buffer.feed("word ")
        self.assertLessEqual(max(seen), buffer.CONTEXT_CHARS + len("word "))

    def test_changed_redaction_is_never_repeated(self) -> None:
        # Redaction that rewrites text released earlier: only the part after
        # the common prefix comes out.
        buffer = RedactedProseBuffer()
        with patch("runner.types.redact_text", lambda text: text.replace("a b", "X")):
            self.assertEqual(buffer.feed("a "), "a ")
            self.assertEqual(buffer.feed("b "), "X ")

    def test_text_without_spaces_is_released_immediately(self) -> None:
        buffer = RedactedProseBuffer()
        stored = "".join(buffer.feed("中" * 100) for _ in range(10))
        tail = buffer.flush()
        self.assertEqual(stored, "中" * 1000)
        self.assertEqual(tail, "")

    def test_secrets_inside_long_unspaced_text_and_bearer_tokens_are_redacted(self) -> None:
        tg_token = "1234567890:AAHabcdefghijklmnopqrstuvwxyz0123"
        gh_token = "ghp_" + "a1B2c3D4" * 5
        long_bearer = "A" * 2603
        cases = (
            ("中" * 420 + f"（{tg_token}）" + "中" * 420, tg_token, 4),
            ("中" * 420 + f"{{{gh_token}}}" + "中" * 420, gh_token, 4),
            ('{"a":"' + "x" * 420 + '","k":"' + gh_token + '","b":"ok"}', gh_token, 4),
            (f"Authorization: Bearer {long_bearer} done", long_bearer, 20),
            ("password: secret!with@symbols ok", "secret!with@symbols", 3),
            ('password: "quoted!value" ok', "quoted!value", 2),
            ("https://example.com?access_key=中文密钥&ok=1", "中文密钥", 2),
            ("Authorization: abc中文def ok", "abc中文def", 2),
        )
        for text, secret, step in cases:
            with self.subTest(secret=secret[:16], step=step):
                pieces = [text[i:i + step] for i in range(0, len(text), step)]
                stored = self._stream(pieces)
                self.assertEqual(stored, redact_text(text))
                self.assertNotIn(secret[:12], stored)

    def test_random_streaming_redaction_and_holdback(self) -> None:
        import random

        rng = random.Random(20261223)
        cjk_chunks = ("今天天气很好，", "我先检查一下配置文件，", "然后再修改登录逻辑。", "结果如下：", "没有发现问题。")
        eng_chunks = ("hello world ", "config.py ", "value = 42, ", "status: ok\n", "check the logs ")
        json_chunks = ('{"a":1,"b":"测试"},', '{"msg":"完成","count":3}', '{"items":["甲","乙"]}')
        token_chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._~+/=-"
        token_chars_plain = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        token_tail_re = re.compile(r"[A-Za-z0-9._~+/=:-]+\Z")
        key_re = re.compile(
            r"(?:authorization:\s*)?bearer\s*\Z"
            r"|authorization:\s*\Z"
            r"|\b(?:token|secret|password|api[_-]?key)\s*(?:[:=]\s*['\"]?)?\Z"
            r"|[?&](?:access_key|ticket)=\Z",
            re.IGNORECASE,
        )

        def make_secret() -> tuple[str, str]:
            length = rng.randint(20, 3000)
            kind = rng.choice(("tg", "ghp", "sk", "bearer", "password", "query"))
            if kind == "tg":
                body = "".join(rng.choices(token_chars_plain, k=max(30, length)))
                raw = f"12345678:{body}"
                return f"（{raw}）", raw[:16]
            if kind == "ghp":
                body = "".join(rng.choices(token_chars_plain, k=max(20, length)))
                raw = f"ghp_{body}"
                return f'"{raw}"', body[:16]
            if kind == "sk":
                body = "".join(rng.choices(token_chars_plain, k=max(20, length)))
                raw = f"sk-{body}"
                return f" {raw} ", body[:16]
            if kind == "bearer":
                body = "".join(rng.choices(token_chars, k=length))
                return f"Authorization: Bearer {body} end", body[:16]
            if kind == "password":
                body = "".join(rng.choices(token_chars_plain + "!@", k=min(length, 200)))
                return f"password: {body} ok", body[:12]
            body = "".join(rng.choices(token_chars_plain, k=min(length, 200)))
            return f"https://example.com?access_key={body}&ok=1", body[:12]

        for case_idx in range(600):
            parts: list[str] = []
            secrets: list[str] = []
            include_secret = (case_idx % 2 == 0)
            for _ in range(rng.randint(2, 6)):
                parts.append(rng.choice(cjk_chunks + eng_chunks + json_chunks))
            if include_secret:
                wrapped, needle = make_secret()
                pos = rng.randint(0, len(parts))
                parts.insert(pos, wrapped)
                secrets.append(needle)
            elif rng.random() < 0.3:
                # Non-secret long token run (up to 3000 chars) to test holdback bound.
                parts.append(" " + "z" * rng.randint(20, 3000) + " ")
            text = "".join(parts)
            piece_size = rng.randint(1, 50)
            buffer = RedactedProseBuffer()
            out_parts: list[str] = []
            seen_so_far = ""
            for i in range(0, len(text), piece_size):
                piece = text[i:i + piece_size]
                seen_so_far += piece
                out_parts.append(buffer.feed(piece))
                held = len(buffer._line) - buffer._cut
                line = seen_so_far.rsplit("\n", 1)[-1]
                # When no non-token secret value is open, held text must never
                # exceed the trailing token run plus its preceding key context.
                tok = token_tail_re.search(line)
                tok_start = tok.start() if tok else len(line)
                key = key_re.search(line, 0, tok_start)
                bound = len(line) - (key.start() if key else tok_start)
                if not include_secret:
                    self.assertLessEqual(held, bound, (case_idx, line[tok_start - 30:]))
            out_parts.append(buffer.flush())
            stored = "".join(out_parts)
            expected = redact_text(text)
            if not include_secret:
                self.assertEqual(stored, expected, f"case {case_idx}")
            else:
                for needle in secrets:
                    self.assertNotIn(needle, stored, f"case {case_idx}")
                self.assertEqual(stored, expected, f"case {case_idx}")

    def test_newline_only_pieces_survive(self) -> None:
        buffer = RedactedProseBuffer()
        stored = buffer.feed("第一行\n") + buffer.feed("\n") + buffer.feed("\n第二行\n")
        self.assertEqual(stored + buffer.flush(), "第一行\n\n\n第二行\n")

    def test_final_flush_returns_the_held_word_once(self) -> None:
        buffer = RedactedProseBuffer()
        self.assertEqual(buffer.feed("hello wor"), "hello ")
        self.assertEqual(buffer.flush(), "wor")
        self.assertEqual(buffer.flush(), "")


class PiStreamedProsePersistenceTests(unittest.TestCase):
    """One assistant.delta row per batch, and the live text is not repeated."""

    def _job(self, tmp: Path, settings: Settings) -> Job:
        return Job(
            "job-streamed",
            JobMode.RUN,
            "写一段话",
            "unused",
            state=JobState.RUNNING,
            worktree_path=settings.codex_workspace_root,
            log_path=settings.codex_task_root / "job.log",
            final_message_path=settings.codex_task_root / "final.txt",
            external_id="queue-job-1",
        )

    @staticmethod
    def _delta(text: str) -> dict:
        return {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": text}}

    def _rows(self, settings: Settings) -> list[sqlite3.Row]:
        db = Path(settings.codex_memory_root) / "state" / "job_queue.sqlite3"
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT kind, payload_json FROM agent_events WHERE job_id = ? ORDER BY sequence",
                ("queue-job-1",),
            ).fetchall()
        finally:
            conn.close()

    def _delta_rows(self, settings: Settings) -> list[str]:
        return [
            json.loads(row["payload_json"])["text"]
            for row in self._rows(settings)
            if row["kind"] == "assistant.delta"
        ]

    def test_deltas_around_a_tool_are_stored_once_and_in_order(self) -> None:
        before = "先检查一下" + "，然后继续" * 18
        after = "，再看这里" + "，最后收尾" * 18
        pieces_before = [before[i:i + 3] for i in range(0, len(before), 3)]
        pieces_after = [after[i:i + 3] for i in range(0, len(after), 3)]
        pieces = pieces_before + pieces_after
        self.assertGreaterEqual(len(pieces), 50)
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            events = [
                *(self._delta(piece) for piece in pieces_before),
                {
                    "type": "tool_execution_start", "toolName": "bash",
                    "toolCallId": "call-1", "args": {"command": "ls"},
                },
                {"type": "tool_execution_end", "toolCallId": "call-1"},
                *(self._delta(piece) for piece in pieces_after),
                {"type": "agent_end", "messages": [{"role": "assistant", "content": [
                    {"type": "text", "text": before + after}]}]},
            ]
            backend = PiBackend(settings)
            backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-streamed", events))
            job = self._job(tmp, settings)

            async def on_progress(_text: str) -> None:
                pass

            with patch("runner.stream_signals.TOOL_PULSE_THRESHOLD_SECONDS", 0.0):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            rows = self._rows(settings)
            deltas = [json.loads(row["payload_json"])["text"] for row in rows
                      if row["kind"] == "assistant.delta"]
            self.assertLess(len(deltas), len(pieces))
            tool_at = next(i for i, row in enumerate(rows) if row["kind"] == "tool.started")
            before_text = "".join(json.loads(row["payload_json"])["text"] for row in rows[:tool_at]
                                  if row["kind"] == "assistant.delta")
            after_text = "".join(json.loads(row["payload_json"])["text"] for row in rows[tool_at + 1:]
                                 if row["kind"] == "assistant.delta")
            self.assertEqual(before_text, before)
            self.assertEqual(after_text, after)

    def test_killed_run_stores_the_last_piece(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            script = tmp / "fake-pi-killed"
            script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, signal, sys, time\n"
                "sys.stdin.read()\n"
                "def delta(text):\n"
                "    print(json.dumps({'type': 'message_update', "
                "'assistantMessageEvent': {'type': 'text_delta', 'delta': text}}), flush=True)\n"
                "delta('写到一半')\n"
                "time.sleep(0.05)\n"
                "delta('，最后一句')\n"
                "os.kill(os.getpid(), signal.SIGKILL)\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            backend.pi_bin = str(script)
            job = self._job(tmp, settings)

            async def on_progress(_text: str) -> None:
                pass

            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, -9)
            # Whatever the throttle did, the tail must be in the stored rows.
            deltas = self._delta_rows(settings)
            self.assertEqual("".join(deltas), "写到一半，最后一句")
            self.assertTrue(deltas[-1].endswith("最后一句"))

    def test_secret_split_across_deltas_is_redacted_in_stored_events(self) -> None:
        pieces = ["先看这个密钥 sk-ab", "cdefghijklmnopqrstuvwxyz0123 然后继续"]
        full = "".join(pieces)
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            # The gap makes the throttle flush between the two halves, which
            # is where a secret used to end up stored in pieces.
            backend.pi_bin = str(_write_fake_pi_timeline(tmp, "fake-pi-split-secret", [
                self._delta(pieces[0]),
                0.15,
                self._delta(pieces[1]),
                {"type": "agent_end", "messages": [{"role": "assistant", "content": [
                    {"type": "text", "text": full}]}]},
            ]))
            job = self._job(tmp, settings)

            async def on_progress(_text: str) -> None:
                pass

            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            stored = "".join(self._delta_rows(settings))
            self.assertEqual(stored, redact_text(full))
            self.assertNotIn("abcdefghijklmnop", stored)
            logged = "".join(
                json.loads(line)["payload"]["text"]
                for line in job.log_path.read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("kind") == "assistant.delta"
            )
            self.assertEqual(logged, redact_text(full))
            self.assertNotIn("abcdefghijklmnop", logged)

    def test_split_secrets_never_reach_log_or_live_preview(self) -> None:
        pieces = [
            "password: ",
            "hunter2secret",
            " and ghp_ABCDEFGHIJ",
            "KLMNOPQRSTUVWXYZ0123456789",
        ]
        full = "".join(pieces)
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            # The gap lets the throttle tick while the ghp_ token is still open.
            backend.pi_bin = str(_write_fake_pi_timeline(tmp, "fake-pi-live-split-secret", [
                self._delta(pieces[0]),
                self._delta(pieces[1]),
                0.15,
                self._delta(pieces[2]),
                self._delta(pieces[3]),
                {"type": "agent_end", "messages": [{"role": "assistant", "content": [
                    {"type": "text", "text": full}]}]},
            ]))
            job = self._job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            self.assertTrue(any("password[REDACTED] and " in u for u in updates))
            for fragment in ("hunter2secret", "ghp_ABCDEFGHIJ", "KLMNOPQRSTUVWXYZ0123456789"):
                for update in updates:
                    self.assertNotIn(fragment, update)
                self.assertNotIn(fragment, job.last_event)
                self.assertNotIn(fragment, job.log_path.read_text(encoding="utf-8"))
            self.assertEqual("".join(self._delta_rows(settings)), redact_text(full))
            logged = "".join(
                json.loads(line)["payload"]["text"]
                for line in job.log_path.read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("kind") == "assistant.delta"
            )
            self.assertEqual(logged, redact_text(full))
            parsed = parse_pi_event(self._delta("hunter2secret"))
            self.assertIsNone(log_record(parsed))

    def test_thinking_indicator_flushes_held_prose_first(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            events = [
                self._delta("the config "),
                self._delta("file."),
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_start"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": "secret"}},
                {"type": "message_update", "assistantMessageEvent": {"type": "thinking_end"}},
                self._delta("after"),
                {"type": "agent_end", "messages": [{"role": "assistant", "content": [
                    {"type": "text", "text": "the config file.after"}]}]},
            ]
            backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-think-order", events))
            job = self._job(tmp, settings)

            from conveyor.agents.agent_events import emit_event
            shown: list[str] = []

            async def on_progress(text: str) -> None:
                shown.append(text)
                if not isinstance(text, StreamedProse):
                    emit_event(settings, "assistant.delta", str(job.external_id), {"text": text})

            with patch("runner.stream_signals.THINKING_THRESHOLD_SECONDS", 0.0):
                asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            self.assertEqual(
                "".join(self._delta_rows(settings)),
                "the config file." + THINKING_INDICATOR + "after",
            )
            # The word that was held back is not lost from the live text.
            self.assertEqual(shown[-1], "the config file.after ▍")

    def test_progress_text_is_a_streamed_prose_marker(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-marker", [
                self._delta(" 缩进保留"),
                {"type": "agent_end", "messages": [{"role": "assistant", "content": [
                    {"type": "text", "text": " 缩进保留"}]}]},
            ]))
            job = self._job(tmp, settings)
            updates: list[str] = []

            async def on_progress(text: str) -> None:
                updates.append(text)

            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            prose = [u for u in updates if u.endswith(" ▍")]
            self.assertTrue(prose)
            for update in prose:
                self.assertIsInstance(update, StreamedProse)
                self.assertEqual(update, " 缩进保留 ▍")
            # The cursor text is unchanged: the web port strips exactly " ▍".
            self.assertEqual(updates[-1], " 缩进保留 ▍")


class PiSystemPromptTests(unittest.TestCase):
    def test_system_prompt_names_the_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            backend = PiBackend(settings)
            job = Job(id="j1", mode=JobMode.RUN, prompt="hi", sandbox="workspace-write")
            self.assertNotIn("project workspace", backend._pi_system_prompt(job))
            job.worktree_path = Path(raw) / "workspace"
            prompt = backend._pi_system_prompt(job)
            self.assertIn(f"The project workspace is {job.worktree_path}", prompt)
            self.assertIn("SAFETY POLICY", prompt)

    def test_system_prompt_sets_shell_timeouts_and_bans_whole_tree_searches(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            backend = PiBackend(_make_settings(Path(raw)))
            for confirmed in (False, True):
                job = Job(id="j1", mode=JobMode.RUN, prompt="hi", sandbox="workspace-write",
                          destructive_confirmed=confirmed)
                prompt = backend._pi_system_prompt(job)
                self.assertIn("bash tool's `timeout`", prompt)
                self.assertIn("up to 1800 for downloads, installs, clones, copies", prompt)
                if confirmed:
                    # The approved-deletion prompt keeps only the timeout sentence.
                    self.assertNotIn("Never search whole trees", prompt)
                else:
                    self.assertIn("Never search whole trees such as /, /srv, /root or /home", prompt)
                    self.assertIn("skip node_modules, .git, worktrees and caches", prompt)

class PiProviderErrorTests(unittest.TestCase):
    _thinking_job = PiBackendTests._thinking_job

    def test_large_stderr_without_newline_does_not_block_completion(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = dataclasses.replace(_make_settings(tmp), codex_timeout_seconds=5)
            backend = PiBackend(settings)
            fake = tmp / "fake-pi-large-stderr"
            fake.write_text(f'''#!{sys.executable}
import json, sys
sys.stdin.read()
sys.stderr.write("x" * 1_200_000)
sys.stderr.flush()
print(json.dumps({{"type":"agent_end", "messages":[{{"role":"assistant", "stopReason":"stop",
      "content":[{{"type":"text", "text":"done"}}]}}]}}), flush=True)
''')
            fake.chmod(0o755)
            backend.pi_bin = str(fake)
            job = self._thinking_job(tmp, settings)
            async def on_progress(_text: str) -> None:
                pass
            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            self.assertFalse(job.error)
            self.assertEqual(job.final_message_path.read_text(encoding="utf-8"), "done")

    def test_incomplete_stream_never_becomes_final_answer(self) -> None:
        for reason in (None, "length", "aborted", "toolUse", "pending", "deferred"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                settings = _make_settings(tmp)
                backend = PiBackend(settings)
                events = [{"type": "message_end", "message": {"role": "assistant",
                    "stopReason": "toolUse", "content": [{"type": "text", "text": "中间进度"}]}}]
                if reason is not None:
                    events.append({"type": "agent_end", "messages": [{"role": "assistant",
                        "stopReason": reason, "content": [{"type": "text", "text": "未完成"}]}]})
                backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-incomplete", events))
                job = self._thinking_job(tmp, settings)
                async def on_progress(_text: str) -> None:
                    pass
                asyncio.run(backend._run_codex_attempt(job, on_progress))
                self.assertEqual(job.return_code, 0)
                self.assertTrue(job.error)
                self.assertFalse(job.final_message_path.exists())

    def test_terminal_event_cannot_reuse_earlier_assistant_message(self) -> None:
        event = {"type": "agent_end", "messages": [
            {"role": "assistant", "content": [{"type": "text", "text": "旧回复"}]},
            {"role": "toolResult", "content": [{"type": "text", "text": "结果"}]},
        ]}
        parsed = parse_pi_event(event)
        self.assertFalse(parsed.result)
        self.assertTrue(parsed.error)

    def test_duplicate_terminal_events_are_not_success(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            event = {"type": "agent_end", "messages": [{"role": "assistant", "stopReason": "stop",
                       "content": [{"type": "text", "text": "完成"}]}]}
            backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-duplicate", [event, event]))
            job = self._thinking_job(tmp, settings)
            async def on_progress(_text: str) -> None:
                pass
            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertTrue(job.error)
            self.assertFalse(job.final_message_path.exists())

    _RETRIED = [
        {"type": "agent_start"},
        {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error",
                                            "errorMessage": "429 Too Many Requests",
                                            "usage": {"input": 10, "output": 0, "cacheRead": 0}}},
        {"type": "agent_end", "willRetry": True, "messages": [
            {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "429 Too Many Requests"}]},
        {"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 2000,
         "errorMessage": "429 Too Many Requests"},
        {"type": "agent_start"},
    ]

    def _attempt(self, events: list[dict]) -> tuple[Job, list[str], str | None]:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-runs", events))
            job = self._thinking_job(tmp, settings)
            lines: list[str] = []

            async def on_progress(line: str) -> None:
                lines.append(line)

            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0, job.error)
            final = job.final_message_path
            return job, lines, final.read_text(encoding="utf-8") if final.exists() else None

    def test_a_run_that_pi_repeats_itself_is_judged_by_its_last_try(self) -> None:
        answer = {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "完成"}]}
        job, lines, final = self._attempt([
            *self._RETRIED,
            {"type": "message_end", "message": {**answer, "usage": {"input": 20, "output": 5, "cacheRead": 0}}},
            {"type": "auto_retry_end", "success": True, "attempt": 1},
            {"type": "agent_end", "willRetry": False, "messages": [answer]},
            {"type": "agent_settled"},
        ])
        self.assertEqual((job.error, final), ("", "完成"))
        self.assertIn("⏳ 模型服务暂时出错，2 秒后自动重试（第 1 次，最多 3 次）", lines)
        # The tokens of the failed try were used too.
        self.assertEqual(job.usage, {"input_tokens": 30, "cached_input_tokens": 0, "output_tokens": 5})

    def test_a_conversation_that_pi_shortens_and_continues_is_judged_by_its_end(self) -> None:
        answer = {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "完成"}]}
        job, lines, final = self._attempt([
            {"type": "agent_start"},
            {"type": "agent_end", "messages": [{"role": "assistant", "content": [], "stopReason": "error",
                                                "errorMessage": "context length exceeded"}]},
            {"type": "compaction_start", "reason": "overflow"},
            {"type": "compaction_end", "reason": "overflow", "aborted": False, "willRetry": True},
            {"type": "agent_start"},
            {"type": "agent_end", "messages": [answer]},
        ])
        self.assertEqual((job.error, final), ("", "完成"))
        self.assertIn("⏳ 对话太长，正在压缩前面的内容...", lines)

    def test_a_last_try_without_an_answer_is_a_failure(self) -> None:
        failed = {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "503 overloaded"}
        for rest, want in (
            ([], "Pi 未返回完整的最终结果"),
            ([{"type": "agent_end", "messages": [failed]}, {"type": "auto_retry_end", "success": False}], "503 overloaded"),
        ):
            with self.subTest(want=want):
                job, _lines, final = self._attempt([*self._RETRIED, *rest])
                self.assertIn(want, job.error)
                self.assertIsNone(final)

    def test_provider_error_with_exit_zero_writes_no_placeholder_final(self) -> None:
        # Real pi 0.73 exits 0 when the provider answers 404 for an unknown model.
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            err = '404 The model "step-nonexistent" does not exist'
            events = [
                {"type": "message_end", "message": {"role": "assistant", "content": [],
                                                    "stopReason": "error", "errorMessage": err}},
                {"type": "agent_end", "messages": [{"role": "assistant", "content": [],
                                                    "stopReason": "error", "errorMessage": err}]},
            ]
            backend.pi_bin = str(_write_fake_pi_events(tmp, "fake-pi-404", events))
            job = self._thinking_job(tmp, settings)

            async def on_progress(text: str) -> None:
                pass

            asyncio.run(backend._run_codex_attempt(job, on_progress))
            self.assertEqual(job.return_code, 0)
            self.assertIn("does not exist", job.error)
            self.assertFalse(job.final_message_path.exists())

class PiTimeoutStopTests(unittest.TestCase):
    _thinking_job = PiBackendTests._thinking_job

    """On timeout pi must get SIGTERM first so it can kill its tools' process groups."""

    def _run_with_script(self, tmp: Path, body: str):
        import dataclasses
        settings = dataclasses.replace(_make_settings(tmp), codex_timeout_seconds=1)
        backend = PiBackend(settings)
        script = tmp / "fake-pi-hang"
        script.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        script.chmod(0o755)
        backend.pi_bin = str(script)
        job = self._thinking_job(tmp, settings)

        async def on_progress(text: str) -> None:
            pass

        asyncio.run(backend._run_codex_attempt(job, on_progress))
        return job

    def test_timeout_sends_sigterm_before_kill(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            marker = tmp / "got-term"
            job = self._run_with_script(
                tmp, f"trap 'touch {marker}; exit 143' TERM\ncat >/dev/null\nwhile true; do sleep 0.1; done\n")
            self.assertIn("Timed out", job.error)
            self.assertTrue(marker.exists(), "pi was killed without a chance to clean up")
            self.assertEqual(job.return_code, 143)

    def test_timeout_falls_back_to_sigkill(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with patch("runner.pi_agent.PI_TERMINATE_GRACE_SECONDS", 0.3):
                job = self._run_with_script(
                    Path(raw), "trap '' TERM\ncat >/dev/null\nwhile true; do sleep 0.1; done\n")
            self.assertIn("Timed out", job.error)
            self.assertEqual(job.return_code, -9)

    def test_accepted_stop_with_exit_zero_ends_cancelled(self) -> None:
        from runner.operators import run as run_ops

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            logs_dir = tmp / "logs" / "j-stop-zero"
            logs_dir.mkdir(parents=True)
            job = Job(
                "j-stop-zero", JobMode.RUN, "p", "unused",
                state=JobState.RUNNING, worktree_path=tmp,
                metadata_path=logs_dir / "job.json", max_attempts=1,
            )
            progress: list[str] = []

            async def fake_validate() -> None:
                pass

            async def fake_worktree(_job: Job) -> Path:
                return tmp

            async def fake_attempt(j: Job, _on_progress: Any) -> None:
                # Simulate a cancel accepted right before the CLI exits 0.
                j.cancel_requested = True
                j.last_event = "cancelling"
                j.return_code = 0
                j.error = ""

            async def on_progress(text: str) -> None:
                progress.append(text)

            backend.validate = fake_validate  # type: ignore[method-assign]
            backend._create_worktree = fake_worktree  # type: ignore[method-assign]
            backend._run_codex_attempt = fake_attempt  # type: ignore[method-assign]
            asyncio.run(run_ops._run_job(backend, job, on_progress))

            self.assertEqual(job.state, JobState.CANCELLED)
            self.assertEqual(job.error, "cancelled")
            self.assertEqual(job.summary, "")
            self.assertIn("Cancelled job j-stop-zero.", progress)

    def test_the_wait_after_a_rate_limit_is_shown(self) -> None:
        from handlers.job_progress import JobProgress
        from runner.operators import run as run_ops

        shown: list[str] = []

        class Port:
            async def edit_progress(self, _msg: Any, _placeholder: Any, text: str) -> bool:
                shown.append(text)
                return True

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = dataclasses.replace(_make_settings(tmp), codex_retry_429_delays_seconds=(0,))
            backend = PiBackend(settings)
            job = Job("j-429", JobMode.RUN, "p", "unused", worktree_path=tmp,
                      metadata_path=tmp / "job.json", max_attempts=2)

            async def attempt(j: Job, _on_progress: Any) -> None:
                j.return_code = 0
                j.error = "429 Too Many Requests" if j.attempt == 1 else ""

            async def ready(*_args: Any) -> Path:
                return tmp

            backend.validate = ready  # type: ignore[method-assign]
            backend._create_worktree = ready  # type: ignore[method-assign]
            backend._run_codex_attempt = attempt  # type: ignore[method-assign]
            msg = InboundMessage(channel="telegram", operator_id="o", chat_id="c", message_id="m", text="x")
            asyncio.run(run_ops._run_job(backend, job, JobProgress(msg, Port(), settings, "compact", None, "ph")))
        self.assertEqual((job.state, job.attempt), (JobState.COMPLETED, 2))
        self.assertEqual(shown, ["⏳ 模型服务现在限流，我会在 0s 后自动重试。"])

    def test_words_of_the_answer_are_no_rate_limit(self) -> None:
        from runner.core import CodexRunner

        def limited(kind: type, error: str, last_event: str) -> bool:
            with tempfile.TemporaryDirectory() as raw:
                runner = kind(_make_settings(Path(raw)))
            return runner._is_rate_limited(Job("j", JobMode.RUN, "p", "x", error=error, last_event=last_event))

        for words in ("429 is the status for too many requests", "🔧 bash: grep -rn 'rate limit' src"):
            self.assertFalse(limited(PiBackend, "Timed out after 3600 seconds.", words))
        self.assertTrue(limited(PiBackend, "模型服务限流\n原始信息：429 status code (no body)", ""))
        # Codex can leave the reason in its last event, but a number that holds 429 is none.
        self.assertTrue(limited(CodexRunner, "", "exceeded retry limit, last status: 429 Too Many Requests"))
        self.assertFalse(limited(CodexRunner, "Provider process terminated unexpectedly.", "1429 passed"))

    def test_stop_requested_during_pi_spawn_stops_process_and_cancels_job(self) -> None:
        from runner.pi_agent import PiProviderSelection

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            settings = _make_settings(tmp)
            backend = PiBackend(settings)
            marker = tmp / "got-term"
            script = tmp / "fake-pi"
            script.write_text(
                f"#!/bin/sh\ntrap 'touch {marker}; exit 143' TERM\n"
                "echo started > '" + str(tmp / "started") + "'\n"
                "while true; do sleep 0.05; done\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            job = Job(
                "j-spawn-cancel", JobMode.RUN, "p", "unused",
                state=JobState.RUNNING, worktree_path=tmp,
                log_path=tmp / "attempt.jsonl",
                final_message_path=tmp / "final.txt",
            )
            real_create = asyncio.create_subprocess_exec
            stop_calls: list[int] = []
            real_stop = backend._stop_pi

            async def create_and_cancel(*args: Any, **kwargs: Any) -> Any:
                proc = await real_create(*args, **kwargs)
                job.cancel_requested = True
                job.last_event = "cancelling"
                return proc

            async def spy_stop(proc: Any) -> int | None:
                stop_calls.append(proc.pid)
                return await real_stop(proc)

            async def on_progress(_text: str) -> None:
                pass

            selection = PiProviderSelection(
                provider="deepseek", model="deepseek-chat", api_key_env="DEEPSEEK_API_KEY",
                api_key="", models_json=None,
            )
            with patch("runner.pi_agent.asyncio.create_subprocess_exec", side_effect=create_and_cancel), \
                    patch.object(backend, "_stop_pi", side_effect=spy_stop):
                asyncio.run(backend._run_pi_attempt(job, [str(script)], dict(os.environ), selection, on_progress))

            self.assertEqual(len(stop_calls), 1)
            self.assertIsNone(job.process)
            self.assertEqual(job.error, "cancelled")
            self.assertIsNotNone(job.return_code)
            self.assertFalse((tmp / "final.txt").exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(stop_calls[0], 0)

_TOOL_FAKE_PI_HEAD = (
    "#!/usr/bin/env python3\n"
    "import json, os, signal, subprocess, sys, time\n"
    "def emit(obj):\n"
    "    print(json.dumps(obj), flush=True)\n"
    "sys.stdin.read()\n"
)
_TOOL_AGENT_END = (
    "emit({'type': 'agent_end', 'messages': [{'role': 'assistant', 'content': [{'type': 'text', 'text': 'ok'}]}]})\n"
)


def _tool_start(call_id: str, name: str, args: dict) -> str:
    return f"emit({{'type': 'tool_execution_start', 'toolName': {name!r}, 'toolCallId': {call_id!r}, 'args': {args!r}}})\n"


def _tool_end(call_id: str) -> str:
    return f"emit({{'type': 'tool_execution_end', 'toolCallId': {call_id!r}, 'isError': False}})\n"


def _term_marker(marker: Path) -> str:
    return (
        f"def on_term(*_):\n    open({str(marker)!r}, 'w').close()\n    sys.exit(143)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
    )


class PiToolTimeLimitTests(unittest.TestCase):
    """A shell or search call that runs past its limit stops the job."""

    def _run(self, tmp: Path, body: str, mode: JobMode = JobMode.RUN) -> tuple[Job, float]:
        import dataclasses
        settings = dataclasses.replace(_make_settings(tmp), codex_timeout_seconds=5)
        backend = PiBackend(settings)
        script = tmp / f"fake-pi-{mode.value}"
        script.write_text(_TOOL_FAKE_PI_HEAD + body, encoding="utf-8")
        script.chmod(0o755)
        backend.pi_bin = str(script)
        job = Job(
            "job-tool-limit", mode, "p", "unused", state=JobState.RUNNING,
            worktree_path=settings.codex_workspace_root,
            log_path=settings.codex_task_root / "job.log",
            final_message_path=settings.codex_task_root / "final.txt",
        )

        async def on_progress(text: str) -> None:
            pass

        started = time.monotonic()
        with patch("runner.stream_signals.TOOL_PULSE_INTERVAL_SECONDS", 0.05):
            asyncio.run(backend._run_codex_attempt(job, on_progress))
        return job, time.monotonic() - started

    def test_silent_command_without_timeout_stops_the_job(self) -> None:
        with tempfile.TemporaryDirectory() as raw, patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.2):
            tmp = Path(raw)
            marker = tmp / "got-term"
            job, elapsed = self._run(
                tmp, _term_marker(marker) + _tool_start("t1", "bash", {"command": "grep -rIl x /srv"})
                + "time.sleep(5)\n")
            got_term = marker.exists()
        self.assertIn("任务已停止", job.error)
        self.assertIn("grep -rIl x /srv", job.error)
        self.assertIn("此前已做的修改会保留", job.error)
        self.assertTrue(got_term, "pi got no SIGTERM")
        self.assertLess(elapsed, 3)
        self.assertNotEqual(job.return_code, 0)

    def test_command_that_keeps_printing_is_still_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as raw, patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.2):
            job, elapsed = self._run(
                Path(raw), _tool_start("t1", "bash", {"command": "rg x /srv/log"})
                + "while True:\n    emit({'type': 'tool_execution_update', 'toolCallId': 't1'})\n    time.sleep(0.01)\n")
        self.assertIn("任务已停止", job.error)
        self.assertLess(elapsed, 3)

    def test_declared_timeout_longer_than_the_default_is_respected(self) -> None:
        with tempfile.TemporaryDirectory() as raw, \
                patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.02), \
                patch("runner.pi_tool_limits.TOOL_TIMEOUT_GRACE_SECONDS", 0.0):
            job, elapsed = self._run(
                Path(raw), _tool_start("t1", "bash", {"command": "make test", "timeout": 0.2})
                + "time.sleep(5)\n")
        self.assertIn("超过 0.2 秒", job.error)
        self.assertGreaterEqual(elapsed, 0.15)

    def test_tool_that_ends_in_time_is_not_stopped_by_a_later_silence(self) -> None:
        with tempfile.TemporaryDirectory() as raw, patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.05):
            job, _ = self._run(
                Path(raw), _tool_start("t1", "bash", {"command": "ls -R src"}) + _tool_end("t1")
                + "time.sleep(0.2)\n" + _TOOL_AGENT_END)
        self.assertEqual(job.error, "")
        self.assertEqual(job.return_code, 0)

    def test_parallel_calls_keep_their_own_timers(self) -> None:
        with tempfile.TemporaryDirectory() as raw, patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.2):
            job, _ = self._run(
                Path(raw), _tool_start("t1", "bash", {"command": "grep -rIl slow-one /srv"})
                + _tool_start("t2", "grep", {"pattern": "quick"}) + _tool_end("t2")
                + "time.sleep(5)\n")
        self.assertIn("slow-one", job.error)
        self.assertNotIn("quick", job.error)

    def test_non_search_commands_keep_the_default_limit_in_every_mode(self) -> None:
        body = _tool_start("t1", "bash", {"command": "make test"}) + "time.sleep(0.2)\n" + _tool_end("t1") + _TOOL_AGENT_END
        with tempfile.TemporaryDirectory() as raw, \
                patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.05), \
                patch("runner.pi_tool_limits.TOOL_LIMIT_DEFAULT_SECONDS", 0.5):
            fix_job, _ = self._run(Path(raw), body, JobMode.FIX)
            run_job, _ = self._run(Path(raw), body, JobMode.RUN)
        self.assertEqual(fix_job.error, "")
        self.assertEqual(run_job.error, "")

    def test_bash_search_in_fix_mode_gets_the_default_limit(self) -> None:
        body = _tool_start("t1", "bash", {"command": "grep -rIl x src"}) + "time.sleep(0.2)\n" + _tool_end("t1") + _TOOL_AGENT_END
        with tempfile.TemporaryDirectory() as raw, \
                patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.05), \
                patch("runner.pi_tool_limits.TOOL_LIMIT_DEFAULT_SECONDS", 0.5):
            job, _ = self._run(Path(raw), body, JobMode.FIX)
        self.assertEqual(job.error, "")

    def test_hanging_grep_is_stopped_and_leaves_no_child(self) -> None:
        with tempfile.TemporaryDirectory() as raw, patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.2):
            tmp = Path(raw)
            child_file = tmp / "child.pid"
            job, _ = self._run(
                tmp, _tool_start("g1", "grep", {"pattern": "x", "path": "/"})
                + "child = subprocess.Popen(['sleep', '30'])\n"
                + f"open({str(child_file)!r}, 'w').write(str(child.pid))\n"
                + "time.sleep(5)\n")
            child_pid = int(child_file.read_text(encoding="utf-8"))
            for _ in range(40):
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("grep's child process is still alive")
        self.assertIn("任务已停止", job.error)
        self.assertIn("grep", job.error)

    def test_limit_stop_is_flagged_and_never_a_rate_limit(self) -> None:
        # The quoted command text contains 429, so only the flag can keep this from a retry.
        with tempfile.TemporaryDirectory() as raw, patch("runner.pi_tool_limits.TOOL_LIMIT_SEARCH_SECONDS", 0.2):
            job, _ = self._run(
                Path(raw), _tool_start("t1", "bash", {"command": "grep -rIl '429 rate limit' /srv"})
                + "time.sleep(5)\n")
            backend = PiBackend(_make_settings(Path(raw)))
        self.assertIn("任务已停止", job.error)
        self.assertIn("429 rate limit", job.error)
        self.assertTrue(job.tool_limit_hit)
        self.assertFalse(backend._is_rate_limited(job))

    def test_tool_time_limit_values(self) -> None:
        from runner.pi_tool_limits import tool_time_limit

        run = Job("j", JobMode.RUN, "p", "unused")
        fix = Job("j", JobMode.FIX, "p", "unused")
        # Searches: grep and find tools, and bash search commands in RUN mode.
        self.assertEqual(tool_time_limit(run, "grep", {"pattern": "x"}), 180.0)
        self.assertEqual(tool_time_limit(run, "find", None), 180.0)
        self.assertEqual(tool_time_limit(run, "bash", {"command": "rg x src"}), 180.0)
        self.assertEqual(tool_time_limit(run, "bash", {"command": "cat a | grep b"}), 180.0)
        self.assertEqual(tool_time_limit(run, "bash", {"command": "ls -la && ls -R src"}), 180.0)
        self.assertEqual(tool_time_limit(run, "bash", {"command": "FOO=1 du -sh ."}), 180.0)
        self.assertEqual(tool_time_limit(fix, "grep", {"pattern": "x"}), 180.0)
        self.assertEqual(tool_time_limit(fix, "bash", {"command": "grep -r x src"}), 900.0)
        # Everything else gets the default, in every mode.
        self.assertEqual(tool_time_limit(run, "bash", {"command": "git clone https://x/y.git"}), 900.0)
        self.assertEqual(tool_time_limit(run, "bash", {"command": "echo grep"}), 900.0)
        self.assertEqual(tool_time_limit(run, "bash", {"command": "ls -la"}), 900.0)
        self.assertEqual(tool_time_limit(run, "bash", None), 900.0)
        self.assertEqual(tool_time_limit(fix, "bash", {"command": "make test"}), 900.0)
        # A declared timeout wins; numeric strings count as declared.
        self.assertEqual(tool_time_limit(run, "bash", {"command": "make test", "timeout": 60}), 75.0)
        self.assertEqual(tool_time_limit(run, "bash", {"command": "make test", "timeout": "600"}), 615.0)
        self.assertEqual(tool_time_limit(run, "grep", {"timeout": 60}), 75.0)
        self.assertEqual(tool_time_limit(run, "bash", {"timeout": 99999}), 1815.0)
        for bad in (True, -5, 0, "soon", "nan", float("nan"), float("inf")):
            self.assertEqual(tool_time_limit(run, "bash", {"command": "make test", "timeout": bad}), 900.0, bad)

    def test_search_limit_needs_only_searches_and_harmless_readers(self) -> None:
        from runner.pi_tool_limits import tool_time_limit

        run = Job("j", JobMode.RUN, "p", "unused")
        search = 180.0
        default = 900.0
        # A search with harmless readers, redirections and &-free plumbing is still a search.
        for command in (
            'grep -rIl "x" /srv /root /home 2>/dev/null --exclude-dir=.git | head',
            "cd /srv && find . -name '*.py' | wc -l",
            "ls -d a b | head -50; grep -ril 'abc' /srv -s 2>/dev/null | head",
            "ls -R /",
            "grep x /srv >out.txt 2>&1",
            "grep x /srv &>/dev/null",
        ):
            self.assertEqual(tool_time_limit(run, "bash", {"command": command}), search, command)
        # Any other command in the line, or a find that deletes or runs things, means the normal limit.
        for command in (
            "npm test | grep fail",
            "docker build . 2>&1 | tee log | grep Step",
            "npm ci 2>&1 | grep -v warn",
            "cargo build && du -sh target",
            "find /srv/old -type f -delete",
            "find /srv -name x -exec rm {} \\;",
            "grep x /srv | xargs rm",
            "grep x $(echo /srv)",
            "grep x /srv; cat <<EOF\nhi\nEOF",
            "grep 'unclosed /srv",
        ):
            self.assertEqual(tool_time_limit(run, "bash", {"command": command}), default, command)
        # A deletion job never gets the search limit, not even for a plain search.
        approved = Job("j", JobMode.RUN, "p", "unused", destructive_confirmed=True)
        self.assertEqual(tool_time_limit(approved, "bash", {"command": "grep -r x /srv"}), default)
        self.assertEqual(tool_time_limit(approved, "grep", {"pattern": "x"}), default)


class PiProviderErrorTextTests(unittest.TestCase):
    def test_common_provider_errors_get_a_chinese_hint_and_keep_the_raw_text(self) -> None:
        from runner.operators.run import _is_rate_limited
        with tempfile.TemporaryDirectory() as raw:
            with patch.dict(os.environ, {"CONVEYOR_PI_PROVIDER": "stepfun", "CONVEYOR_PI_MODEL": "step-5-preview"}):
                backend = PiBackend(_make_settings(Path(raw)))
            quota = backend._explain_provider_error("402 You exceeded your current quota")
            self.assertTrue(quota.startswith("模型服务额度已用完（stepfun）"))
            self.assertIn("402 You exceeded your current quota", quota)
            # Owner-facing wording: no env var names, points at 设置 › 模型设置.
            self.assertIn("设置 › 模型设置", backend._explain_provider_error("401 Invalid API key"))
            self.assertNotIn("STEPFUN_API_KEY", backend._explain_provider_error("401 Invalid API key"))
            self.assertIn("step-5-preview", backend._explain_provider_error('404 The model "x" does not exist'))
            self.assertNotIn("CONVEYOR_PI_MODEL", backend._explain_provider_error('404 The model "x" does not exist'))
            limited = backend._explain_provider_error("429 Too Many Requests")
            job = Job("j", JobMode.RUN, "p", "x", error=limited)
            self.assertTrue(_is_rate_limited(backend, job))  # retry detection still sees 429
            self.assertEqual(backend._explain_provider_error("socket hang up"), "socket hang up")


if __name__ == "__main__":
    unittest.main()
