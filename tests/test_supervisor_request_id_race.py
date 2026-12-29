"""tests/test_supervisor_request_id_race.py — Deterministic concurrency tests for
create_scoped_task request_id idempotency and conflict detection.
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from conveyor.agents import agent_supervisor as ags
from conveyor.agents.supervisor_service import (
    SupervisorServiceError,
    create_managed_worktree,
    create_scoped_task,
    register_repository,
)
from tests.test_supervisor_discussion_snapshot import _init_git_repo, _make_settings


class SupervisorRequestIdRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()
        self.settings = _make_settings(self.root)
        self.repo_dir = self.root / "repo"
        _init_git_repo(self.repo_dir)
        self.repo, _ = register_repository(self.settings, path=str(self.repo_dir))
        self.wt = create_managed_worktree(self.settings, self.repo["id"], branch="feat/req-id-race")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _run_concurrent_submits(
        self,
        bodies: list[dict[str, Any]],
    ) -> tuple[list[tuple[dict[str, Any], bool]], list[BaseException]]:
        barrier = threading.Barrier(len(bodies), timeout=2)
        real_create_task = ags.create_task
        lock = threading.Lock()
        results: list[tuple[dict[str, Any], bool]] = []
        errors: list[BaseException] = []

        def wrapped_create_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return real_create_task(*args, **kwargs)

        def worker(body: dict[str, Any]) -> None:
            try:
                res = create_scoped_task(self.settings, body)
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            else:
                with lock:
                    results.append(res)

        with patch.object(ags, "create_task", side_effect=wrapped_create_task):
            threads = [threading.Thread(target=worker, args=(body,)) for body in bodies]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)
                self.assertFalse(thread.is_alive(), "worker thread did not finish")

        return results, errors

    def test_concurrent_identical_request_id_creates_single_task(self) -> None:
        body = {
            "repo_id": self.repo["id"],
            "worktree_id": self.wt["id"],
            "goal": "Implement idempotent task creation",
            "request_id": "req-race-identical-001",
        }
        results, errors = self._run_concurrent_submits([dict(body), dict(body)])

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)

        tasks = ags.list_tasks(self.settings, limit=20)
        self.assertEqual(len(tasks), 1)
        task_id = tasks[0]["id"]
        self.assertEqual([task["id"] for task, _ in results], [task_id, task_id])
        self.assertEqual(sum(1 for _, created in results if created), 1)

    def test_concurrent_conflicting_request_id_creates_single_task_and_raises_conflict(self) -> None:
        base = {
            "repo_id": self.repo["id"],
            "worktree_id": self.wt["id"],
            "request_id": "req-race-conflict-001",
        }
        results, errors = self._run_concurrent_submits([
            {**base, "goal": "First goal payload"},
            {**base, "goal": "Second conflicting goal payload"},
        ])

        tasks = ags.list_tasks(self.settings, limit=20)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SupervisorServiceError)
        self.assertEqual(errors[0].code, "request_id_conflict")
        self.assertTrue(results[0][1])
        self.assertEqual(results[0][0]["id"], tasks[0]["id"])


if __name__ == "__main__":
    unittest.main()
