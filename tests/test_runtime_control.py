from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from conveyor.core import runtime_control
from conveyor.core.runtime_control import COMMAND_CANCEL, RuntimeControl, watch_runtime_commands


class FakeRunner:
    def __init__(self, job_id: str) -> None:
        self.current_job = SimpleNamespace(external_id=job_id)
        self.cancelled = False

    async def cancel(self) -> str:
        self.cancelled = True
        self.current_job = None
        return "cancelled"


class FailingRunner(FakeRunner):
    async def cancel(self) -> str:
        raise RuntimeError("cancel failed")


class RegisteringRunner(FakeRunner):
    """A backend like PiBackend or a pool member: it registers on construction."""

    def __init__(self, job_id: str) -> None:
        super().__init__(job_id)
        runtime_control.register_runtime_runner(self)


class RuntimeControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "state" / "job_queue.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """CREATE TABLE queued_jobs (
                    id TEXT PRIMARY KEY,
                    metadata_json TEXT,
                    updated_at TEXT
                )"""
            )
            conn.execute(
                "INSERT INTO queued_jobs (id, metadata_json, updated_at) VALUES ('q1', '{}', '')"
            )
            conn.commit()
        finally:
            conn.close()
        self.control = RuntimeControl(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_bind_owner_uses_existing_job_metadata(self) -> None:
        self.assertTrue(self.control.bind_job_owner("q1", "telegram:host:1"))
        self.assertEqual(self.control.owner_for_job("q1"), "telegram:host:1")
        conn = sqlite3.connect(self.db_path)
        try:
            raw = conn.execute("SELECT metadata_json FROM queued_jobs WHERE id = 'q1'").fetchone()[0]
        finally:
            conn.close()
        metadata = json.loads(raw)
        self.assertEqual(metadata["execution_owner_id"], "telegram:host:1")
        self.assertIn("execution_owner_bound_at", metadata)

    def test_missing_job_has_no_owner_and_cannot_receive_command(self) -> None:
        self.assertIsNone(self.control.owner_for_job("missing"))
        with self.assertRaises(ValueError):
            self.control.submit("missing", "", COMMAND_CANCEL)

    def test_duplicate_pending_cancel_is_collapsed(self) -> None:
        first = self.control.submit("q1", "owner", COMMAND_CANCEL)
        second = self.control.submit("q1", "owner", COMMAND_CANCEL)
        self.assertEqual(first.id, second.id)

    def test_concurrent_duplicate_cancel_is_collapsed_atomically(self) -> None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            commands = list(pool.map(
                lambda _index: self.control.submit("q1", "owner", COMMAND_CANCEL),
                range(24),
            ))
        self.assertEqual(len({command.id for command in commands}), 1)

    def test_claim_is_owner_and_job_scoped(self) -> None:
        self.control.submit("q1", "owner-a", COMMAND_CANCEL)
        self.assertIsNone(self.control.claim_next("owner-b", "q1"))
        command = self.control.claim_next("owner-a", "q1")
        self.assertIsNotNone(command)
        assert command is not None
        self.assertEqual(command.status, "claimed")
        self.assertIsNone(self.control.claim_next("owner-a", "q1"))

    def test_stale_owner_cannot_claim_old_command(self) -> None:
        self.control.submit("q1", "old-owner", COMMAND_CANCEL)
        self.assertIsNone(self.control.claim_next("new-owner", "q1"))

    def test_claim_is_atomic_across_consumers(self) -> None:
        self.control.submit("q1", "owner", COMMAND_CANCEL)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            claimed = list(pool.map(
                lambda _index: self.control.claim_next("owner", "q1"),
                range(16),
            ))
        self.assertEqual(sum(command is not None for command in claimed), 1)

    def test_watcher_delivers_cancel_to_live_owner(self) -> None:
        settings = SimpleNamespace(codex_memory_root=self.root)
        runner = FakeRunner("q1")
        self.control.submit("q1", "owner", COMMAND_CANCEL)
        asyncio.run(
            watch_runtime_commands(
                settings,
                runner,
                job_id="q1",
                owner_id="owner",
                poll_seconds=0.01,
            )
        )
        self.assertTrue(runner.cancelled)
        conn = sqlite3.connect(self.db_path)
        try:
            status = conn.execute("SELECT status FROM runtime_commands LIMIT 1").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(status, "completed")

    def test_watcher_records_failed_cancel(self) -> None:
        settings = SimpleNamespace(codex_memory_root=self.root)
        runner = FailingRunner("q1")
        command = self.control.submit("q1", "owner", COMMAND_CANCEL)
        asyncio.run(watch_runtime_commands(
            settings, runner, job_id="q1", owner_id="owner", poll_seconds=0.01,
        ))
        result = self.control.get(command.id)
        self.assertIsNotNone(result)
        self.assertEqual(result.status, "failed")
        self.assertIn("cancel failed", result.result)

    def test_prune_removes_stale_commands_in_every_status(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                """INSERT INTO runtime_commands
                   (id, job_id, owner_id, kind, status, created_at, claimed_at, completed_at)
                   VALUES (?, 'q1', 'owner', 'cancel', ?, ?, ?, ?)""",
                [
                    ("pending-old", "pending", old, None, None),
                    ("claimed-old", "claimed", old, old, None),
                    ("completed-old", "completed", old, old, old),
                    ("failed-old", "failed", old, old, old),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.control.prune(86_400), 4)


class _CountingControl(RuntimeControl):
    def __init__(self, db_path: Path) -> None:
        super().__init__(db_path)
        self.binds = 0

    def bind_job_owner(self, job_id: str, owner_id: str) -> bool:
        self.binds += 1
        return super().bind_job_owner(job_id, owner_id)


_REAL_WATCHER = runtime_control.watch_runtime_commands


def _fast_watcher(settings, runner, *, job_id, owner_id):
    """The real watcher, polling quickly so a test does not wait 0.5 s per turn."""
    return _REAL_WATCHER(
        settings, runner, job_id=job_id, owner_id=owner_id, poll_seconds=0.02,
    )


class LiveBindingTests(unittest.TestCase):
    """The execution owner is written once per run, not once per output line."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "state" / "job_queue.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._execute("CREATE TABLE queued_jobs (id TEXT PRIMARY KEY, metadata_json TEXT, updated_at TEXT)")
        self._execute("INSERT INTO queued_jobs (id, metadata_json, updated_at) VALUES ('q1', '{}', '')")
        self.control = _CountingControl(self.db_path)
        key = str(self.db_path.resolve())
        runtime_control._controls[key] = self.control
        self.addCleanup(runtime_control._controls.pop, key, None)
        self.settings = SimpleNamespace(codex_memory_root=self.root)
        self.runner = FakeRunner("q1")
        self.addCleanup(self._reset_globals)
        # Another module may have left a runner registered; start from clean.
        self._reset_globals()
        runtime_control.register_runtime_runner(self.runner)

    def _reset_globals(self) -> None:
        runtime_control._live_command_tasks.clear()
        getattr(runtime_control, "_watch_targets", {}).clear()
        getattr(runtime_control, "_bound_jobs", set()).clear()
        getattr(runtime_control, "_last_touch_at", {}).clear()
        runtime_control._touch_clock = time.monotonic
        runtime_control._live_runner = None
        runtime_control._live_owner_id = None

    def _execute(self, sql: str, params: tuple = ()) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                conn.execute(sql, params)
        finally:
            conn.close()

    def _updated_at(self, job_id: str = "q1") -> str:
        conn = sqlite3.connect(self.db_path)
        try:
            return str(conn.execute(
                "SELECT updated_at FROM queued_jobs WHERE id = ?", (job_id,)
            ).fetchone()[0])
        finally:
            conn.close()

    def test_twenty_calls_for_one_job_bind_once_and_start_one_watcher(self) -> None:
        async def scenario():
            for _ in range(20):
                self.assertEqual(
                    runtime_control.bind_live_job(self.settings, "q1"),
                    runtime_control._live_owner_id,
                )
            return list(runtime_control._live_command_tasks.values())

        tasks = asyncio.run(scenario())
        self.assertEqual(self.control.binds, 1)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(self.control.owner_for_job("q1"), runtime_control.runtime_owner_id())

    def test_a_new_job_object_rebinds_after_the_first_watcher_ended(self) -> None:
        async def scenario():
            runtime_control.bind_live_job(self.settings, "q1")
            first = runtime_control._live_command_tasks["q1"]
            self.runner.current_job = None          # the first job finished
            await asyncio.wait_for(first, timeout=2)
            self.runner.current_job = SimpleNamespace(external_id="q1")   # a retry
            runtime_control.bind_live_job(self.settings, "q1")
            runtime_control.bind_live_job(self.settings, "q1")            # already bound
            return first, runtime_control._live_command_tasks.get("q1")

        with mock.patch.object(runtime_control, "watch_runtime_commands", _fast_watcher):
            first, second = asyncio.run(scenario())
        self.assertTrue(first.done())
        self.assertIsNotNone(second)
        self.assertIsNot(second, first)
        self.assertEqual(self.control.binds, 2)

    def test_a_missing_queue_row_is_retried_on_the_next_call(self) -> None:
        self.runner.current_job = SimpleNamespace(external_id="missing")

        async def scenario():
            runtime_control.bind_live_job(self.settings, "missing")
            self.assertIsNone(self.control.owner_for_job("missing"))
            self._execute("INSERT INTO queued_jobs (id, metadata_json, updated_at) VALUES ('missing', '{}', '')")
            runtime_control.bind_live_job(self.settings, "missing")
            runtime_control.bind_live_job(self.settings, "missing")   # now skipped
            return len(runtime_control._live_command_tasks)

        self.assertEqual(asyncio.run(scenario()), 1)
        self.assertEqual(self.control.binds, 2)
        self.assertEqual(self.control.owner_for_job("missing"), runtime_control.runtime_owner_id())

    def test_a_switch_to_another_runner_while_the_old_watcher_sleeps_rebinds(self) -> None:
        """A quota retry restarts the job on another worker under the same id.

        The old watcher is still sleeping when the retry binds, so it takes the
        'already bound' path and keeps a watcher that polls a runner with no
        current job: it exits, and the cancel command is never claimed.
        """
        other = FakeRunner("q1")

        async def scenario():
            runtime_control.bind_live_job(self.settings, "q1", self.runner)
            first = runtime_control._live_command_tasks["q1"]
            await asyncio.sleep(0.05)   # the old watcher polled and is sleeping
            self.assertFalse(first.done())
            # The console already knows the owner, so the press lands first.
            control = runtime_control.get_runtime_control(self.settings)
            command = control.submit("q1", runtime_control._live_owner_id, COMMAND_CANCEL)
            self.runner.current_job = None          # worker 1's job ended
            other.current_job = SimpleNamespace(external_id="q1")   # retry on worker 2
            runtime_control.bind_live_job(self.settings, "q1", other)
            second = runtime_control._live_command_tasks["q1"]
            await asyncio.gather(first, return_exceptions=True)
            await asyncio.wait_for(asyncio.shield(second), timeout=2)
            return first, second, control.get(command.id).status

        with mock.patch.object(runtime_control, "watch_runtime_commands", _fast_watcher):
            first, second, command_status = asyncio.run(scenario())
        self.assertTrue(first.done())
        self.assertIsNot(second, first)
        self.assertTrue(other.cancelled)
        self.assertEqual(command_status, "completed")

    def test_a_command_the_old_watcher_claimed_is_delivered_to_the_new_one(self) -> None:
        other = FakeRunner("q1")

        async def scenario():
            runtime_control.bind_live_job(self.settings, "q1", self.runner)
            first = runtime_control._live_command_tasks["q1"]
            await asyncio.sleep(0.05)   # the old watcher polled and is sleeping
            self.assertFalse(first.done())
            control = runtime_control.get_runtime_control(self.settings)
            command = control.submit("q1", runtime_control._live_owner_id, COMMAND_CANCEL)
            # The old watcher claimed it just before its runner lost the job.
            self.assertIsNotNone(control.claim_next(runtime_control._live_owner_id, "q1"))
            self.runner.current_job = None
            other.current_job = SimpleNamespace(external_id="q1")
            runtime_control.bind_live_job(self.settings, "q1", other)
            second = runtime_control._live_command_tasks["q1"]
            await asyncio.gather(first, return_exceptions=True)
            await asyncio.wait_for(asyncio.shield(second), timeout=2)
            return control.get(command.id)

        with mock.patch.object(runtime_control, "watch_runtime_commands", _fast_watcher):
            result = asyncio.run(scenario())
        self.assertTrue(other.cancelled)
        self.assertFalse(self.runner.cancelled)
        self.assertEqual(result.status, "completed")

    def test_without_a_running_loop_it_binds_but_remembers_nothing(self) -> None:
        owner = runtime_control.bind_live_job(self.settings, "q1")
        self.assertEqual(owner, runtime_control._live_owner_id)
        self.assertEqual(runtime_control._live_command_tasks, {})
        self.assertEqual(self.control.owner_for_job("q1"), owner)
        # No watcher can ever prune it, so a later call writes again.
        runtime_control.bind_live_job(self.settings, "q1")
        self.assertEqual(self.control.binds, 2)

    def test_the_runners_own_job_is_bound_even_after_another_backend_registers(self) -> None:
        """A later pool member or throwaway backend must not hide this job.

        Every CodexRunner subclass registers from its constructor, so the
        process-wide runner can name a backend that never ran this job.
        """
        runtime_control._live_runner = RegisteringRunner("some-other-job")

        async def scenario():
            owner = runtime_control.bind_live_job(self.settings, "q1", self.runner)
            task = runtime_control._live_command_tasks.get("q1")
            control = runtime_control.get_runtime_control(self.settings)
            command = control.submit("q1", owner, COMMAND_CANCEL)
            await asyncio.wait_for(asyncio.shield(task), timeout=2)
            return owner, control.get(command.id).status

        with mock.patch.object(runtime_control, "watch_runtime_commands", _fast_watcher):
            owner, command_status = asyncio.run(scenario())
        self.assertEqual(owner, runtime_control._live_owner_id)
        self.assertEqual(self.control.owner_for_job("q1"), owner)
        self.assertTrue(self.runner.cancelled)
        self.assertEqual(command_status, "completed")

    def test_a_registering_backend_leaves_the_lookup_on_the_entrypoint_runner(self) -> None:
        """emit_codex_event has no runner to pass, so its fallback must still work.

        Every backend registers from its constructor: a pool member or the
        throwaway PiBackend of one destructive task must not take the lookup.
        """
        from runner.providers import create_runtime_runner

        primary = create_runtime_runner(self.settings, provider="codex")
        RegisteringRunner("q1")
        self.assertIs(runtime_control._live_runner, primary)

    def test_updated_at_refreshes_at_most_once_per_interval(self) -> None:
        from conveyor.agents.agent_events import emit_codex_event

        now = [1_000.0]
        line = {"type": "item.updated", "item": {"type": "reasoning"}}
        with mock.patch.object(runtime_control, "_touch_clock", lambda: now[0], create=True):
            async def scenario():
                runtime_control.bind_live_job(self.settings, "q1")
                self._execute("UPDATE queued_jobs SET updated_at = 'stale' WHERE id = 'q1'")
                for _ in range(10):
                    emit_codex_event(self.settings, "q1", line)
                    runtime_control.bind_live_job(self.settings, "q1")
                throttled = self._updated_at()
                now[0] += 31.0
                emit_codex_event(self.settings, "q1", line)
                return throttled, self._updated_at()

            throttled, refreshed = asyncio.run(scenario())
        self.assertEqual(throttled, "stale")
        self.assertNotEqual(refreshed, "stale")
        self.assertEqual(self.control.binds, 1)


class _FakeRuntimeJob:
    """A runtime job of a backend that never emits Codex events."""

    def __init__(self) -> None:
        self.id = "runtime-job-1"
        self.state = "running"
        self.summary = ""
        self.error = ""
        self.external_id = None
        self.worktree_path = None


class _NonCodexRunner:
    """Stands in for PiBackend/Claude Code: start() and cancel(), no JSONL."""

    def __init__(self, settings) -> None:
        self.settings = settings
        self.current_job = None
        self.cancels = 0

    async def start(self, mode, prompt, on_progress, **kwargs):
        job = _FakeRuntimeJob()
        self.current_job = job

        async def finish():
            await asyncio.sleep(0.02)
            job.summary = "done"
            job.state = "completed"

        asyncio.get_running_loop().create_task(finish())
        return job

    async def cancel(self) -> str:
        self.cancels += 1
        return "cancelled"


class _Port:
    async def reply(self, msg, text):
        return "placeholder"

    async def send_new(self, msg, text):
        return None

    async def edit_progress(self, msg, placeholder_id, text):
        return True


class JobStartBindingTests(unittest.TestCase):
    """A bot-process Pi/Claude Code job can be stopped from the web console."""

    def setUp(self) -> None:
        from handlers.job_queue import reset_job_queue

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = SimpleNamespace(
            codex_memory_root=self.root,
            conveyor_progress_mode="compact",
            conveyor_session_enabled=False,
            conveyor_max_jobs_per_hour=60,
            conveyor_max_pending_jobs=20,
        )
        self.runner = _NonCodexRunner(self.settings)
        runtime_control._live_runner = None
        runtime_control._live_owner_id = None
        runtime_control.register_runtime_runner(self.runner)
        runtime_control._live_command_tasks.clear()
        self.addCleanup(runtime_control._live_command_tasks.clear)
        for registry in (getattr(runtime_control, "_watch_targets", {}),
                         getattr(runtime_control, "_bound_jobs", set()),
                         getattr(runtime_control, "_last_touch_at", {})):
            registry.clear()
            self.addCleanup(registry.clear)

        from handlers.job_queue import get_job_queue

        reset_job_queue()
        get_job_queue().configure(self.settings, self.runner, recover=False)
        self.addCleanup(reset_job_queue)

    def _only_queue_job(self) -> str:
        conn = sqlite3.connect(self.root / "state" / "job_queue.sqlite3")
        try:
            return str(conn.execute("SELECT id FROM queued_jobs").fetchone()[0])
        finally:
            conn.close()

    def _metadata(self, job_id: str) -> dict:
        conn = sqlite3.connect(self.root / "state" / "job_queue.sqlite3")
        try:
            raw = conn.execute(
                "SELECT metadata_json FROM queued_jobs WHERE id = ?", (job_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        return json.loads(raw or "{}")

    def _state(self, job_id: str) -> str:
        conn = sqlite3.connect(self.root / "state" / "job_queue.sqlite3")
        try:
            return str(conn.execute(
                "SELECT state FROM queued_jobs WHERE id = ?", (job_id,)
            ).fetchone()[0])
        finally:
            conn.close()

    def test_start_binds_the_owner_and_a_cancel_command_reaches_the_runner(self) -> None:
        from channel.types import InboundMessage
        from handlers import jobs as jobs_module
        from handlers.jobs import handle_codex_job
        from runner.types import JobMode

        msg = InboundMessage(channel="telegram", operator_id="o", chat_id="c",
                             message_id="m", text="run it")
        owner = runtime_control.runtime_owner_id()

        async def scenario():
            await handle_codex_job(msg, _Port(), self.runner, mode=JobMode.RUN,
                                   prompt="run it", wait=False)
            job_id = self._only_queue_job()
            control = runtime_control.get_runtime_control(self.settings)
            for _ in range(100):
                if control.owner_for_job(job_id) and job_id in runtime_control._live_command_tasks:
                    break
                await asyncio.sleep(0.01)
            bound_owner = control.owner_for_job(job_id)
            metadata = self._metadata(job_id)
            command = control.submit(job_id, bound_owner, COMMAND_CANCEL)
            task = runtime_control._live_command_tasks[job_id]
            await asyncio.wait_for(asyncio.shield(task), timeout=2)
            # Let the job's own delivery finish before the loop goes away.
            for _ in range(100):
                if self._state(job_id) == "completed":
                    break
                await asyncio.sleep(0.01)
            return bound_owner, metadata, control.get(command.id).status

        with mock.patch.object(runtime_control, "watch_runtime_commands", _fast_watcher), \
                mock.patch.object(jobs_module, "_sleep", lambda s: asyncio.sleep(0.01)):
            bound_owner, metadata, command_status = asyncio.run(scenario())

        self.assertEqual(bound_owner, owner)
        # The whole-metadata rewrite in bind_runtime_job must not undo the bind.
        self.assertTrue(metadata.get("runtime_job_id"))
        self.assertEqual(metadata.get("execution_owner_id"), owner)
        self.assertEqual(self.runner.cancels, 1)
        self.assertEqual(command_status, "completed")

    def test_the_owner_is_bound_when_the_global_names_another_backend(self) -> None:
        """The handler passes its own runner; the global must not decide."""
        from channel.types import InboundMessage
        from handlers import jobs as jobs_module
        from handlers.jobs import handle_codex_job
        from runner.types import JobMode

        msg = InboundMessage(channel="telegram", operator_id="o", chat_id="c",
                             message_id="m", text="run it")
        runtime_control._live_runner = _NonCodexRunner(self.settings)

        async def scenario():
            await handle_codex_job(msg, _Port(), self.runner, mode=JobMode.RUN,
                                   prompt="run it", wait=False)
            job_id = self._only_queue_job()
            control = runtime_control.get_runtime_control(self.settings)
            for _ in range(100):
                if job_id in runtime_control._live_command_tasks:
                    break
                await asyncio.sleep(0.01)
            for _ in range(100):
                if self._state(job_id) == "completed":
                    break
                await asyncio.sleep(0.01)
            return control.owner_for_job(job_id)

        with mock.patch.object(runtime_control, "watch_runtime_commands", _fast_watcher), \
                mock.patch.object(jobs_module, "_sleep", lambda s: asyncio.sleep(0.01)):
            bound_owner = asyncio.run(scenario())

        self.assertEqual(bound_owner, runtime_control.runtime_owner_id())


if __name__ == "__main__":
    unittest.main()
