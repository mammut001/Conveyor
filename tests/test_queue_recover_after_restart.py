"""A same-boot restart must not leave a finished job RUNNING forever."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from channel.types import InboundMessage
from handlers.job_queue import JobQueue, QueueJobState, _job_worktree, _worktree_in_use


class NullPort:
    async def reply(self, *_args):
        return None


class WorktreeInUseTests(unittest.TestCase):
    """Pure checks against a fake /proc made of cwd symlinks."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.wt = self.root / "worktrees" / "job1"
        (self.wt / "ledger").mkdir(parents=True)

    def _process(self, pid: str, cwd: Path) -> None:
        (self.proc / pid).mkdir()
        os.symlink(cwd, self.proc / pid / "cwd")

    def test_no_process_in_worktree_is_false(self):
        self._process("10", self.root)
        (self.proc / "self").mkdir()  # non-numeric entries are ignored
        self.assertFalse(_worktree_in_use(str(self.wt), self.proc))

    def test_process_in_worktree_or_below_is_true(self):
        self._process("11", self.wt / "ledger")
        self.assertTrue(_worktree_in_use(str(self.wt), self.proc))

    def test_sibling_with_same_prefix_does_not_count(self):
        sibling = self.root / "worktrees" / "job10"
        sibling.mkdir()
        self._process("12", sibling)
        self.assertFalse(_worktree_in_use(str(self.wt), self.proc))

    def test_unknown_when_no_path_or_no_proc(self):
        self.assertIsNone(_worktree_in_use(None, self.proc))
        self.assertIsNone(_worktree_in_use(str(self.wt), self.root / "missing"))

    def test_job_worktree_reads_metadata(self):
        self.assertEqual(_job_worktree(json.dumps({"worktree_path": "/w/x"})), "/w/x")
        self.assertIsNone(_job_worktree("{}"))
        self.assertIsNone(_job_worktree("not json"))
        self.assertIsNone(_job_worktree(None))


@unittest.skipUnless(Path("/proc/sys/kernel/random/boot_id").exists(), "needs Linux /proc")
class SameBootRestartRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.settings = SimpleNamespace(codex_memory_root=self.root,
                                        codex_task_root=self.root / "tasks",
                                        conveyor_max_pending_jobs=20,
                                        conveyor_event_retention_per_job=100)
        self.runner = SimpleNamespace(current_job=None)
        self.first = JobQueue()
        self.first.configure(self.settings, self.runner, recover=False)
        self.wt = self.root / "wt"
        self.wt.mkdir()

    def _running_job_owned_by_dead_process(self, worktree: Path | None):
        msg = InboundMessage(channel="web", operator_id="op", chat_id="chat", message_id=None, text="job")
        ok, _, job = asyncio.run(self.first.enqueue("run", "job", msg, NullPort(), self.runner))
        self.assertTrue(ok)
        asyncio.run(self.first.dequeue(require_idle=True))
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        meta = {"worktree_path": str(worktree)} if worktree else {}
        meta["runtime_job_id"] = "20261210-000000-abcdef12"
        record = self.root / "tasks" / "logs" / meta["runtime_job_id"]
        record.mkdir(parents=True, exist_ok=True)
        (record / "job.json").write_text(json.dumps({"state": "running", "lane": "x"}))
        self.record = record / "job.json"
        conn = self.first._get_conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE queued_jobs SET owner_pid=?, owner_identity=?, metadata_json=? WHERE id=?",
                    (999999999, f"{boot}:99", json.dumps(meta), job.id),
                )
        finally:
            conn.close()
        return job

    def _state_after_restart(self, job):
        second = JobQueue()
        second.configure(self.settings, self.runner, recover=True)
        return asyncio.run(second.get_job(job.id)).state

    def test_idle_worktree_is_interrupted(self):
        job = self._running_job_owned_by_dead_process(self.wt)
        self.assertEqual(self._state_after_restart(job), QueueJobState.INTERRUPTED)
        # The runner's own record must stop saying running, or the lane stays blocked.
        record = json.loads(self.record.read_text())
        self.assertEqual(record["state"], "failed")
        self.assertIn("中断", record["error"])

    def test_worktree_still_used_by_a_survivor_stays_running(self):
        job = self._running_job_owned_by_dead_process(self.wt)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.wt)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(self._state_after_restart(job), QueueJobState.RUNNING)
        self.assertEqual(json.loads(self.record.read_text())["state"], "running")

    def test_stop_button_reclaims_an_orphaned_job(self):
        job = self._running_job_owned_by_dead_process(self.wt)
        self.assertTrue(self.first.reclaim_orphaned(job.id))
        self.assertEqual(asyncio.run(self.first.get_job(job.id)).state, QueueJobState.INTERRUPTED)
        self.assertEqual(json.loads(self.record.read_text())["state"], "failed")
        self.assertFalse(self.first.reclaim_orphaned(job.id))  # already terminal

    def test_stop_button_leaves_a_job_with_a_survivor_alone(self):
        job = self._running_job_owned_by_dead_process(self.wt)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.wt)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertFalse(self.first.reclaim_orphaned(job.id))
        self.assertEqual(asyncio.run(self.first.get_job(job.id)).state, QueueJobState.RUNNING)

    def test_next_dequeue_clears_an_orphan_that_startup_missed(self):
        # Startup ran while a child still worked in the worktree; it then exits.
        job = self._running_job_owned_by_dead_process(self.wt)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.wt)
        second = JobQueue()
        second.configure(self.settings, self.runner, recover=True)
        self.assertEqual(asyncio.run(second.get_job(job.id)).state, QueueJobState.RUNNING)
        child.kill()
        child.wait()
        asyncio.run(second.dequeue(require_idle=True))
        self.assertEqual(asyncio.run(second.get_job(job.id)).state, QueueJobState.INTERRUPTED)
        self.assertEqual(json.loads(self.record.read_text())["state"], "failed")

    def test_dequeue_leaves_a_live_owners_job_alone(self):
        msg = InboundMessage(channel="web", operator_id="op", chat_id="chat", message_id=None, text="job")
        ok, _, job = asyncio.run(self.first.enqueue("run", "job", msg, NullPort(), self.runner))
        asyncio.run(self.first.dequeue(require_idle=True))  # owned by this live process
        asyncio.run(self.first.dequeue(require_idle=True))
        self.assertEqual(asyncio.run(self.first.get_job(job.id)).state, QueueJobState.RUNNING)

    def test_job_without_worktree_keeps_manual_recovery(self):
        job = self._running_job_owned_by_dead_process(None)
        self.assertEqual(self._state_after_restart(job), QueueJobState.RUNNING)


class CancelClearsOrphanTests(unittest.TestCase):
    """The web 停止 path uses the queue's reclaim when no execution owner exists."""

    def _control(self, reclaimed: bool):
        from conveyor.web.web_control import WebControl
        control = WebControl.__new__(WebControl)
        control.settings = SimpleNamespace()
        control.runner = SimpleNamespace()
        calls = []

        async def start_next():
            calls.append("start_next")

        control.queue = SimpleNamespace(reclaim_orphaned=lambda job_id: calls.append(job_id) or reclaimed,
                                        start_next=start_next)
        control.get_job = lambda job_id: {"id": job_id, "state": "running", "metadata": {}}
        return control, calls

    def _cancel(self, control):
        from unittest.mock import patch
        fake_runtime = SimpleNamespace(owner_for_job=lambda _job_id: None)
        with patch("conveyor.core.job_lanes.runner_of_job", return_value=None), \
                patch("conveyor.web.web_control.get_runtime_control", return_value=fake_runtime):
            return asyncio.run(control.cancel_job("q9"))

    def test_orphan_is_cleared_with_a_chinese_message(self):
        control, calls = self._control(True)
        ok, message = self._cancel(control)
        self.assertTrue(ok)
        self.assertIn("已标记为中断", message)
        self.assertEqual(calls, ["q9", "start_next"])  # the waiting job is started

    def test_a_failing_start_next_still_reports_the_clear(self):
        control, _ = self._control(True)

        async def broken():
            raise RuntimeError("runner gone")

        control.queue.start_next = broken
        ok, message = self._cancel(control)
        self.assertTrue(ok)
        self.assertIn("已标记为中断", message)

    def test_live_or_unknown_job_keeps_the_old_answer(self):
        control, calls = self._control(False)
        ok, message = self._cancel(control)
        self.assertFalse(ok)
        self.assertEqual(calls, ["q9"])
        self.assertIn("no live execution owner", message)


class SubmitClearsOrphansFirstTests(unittest.TestCase):
    """The submit path must clear orphans before deciding the lane is busy.

    Run 4 of the testbed restart test: the lane check short-circuited before
    dequeue, so the new job queued behind an orphan that nobody cleared.
    """

    def test_reclaim_runs_before_the_busy_check(self):
        from unittest.mock import patch
        from handlers import jobs

        order = []
        queued = SimpleNamespace(id="q2")

        class FakeQueue:
            queue_length = 0

            def reclaim_orphans(self):
                order.append("reclaim")

            @property
            def has_running_job(self):
                order.append("busy?")
                return True

            def can_start(self, _job_id):
                return False

            async def enqueue(self, **_kwargs):
                return True, "queued", queued

        class Port:
            async def reply(self, *_args, **_kwargs):
                return None

        settings = SimpleNamespace(conveyor_max_jobs_per_hour=1000, conveyor_max_pending_jobs=20)
        runner = SimpleNamespace(settings=settings)
        msg = InboundMessage(channel="web", operator_id="op-reclaim", chat_id="c", message_id=None, text="hi")
        with patch("handlers.job_queue.get_job_queue", return_value=FakeQueue()), \
                patch("conveyor.agents.agent_context.enabled", return_value=False):
            ok, _, job = asyncio.run(jobs.submit_codex_job(msg, Port(), runner, prompt="hi"))
        self.assertTrue(ok)
        self.assertIs(job, queued)
        self.assertEqual(order[:2], ["reclaim", "busy?"])


if __name__ == "__main__":
    unittest.main()
