"""Regression tests for transient and sustained SQLite errors in _spawn_cli."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from conveyor.agents import agent_supervisor as ags
from conveyor.agents.agent_supervisor import (
    RoleConfig,
    create_task,
    dispatch_task,
    list_executions,
    release_worktree_lock,
)
from conveyor.agents.supervisor.runtime import spawn as spawn_mod
from conveyor.core.config import Settings


def _make_settings(tmp: Path, *, timeout_seconds: int = 10) -> Settings:
    return Settings(
        telegram_bot_token="",
        telegram_allowed_user_id=0,
        codex_workspace_root=tmp,
        codex_bin="codex",
        codex_task_root=tmp,
        codex_model=None,
        codex_timeout_seconds=60,
        telegram_progress_seconds=3,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=tmp / "memory",
        user_timezone="UTC",
        agent_supervisor_enabled=True,
        agent_supervisor_task_timeout_seconds=timeout_seconds,
        agent_supervisor_validation_commands=(),
        agent_supervisor_validation_timeout_seconds=15,
    )


def _git(*argv: str, cwd: Path) -> str:
    r = subprocess.run(["git", *argv], cwd=str(cwd), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {argv} failed: {r.stderr[:300]}")
    return (r.stdout or "").strip()


def _make_repo_and_worktree(tmp: Path) -> tuple[Path, Path, str]:
    repo = tmp / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "poll-db-err@test.local", cwd=repo)
    _git("config", "user.name", "PollDbErr", cwd=repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git("add", "app.py", cwd=repo)
    _git("commit", "-qm", "initial", cwd=repo)
    head = _git("rev-parse", "HEAD", cwd=repo)
    wt = tmp / "wt"
    _git("worktree", "add", "--detach", str(wt), head, cwd=repo)
    return repo, wt, head


class SupervisorPollDbErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-poll-db-"))
        self.repo, self.wt, self.head = _make_repo_and_worktree(self.tmp)
        self.settings = _make_settings(self.tmp)
        ags._LIVE.clear()

    def tearDown(self) -> None:
        ags._LIVE.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _new_dispatched_task(self, goal: str) -> dict:
        task = create_task(
            self.settings,
            goal=goal,
            repo_path=str(self.repo),
            worktree_path=str(self.wt),
            base_sha=self.head,
        )
        dispatch_task(self.settings, task["id"], worktree_path=str(self.wt))
        return task

    def _run_spawn(self, task_id: str, script: str, *, timeout_seconds: int = 10):
        return asyncio.run(
            ags._spawn_cli(
                self.settings,
                role=RoleConfig("implementer", "probe", None, ["read", "write"], "worktree"),
                prompt="probe",
                worktree_path=str(self.wt),
                timeout_seconds=timeout_seconds,
                argv_builder=lambda _r: [sys.executable, "-c", script],
                executors="operator-validation",
                parser=lambda out: (out.strip(), {"is_error": False}),
                task_id=task_id,
            )
        )

    def test_single_poll_error_does_not_fail_run_or_hold_lock(self) -> None:
        task = self._new_dispatched_task("transient-poll-err")
        real_task_cancelled = spawn_mod.task_cancelled
        calls = {"n": 0, "raised": False}

        def flaky_task_cancelled(settings, task_id: str) -> bool:
            calls["n"] += 1
            # Calls 1-3 are pre-poll; call 4 is the first iteration inside the poll loop.
            if calls["n"] == 4:
                calls["raised"] = True
                raise sqlite3.OperationalError("database is locked")
            return real_task_cancelled(settings, task_id)

        with patch.object(spawn_mod, "task_cancelled", side_effect=flaky_task_cancelled):
            res = self._run_spawn(task["id"], "import time; time.sleep(0.25); print('ok')")

        self.assertTrue(calls["raised"], f"expected raise on poll call #4, saw {calls['n']} calls")
        self.assertTrue(res.success, res.error)
        self.assertFalse(res.cancelled)
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "finished")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_sustained_poll_errors_past_grace_fail_run_and_release_lock(self) -> None:
        task = self._new_dispatched_task("sustained-poll-err")
        real_task_cancelled = spawn_mod.task_cancelled
        calls = {"n": 0, "errors": 0}

        def broken_task_cancelled(settings, task_id: str) -> bool:
            calls["n"] += 1
            if calls["n"] >= 4:
                calls["errors"] += 1
                raise sqlite3.OperationalError("database is locked")
            return real_task_cancelled(settings, task_id)

        with (
            patch.object(spawn_mod, "_TASK_STATE_READ_GRACE_SECONDS", 0.25),
            patch.object(spawn_mod, "task_cancelled", side_effect=broken_task_cancelled),
        ):
            res = self._run_spawn(
                task["id"],
                "import time; time.sleep(10)",
                timeout_seconds=10,
            )

        self.assertGreaterEqual(calls["errors"], 2)
        self.assertFalse(res.success)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.evidence.get("meta", {}).get("error_kind"), "runtime_error")
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "failed")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_single_error_before_reservation_does_not_stop_run_or_leak_live(self) -> None:
        task = self._new_dispatched_task("pre-reserve-err")
        real_task_cancelled = spawn_mod.task_cancelled
        calls = {"n": 0, "raised": False}

        def flaky_pre_reserve(settings, task_id: str) -> bool:
            calls["n"] += 1
            # Call 2 runs after _LIVE[execution_id] = handle and just before BEGIN IMMEDIATE.
            if calls["n"] == 2:
                calls["raised"] = True
                raise sqlite3.OperationalError("database is locked")
            return real_task_cancelled(settings, task_id)

        with patch.object(spawn_mod, "task_cancelled", side_effect=flaky_pre_reserve):
            res = self._run_spawn(task["id"], "print('ok')")

        self.assertTrue(calls["raised"])
        self.assertTrue(res.success, res.error)
        self.assertEqual(ags._LIVE, {})
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "finished")
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_single_sqlite_error_on_final_update_execution_retries_to_finished(self) -> None:
        task = self._new_dispatched_task("final-update-err")
        real_update_execution = spawn_mod._update_execution
        calls = {"n": 0}

        def flaky_update_execution(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_update_execution(*args, **kwargs)

        with patch.object(spawn_mod, "_update_execution", side_effect=flaky_update_execution):
            res = self._run_spawn(task["id"], "print('ok')")

        self.assertGreaterEqual(calls["n"], 2)
        self.assertTrue(res.success, res.error)
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "finished")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_sqlite_error_on_sticky_cancel_reread_does_not_fail_run(self) -> None:
        task = self._new_dispatched_task("sticky-reread-err")

        with patch.object(
            spawn_mod,
            "_execution_row",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            res = self._run_spawn(task["id"], "print('ok')")

        self.assertTrue(res.success, res.error)
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "finished")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_single_sqlite_error_on_spawn_oserror_retries_to_failed(self) -> None:
        task = self._new_dispatched_task("spawn-oserror-db-err")
        real_update_execution = spawn_mod._update_execution
        calls = {"n": 0}

        def flaky_update_execution(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_update_execution(*args, **kwargs)

        with (
            patch.object(
                spawn_mod.asyncio,
                "create_subprocess_exec",
                side_effect=OSError("exec failed"),
            ),
            patch.object(spawn_mod, "_update_execution", side_effect=flaky_update_execution),
        ):
            res = self._run_spawn(task["id"], "print('ok')")

        self.assertGreaterEqual(calls["n"], 2)
        self.assertFalse(res.success)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.evidence.get("meta", {}).get("error_kind"), "executor_unavailable")
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "failed")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_single_sqlite_error_on_startup_timeout_retries_to_timeout(self) -> None:
        task = self._new_dispatched_task("startup-timeout-db-err")
        real_update_execution = spawn_mod._update_execution
        calls = {"n": 0}

        def flaky_update_execution(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_update_execution(*args, **kwargs)

        with (
            patch.object(
                spawn_mod.asyncio,
                "create_subprocess_exec",
                side_effect=asyncio.TimeoutError(),
            ),
            patch.object(spawn_mod, "_update_execution", side_effect=flaky_update_execution),
        ):
            res = self._run_spawn(task["id"], "print('ok')")

        self.assertGreaterEqual(calls["n"], 2)
        self.assertFalse(res.success)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.evidence.get("meta", {}).get("error_kind"), "executor_timeout")
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "timeout")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_release_gate_runtime_error_closes_row_and_releases_lock(self) -> None:
        task = self._new_dispatched_task("release-gate-runtime-err")
        with patch.object(
            spawn_mod,
            "_release_launcher_gate",
            side_effect=RuntimeError("gate boom"),
        ):
            with self.assertRaisesRegex(RuntimeError, "gate boom"):
                self._run_spawn(task["id"], "print('ok')")

        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "failed")
        self.assertIn("unexpected spawn error: RuntimeError: gate boom", execs[0]["error"])
        meta = json.loads(execs[0]["metadata_json"] or "{}")
        self.assertEqual(meta.get("error_kind"), "runtime_error")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_create_subprocess_runtime_error_closes_row_and_releases_lock(self) -> None:
        task = self._new_dispatched_task("create-proc-runtime-err")
        with patch.object(
            spawn_mod.asyncio,
            "create_subprocess_exec",
            side_effect=RuntimeError("exec boom"),
        ):
            with self.assertRaisesRegex(RuntimeError, "exec boom"):
                self._run_spawn(task["id"], "print('ok')")

        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "failed")
        self.assertIn("unexpected spawn error: RuntimeError: exec boom", execs[0]["error"])
        meta = json.loads(execs[0]["metadata_json"] or "{}")
        self.assertEqual(meta.get("error_kind"), "runtime_error")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))

    def test_startup_timeout_records_timeout_error_kind(self) -> None:
        task = self._new_dispatched_task("startup-timeout-row")
        with patch.object(
            spawn_mod.asyncio,
            "create_subprocess_exec",
            side_effect=asyncio.TimeoutError(),
        ):
            res = self._run_spawn(task["id"], "print('ok')")

        self.assertFalse(res.success)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.evidence.get("meta", {}).get("error_kind"), "executor_timeout")
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["status"], "timeout")
        meta = json.loads(execs[0]["metadata_json"] or "{}")
        self.assertEqual(meta.get("error_kind"), "executor_timeout")
        self.assertEqual(ags._LIVE, {})
        self.assertTrue(release_worktree_lock(self.settings, str(self.wt), task["id"]))


if __name__ == "__main__":
    unittest.main()
