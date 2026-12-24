from __future__ import annotations

import asyncio
import faulthandler
import io
import json
import os
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conveyor.core.config import Settings
from conveyor.core.redaction import redact_text
from runner.claude_code import ClaudeCodeBackend
from runner.providers import create_agent_backend
from runner.types import Job, JobMode, JobState, StreamedProse


def _settings(root: Path) -> Settings:
    root = root.resolve()
    state_root = root.parent / f".{root.name}-conveyor-test"
    return Settings(
        telegram_bot_token="unused",
        telegram_allowed_user_id=1,
        codex_workspace_root=root,
        codex_bin="codex",
        codex_task_root=state_root / "tasks",
        codex_model=None,
        codex_timeout_seconds=5,
        telegram_progress_seconds=1,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=state_root / "memory",
        user_timezone="UTC",
    )


class ClaudeCodeBackendTests(unittest.TestCase):
    def test_text_delta_is_visible(self) -> None:
        progress, result = ClaudeCodeBackend._claude_event({
            "type": "stream_event",
            "event": {"delta": {"type": "text_delta", "text": "hello"}},
        })
        self.assertEqual(progress, "hello")
        self.assertEqual(result, "")

    def test_text_delta_keeps_its_whitespace(self) -> None:
        for text in (" checked", "\n\n", "  indented"):
            with self.subTest(text=text):
                parsed = ClaudeCodeBackend._parse_claude_event({
                    "type": "stream_event",
                    "event": {"delta": {"type": "text_delta", "text": text}},
                })
                self.assertEqual(parsed.progress, text)
                self.assertEqual(parsed.payload, {"text": text})
                self.assertEqual(parsed.kind, "assistant.delta")

    def test_thinking_delta_is_not_exposed(self) -> None:
        progress, result = ClaudeCodeBackend._claude_event({
            "type": "stream_event",
            "event": {"delta": {"type": "thinking_delta", "thinking": "private"}},
        })
        self.assertEqual((progress, result), ("", ""))

    def test_tool_use_becomes_compact_indicator(self) -> None:
        progress, _ = ClaudeCodeBackend._claude_event({
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "secret"}}]},
        })
        self.assertEqual(progress, "🔧 Bash...")
        self.assertNotIn("secret", progress)

    def test_result_becomes_final_text(self) -> None:
        progress, result = ClaudeCodeBackend._claude_event({"type": "result", "result": "done"})
        self.assertEqual(progress, "")
        self.assertEqual(result, "done")

    def test_error_and_tool_result_are_translated_without_content(self) -> None:
        tool = ClaudeCodeBackend._parse_claude_event({
            "type": "user",
            "message": {"content": [{
                "type": "tool_result", "tool_use_id": "tool-1",
                "content": "secret output", "is_error": True,
            }]},
        })
        self.assertEqual(tool.kind, "tool.failed")
        self.assertEqual(tool.tool_call_id, "tool-1")
        self.assertNotIn("secret", str(tool.payload))
        error = ClaudeCodeBackend._parse_claude_event({
            "type": "result", "subtype": "error_max_turns", "is_error": True,
            "result": "stopped",
        })
        self.assertEqual(error.error, "stopped")
        self.assertEqual(error.kind, "agent.error")

    def test_commands_are_mode_scoped_and_never_enable_shell_or_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            backend = ClaudeCodeBackend(_settings(Path(temp)))
            run = backend._claude_command(Job("run-1", JobMode.RUN, "inspect", "unused"))
            fix = backend._claude_command(Job("fix-1", JobMode.FIX, "edit", "unused"))
        self.assertIn("--safe-mode", run)
        self.assertIn("--strict-mcp-config", run)
        self.assertIn("--no-session-persistence", run)
        self.assertEqual(run[run.index("--permission-mode") + 1], "plan")
        self.assertEqual(run[run.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(fix[fix.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(fix[fix.index("--tools") + 1], "Read,Glob,Grep,Edit,Write")
        self.assertNotIn("Bash", " ".join(fix))
        self.assertNotIn("bypassPermissions", " ".join(fix))
        self.assertNotIn("inspect", run)
        self.assertNotIn("edit", fix)

    def test_factory_is_codex_by_default_and_invalid_selection_is_safe(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CONVEYOR_AGENT_BACKEND", None)
            backend = create_agent_backend(_settings(Path(temp)))
            self.assertEqual(backend.name, "codex")
            with self.assertRaisesRegex(ValueError, "Unsupported agent backend"):
                create_agent_backend(_settings(Path(temp)), "unknown")

    def test_child_environment_does_not_inherit_unrelated_service_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ,
            {"UNRELATED_SERVICE_PASSWORD": "do-not-pass", "TELEGRAM_BOT_TOKEN": "do-not-pass"},
            clear=False,
        ):
            child = ClaudeCodeBackend(_settings(Path(temp)))._child_env()
        self.assertNotIn("UNRELATED_SERVICE_PASSWORD", child)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", child)

    def test_attempt_persists_only_sanitized_projection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            fake = root / "fake-claude"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "events = [\n"
                " {'type':'stream_event','event':{'delta':{'type':'thinking_delta','thinking':'private chain'}}},\n"
                " {'type':'assistant','message':{'content':[{'type':'tool_use','id':'t1','name':'Edit','input':{'command':'dangerous-command'}}]}},\n"
                " {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'t1','content':'secret output'}]}},\n"
                " {'type':'result','subtype':'success','is_error':False,'result':'done'},\n"
                "]\n"
                "for event in events: print(json.dumps(event), flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            backend = ClaudeCodeBackend(_settings(root))
            backend.claude_bin = str(fake)
            job = Job("job-1", JobMode.FIX, "edit safely", "unused")
            job.worktree_path = root
            job.log_path = root / "attempt.jsonl"
            job.final_message_path = root / "final.txt"
            progress: list[str] = []

            async def run() -> None:
                async def on_progress(value: str) -> None:
                    progress.append(value)
                await backend._run_codex_attempt(job, on_progress)

            asyncio.run(run())
            log = job.log_path.read_text(encoding="utf-8")
            self.assertEqual(job.return_code, 0)
            self.assertEqual(job.final_message_path.read_text(encoding="utf-8"), "done")
            self.assertIn("tool.started", log)
            self.assertIn("tool.completed", log)
            self.assertNotIn("private chain", log)
            self.assertNotIn("dangerous-command", log)
            self.assertNotIn("secret output", log)
            self.assertIn("🔧 Edit...", progress)

    def test_streamed_delta_progress_is_marked_as_already_stored(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            fake = root / "fake-claude-deltas"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "deltas = ['I', ' checked', ' the', ' login file.']\n"
                "for piece in deltas:\n"
                "    print(json.dumps({'type': 'stream_event', 'event': "
                "{'delta': {'type': 'text_delta', 'text': piece}}}), flush=True)\n"
                "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
                "'result': ''.join(deltas)}), flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            backend = ClaudeCodeBackend(_settings(root))
            backend.claude_bin = str(fake)
            job = Job("job-deltas", JobMode.FIX, "check", "unused", external_id="queue-1")
            job.worktree_path = root
            job.log_path = root / "attempt.jsonl"
            job.final_message_path = root / "final.txt"
            updates: list[str] = []

            async def run() -> None:
                async def on_progress(value: str) -> None:
                    updates.append(value)
                await backend._run_codex_attempt(job, on_progress)

            asyncio.run(run())
            self.assertEqual(job.return_code, 0, job.error)
            # The delta's event is stored by the reader, so progress() only
            # needs the visible piece; it is flagged to skip the store.
            self.assertEqual([str(value) for value in updates], ["I", "checked", "the", "login file."])
            for value in updates:
                self.assertIsInstance(value, StreamedProse)
            logged = "".join(
                json.loads(line)["payload"]["text"]
                for line in job.log_path.read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("kind") == "assistant.delta"
            )
            self.assertEqual(logged, "I checked the login file.")

    def test_secret_split_across_deltas_is_redacted_in_stored_events(self) -> None:
        pieces = ["先看这个密钥 ", "sk-ab", "cdefghijklmnopqrstuvwxyz0123", " 然后继续"]
        full = "".join(pieces)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            fake = root / "fake-claude-split-secret"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                f"pieces = {pieces!r}\n"
                "for piece in pieces:\n"
                "    print(json.dumps({'type': 'stream_event', 'event': "
                "{'delta': {'type': 'text_delta', 'text': piece}}}), flush=True)\n"
                "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
                f"'result': {full!r}}}), flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            backend = ClaudeCodeBackend(_settings(root))
            backend.claude_bin = str(fake)
            job = Job("job-split-secret", JobMode.FIX, "check", "unused", external_id="queue-2")
            job.worktree_path = root
            job.log_path = root / "attempt.jsonl"
            job.final_message_path = root / "final.txt"

            async def run() -> None:
                async def on_progress(_value: str) -> None:
                    pass
                await backend._run_codex_attempt(job, on_progress)

            asyncio.run(run())
            self.assertEqual(job.return_code, 0, job.error)
            conn = sqlite3.connect(_settings(root).codex_memory_root / "state" / "job_queue.sqlite3")
            try:
                rows = conn.execute(
                    "SELECT payload_json FROM agent_events WHERE job_id = ? "
                    "AND kind = 'assistant.delta' ORDER BY sequence",
                    ("queue-2",),
                ).fetchall()
            finally:
                conn.close()
            stored = "".join(json.loads(row[0])["text"] for row in rows)
            self.assertEqual(stored, redact_text(full))
            self.assertNotIn("abcdefghijklmnop", stored)
            logged = "".join(
                json.loads(line)["payload"]["text"]
                for line in job.log_path.read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("kind") == "assistant.delta"
            )
            self.assertEqual(logged, redact_text(full))
            self.assertNotIn("abcdefghijklmnop", logged)

    def test_split_secrets_never_reach_job_log(self) -> None:
        pieces = [
            "password: ",
            "hunter2secret",
            " and ghp_ABCDEFGHIJ",
            "KLMNOPQRSTUVWXYZ0123456789",
        ]
        full = "".join(pieces)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            fake = root / "fake-claude-log-split-secret"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                f"pieces = {pieces!r}\n"
                "for piece in pieces:\n"
                "    print(json.dumps({'type': 'stream_event', 'event': "
                "{'delta': {'type': 'text_delta', 'text': piece}}}), flush=True)\n"
                "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
                f"'result': {full!r}}}), flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            backend = ClaudeCodeBackend(_settings(root))
            backend.claude_bin = str(fake)
            job = Job("job-log-split", JobMode.FIX, "check", "unused")
            job.worktree_path = root
            job.log_path = root / "attempt.jsonl"
            job.final_message_path = root / "final.txt"

            async def run() -> None:
                async def on_progress(_value: str) -> None:
                    pass
                await backend._run_codex_attempt(job, on_progress)

            asyncio.run(run())
            self.assertEqual(job.return_code, 0, job.error)
            raw_log = job.log_path.read_text(encoding="utf-8")
            for fragment in ("hunter2secret", "ghp_ABCDEFGHIJ", "KLMNOPQRSTUVWXYZ0123456789"):
                self.assertNotIn(fragment, raw_log)
            logged = "".join(
                json.loads(line)["payload"]["text"]
                for line in raw_log.splitlines()
                if json.loads(line).get("kind") == "assistant.delta"
            )
            self.assertEqual(logged, redact_text(full))
            parsed = ClaudeCodeBackend._parse_claude_event({
                "type": "stream_event",
                "event": {"delta": {"type": "text_delta", "text": "hunter2secret"}},
            })
            self.assertIsNone(ClaudeCodeBackend._safe_log_record(parsed))

    def test_prose_flushes_before_tool_and_retry_progress_and_batches_deltas(self) -> None:
        script_events = [
            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Let me look at"}}},
            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": " the config"}}},
            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": " file."}}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "我先看一下配置文件，然后再修改登录逻辑。"}}},
            {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 3},
            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "继续"}}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Edit", "input": {}}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "done"},
        ]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            fake = root / "fake-claude-order"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                f"for event in {script_events!r}:\n"
                "    print(json.dumps(event, ensure_ascii=False), flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            settings = _settings(root)
            backend = ClaudeCodeBackend(settings)
            backend.claude_bin = str(fake)
            job = Job("job-order", JobMode.FIX, "check", "unused", external_id="queue-order")
            job.worktree_path = root
            job.log_path = root / "attempt.jsonl"
            job.final_message_path = root / "final.txt"

            from conveyor.agents.agent_events import emit_event

            async def run() -> None:
                async def on_progress(value: str) -> None:
                    # Mirror handlers/jobs.py: non-StreamedProse progress is stored.
                    if not isinstance(value, StreamedProse):
                        emit_event(settings, "assistant.delta", str(job.external_id), {"text": value})
                await backend._run_codex_attempt(job, on_progress)

            asyncio.run(run())
            self.assertEqual(job.return_code, 0, job.error)
            conn = sqlite3.connect(settings.codex_memory_root / "state" / "job_queue.sqlite3")
            try:
                rows = conn.execute(
                    "SELECT kind, payload_json FROM agent_events WHERE job_id = ? ORDER BY sequence",
                    ("queue-order",),
                ).fetchall()
            finally:
                conn.close()
        deltas = [json.loads(p)["text"] for k, p in rows if k == "assistant.delta"]
        joined = "".join(deltas)
        self.assertEqual(
            joined,
            "Let me look at the config file.🔧 Read..."
            "我先看一下配置文件，然后再修改登录逻辑。Claude retrying (1/3)…"
            "继续🔧 Edit...",
        )
        # First delta flushes immediately (last_delta_emit starts at 0.0, as in
        # Pi); the next two batch together ahead of the tool label.
        self.assertEqual(
            deltas,
            [
                "Let me look ",
                "at the config file.",
                "🔧 Read...",
                "我先看一下配置文件，然后再修改登录逻辑。",
                "Claude retrying (1/3)…",
                "继续",
                "🔧 Edit...",
            ],
        )

    def test_full_fix_lifecycle_isolated_until_apply_and_discard(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Conveyor Test"], cwd=root, check=True)
            tracked = root / "docs" / "tracked.md"
            tracked.parent.mkdir()
            tracked.write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "add", "docs/tracked.md"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-qm", "initial"], cwd=root, check=True)
            fake = root / ".git" / "fake-claude"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "from pathlib import Path\n"
                "Path('docs/tracked.md').write_text('after\\n', encoding='utf-8')\n"
                "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'edited'}), flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            backend = ClaudeCodeBackend(_settings(root))
            backend.claude_bin = str(fake)

            async def scenario() -> None:
                async def on_progress(_value: str) -> None:
                    pass
                job = await backend.start(JobMode.FIX, "change docs/tracked.md", on_progress)
                for _ in range(200):
                    if job.state is not JobState.RUNNING:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(job.state, JobState.COMPLETED, job.error)
                self.assertEqual(tracked.read_text(encoding="utf-8"), "before\n")
                self.assertEqual((job.worktree_path / "docs" / "tracked.md").read_text(encoding="utf-8"), "after\n")
                self.assertIn("docs/tracked.md", await backend.diff_job(job.id, job.worktree_path))
                applied = await backend.apply_job(job.id, job.worktree_path)
                self.assertIn("Applied", applied)
                self.assertEqual(tracked.read_text(encoding="utf-8"), "after\n")
                discarded = await backend.discard_job(job.id, job.worktree_path)
                self.assertIn("Discarded", discarded)
                self.assertFalse(job.worktree_path.exists())

            asyncio.run(scenario())

    def test_stop_requested_during_spawn_stops_provider_before_running(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            fake = root / "fake-claude"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "open('ran.txt', 'w').write('ran')\n"
                "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'done'}), flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            backend = ClaudeCodeBackend(_settings(root))
            backend.claude_bin = str(fake)
            job = Job("job-1", JobMode.FIX, "edit safely", "unused")
            job.worktree_path = root
            job.log_path = root / "attempt.jsonl"
            job.final_message_path = root / "final.txt"
            real_create = asyncio.create_subprocess_exec

            async def create_and_cancel(*args, **kwargs):
                proc = await real_create(*args, **kwargs)
                job.cancel_requested = True
                return proc

            async def on_progress(_value: str) -> None:
                pass

            with patch("runner.claude_code.asyncio.create_subprocess_exec", side_effect=create_and_cancel):
                asyncio.run(backend._run_codex_attempt(job, on_progress))

            self.assertIsNone(job.process)
            self.assertEqual(job.error, "cancelled")
            self.assertFalse((root / "ran.txt").exists())
            self.assertFalse(job.final_message_path.exists())

    def test_full_lifecycle_cancel_terminates_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Conveyor Test"], cwd=root, check=True)
            (root / "README.md").write_text("unchanged\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-qm", "initial"], cwd=root, check=True)
            fake = root / ".git" / "slow-claude"
            fake.write_text(
                "#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            backend = ClaudeCodeBackend(_settings(root))
            backend.claude_bin = str(fake)

            async def scenario() -> None:
                async def on_progress(_value: str) -> None:
                    pass
                existing = asyncio.all_tasks()
                job = await backend.start(JobMode.RUN, "wait", on_progress)
                for _ in range(200):
                    if job.process is not None:
                        break
                    await asyncio.sleep(0.01)
                self.assertIsNotNone(job.process)
                response = await backend.cancel()
                self.assertIn("Cancellation requested", response)
                for _ in range(200):
                    if job.state is not JobState.RUNNING:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(job.state, JobState.CANCELLED, job.error)
                self.assertEqual((root / "README.md").read_text(encoding="utf-8"), "unchanged\n")
                await backend.discard_job(job.id, job.worktree_path)
                # Run 44691210444: the watchdog showed asyncio.run stuck cancelling a
                # task left over after this scenario. Wait for the job's own tasks here
                # and, if one never finishes, fail with the await it is stuck on.
                leftover = asyncio.all_tasks() - existing - {asyncio.current_task()}
                if leftover:
                    _done, pending = await asyncio.wait(leftover, timeout=20)
                    if pending:
                        report = io.StringIO()
                        for task in pending:
                            task.print_stack(file=report)
                        self.fail("job tasks still running 20 s after cancel:\n" + report.getvalue())

            # CI hung here twice on 2026-11-19 (runs 44553097269, 44639787020) until
            # the 30-minute job timeout; it does not reproduce locally. A hang
            # inside the loop now fails this test after 60 s; one that freezes
            # the loop itself (a blocking lock, teardown) dumps every thread's
            # stack and exits after 120 s, so the next occurrence says where.
            faulthandler.dump_traceback_later(120, exit=True)
            try:
                asyncio.run(asyncio.wait_for(scenario(), timeout=60))
            finally:
                faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    unittest.main()
