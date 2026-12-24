"""Timeout, cancel and a lingering child must not leave a job running.

Each fake CLI starts a background child that holds stdout and stderr open
and would write a file after 30 s. The job must end anyway, and that child
must be gone and must never write its file.
"""
from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from conveyor.core.config import Settings
from runner.claude_code import ClaudeCodeBackend
from runner.core import CodexRunner
from runner.pi_agent import PiBackend
from runner.pooled import create_worker_backend
from runner.types import Job, JobMode, JobState

KINDS = ("codex", "claude", "cli", "pi")
TIMEOUT_SECONDS = 1
GRACE_SECONDS = 5.0  # runner.process_group.stop_group default
BOUND_SECONDS = GRACE_SECONDS + 6

HANG = "sleep 30\n"
FINISH = {
    "codex": "printf done > '@FINAL@'\n",
    "claude": "echo '{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": false, \"result\": \"done\"}'\n",
    "cli": "echo done\n",
    "pi": (
        "echo '{\"type\": \"message_end\", \"message\": {\"role\": \"assistant\", \"content\": [{\"type\": \"text\", \"text\": \"done\"}]}}'\n"
        "echo '{\"type\": \"agent_end\", \"messages\": [{\"role\": \"assistant\", \"content\": [{\"type\": \"text\", \"text\": \"done\"}]}]}'\n"
    ),
}


def _settings(root: Path, codex_bin: str) -> Settings:
    state_root = root.parent / "state"
    (state_root / "tasks").mkdir(parents=True, exist_ok=True)
    return Settings(
        telegram_bot_token="unused",
        telegram_allowed_user_id=1,
        codex_workspace_root=root,
        codex_bin=codex_bin,
        codex_task_root=state_root / "tasks",
        codex_model=None,
        codex_timeout_seconds=TIMEOUT_SECONDS,
        telegram_progress_seconds=1,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=state_root / "memory",
        user_timezone="UTC",
        workers_unsandboxed=True,
        chat_mode="auto",
        chat_api_key="sk-test-deepseek",
        chat_model="deepseek-flash",
        chat_tools_enabled=True,
    )


class _Scenario:
    def __init__(self, directory: Path, kind: str, body: str) -> None:
        self.root = directory / "wt"
        self.root.mkdir()
        self.final = directory / "final.txt"
        self.late = directory / "late.txt"
        self.grandchild_pid_file = directory / "grandchild.pid"
        fake = directory / f"fake-{kind}"
        fake.write_text(
            "#!/bin/sh\n"
            "cat > /dev/null\n"
            f"(sleep 30; echo late > '{self.late}') &\n"
            f"echo $! > '{self.grandchild_pid_file}'\n"
            + body.replace("@FINAL@", str(self.final)),
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        settings = _settings(self.root, str(fake))
        if kind == "codex":
            self.backend = CodexRunner(settings)
        elif kind == "claude":
            self.backend = ClaudeCodeBackend(settings)
            self.backend.claude_bin = str(fake)
        elif kind == "cli":
            self.backend = create_worker_backend("grok", settings)
            self.backend.cli_bin = str(fake)
        else:
            self.backend = PiBackend(settings)
            self.backend.pi_bin = str(fake)
        self.job = Job(
            f"job-{kind}", JobMode.FIX, "do it", "unused", state=JobState.RUNNING,
            worktree_path=self.root, log_path=directory / "attempt.log",
            final_message_path=self.final,
        )

    async def attempt(self) -> None:
        async def on_progress(_text: str) -> None:
            pass
        await self.backend._run_codex_attempt(self.job, on_progress)

    async def wait_started(self) -> None:
        deadline = time.monotonic() + 10
        while self.job.process is None or not self.grandchild_pid_file.exists() \
                or not self.grandchild_pid_file.read_text(encoding="utf-8").strip():
            if time.monotonic() > deadline:
                raise AssertionError("fake CLI never started")
            await asyncio.sleep(0.02)

    def assert_grandchild_gone(self, test: unittest.TestCase) -> None:
        pid = int(self.grandchild_pid_file.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 2
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() > deadline:
                test.fail(f"background child {pid} is still running")
            time.sleep(0.05)
        test.assertFalse(self.late.exists(), "background child wrote its file after the job ended")


class ProcessGroupTests(unittest.TestCase):
    def test_timeout_returns_and_stops_the_background_child(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temp:
                scenario = _Scenario(Path(temp), kind, HANG)
                started = time.monotonic()
                asyncio.run(asyncio.wait_for(scenario.attempt(), BOUND_SECONDS))
                self.assertLess(time.monotonic() - started, BOUND_SECONDS)
                if kind == "codex":
                    # The provider guard replaces the error text when it opens its circuit.
                    self.assertTrue(scenario.job.error)
                else:
                    self.assertIn("Timed out", scenario.job.error)
                self.assertIsNone(scenario.job.process)
                scenario.assert_grandchild_gone(self)

    def test_cancel_returns_as_cancelled_and_stops_the_background_child(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temp:
                scenario = _Scenario(Path(temp), kind, HANG)

                async def run() -> None:
                    scenario.backend.current_job = scenario.job
                    attempt = asyncio.create_task(scenario.attempt())
                    await scenario.wait_started()
                    await scenario.backend.cancel()
                    await asyncio.wait_for(attempt, BOUND_SECONDS)

                started = time.monotonic()
                asyncio.run(run())
                self.assertLess(time.monotonic() - started, BOUND_SECONDS)
                self.assertTrue(scenario.job.cancel_requested)
                if kind != "codex":
                    # The codex attempt leaves the cancelled state to the job loop.
                    self.assertEqual(scenario.job.error, "cancelled")
                scenario.assert_grandchild_gone(self)

    def test_normal_exit_keeps_final_text_and_stops_the_background_child(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temp:
                scenario = _Scenario(Path(temp), kind, FINISH[kind])
                started = time.monotonic()
                asyncio.run(asyncio.wait_for(scenario.attempt(), BOUND_SECONDS))
                self.assertLess(time.monotonic() - started, BOUND_SECONDS)
                self.assertEqual(scenario.job.return_code, 0, scenario.job.error)
                self.assertEqual(scenario.job.error, "")
                self.assertEqual(scenario.final.read_text(encoding="utf-8"), "done")
                scenario.assert_grandchild_gone(self)

    def test_cancel_during_spawn_stops_codex_attempt_before_stdin_or_readers(self) -> None:
        from runner import process_group as pg

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            scenario = _Scenario(directory, "codex", "")
            fake = directory / "fake-codex"
            fake.write_text(
                "#!/bin/sh\n"
                "trap 'exit 143' TERM\n"
                "while true; do sleep 0.05; done\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            scenario.job.log_path = directory / "attempt.log"
            real_create = asyncio.create_subprocess_exec
            real_stop = pg.stop_group
            spawned: list[int] = []
            stopped: list[int] = []

            async def create_and_cancel(*args, **kwargs):
                proc = await real_create(*args, **kwargs)
                spawned.append(proc.pid)
                scenario.job.cancel_requested = True
                scenario.job.last_event = "cancelling"
                return proc

            async def spy_stop(proc, *args, **kwargs):
                stopped.append(proc.pid)
                return await real_stop(proc, *args, **kwargs)

            async def spy_cancel_after_spawn(job, proc):
                return await pg.cancel_after_spawn(job, proc, stop=spy_stop)

            started = time.monotonic()
            with patch("asyncio.create_subprocess_exec", side_effect=create_and_cancel), \
                    patch("runner.operators.run.cancel_after_spawn", side_effect=spy_cancel_after_spawn):
                asyncio.run(asyncio.wait_for(scenario.attempt(), BOUND_SECONDS))

            self.assertLess(time.monotonic() - started, BOUND_SECONDS)
            self.assertEqual(len(spawned), 1)
            self.assertEqual(stopped, spawned)
            self.assertIsNone(scenario.job.process)
            self.assertEqual(scenario.job.error, "cancelled")
            self.assertIsNotNone(scenario.job.return_code)
            self.assertFalse(scenario.final.exists())
            self.assertFalse(scenario.job.log_path.exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(spawned[0], 0)


if __name__ == "__main__":
    unittest.main()
