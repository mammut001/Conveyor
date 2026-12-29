"""Unit tests for startup recovery liveness decisions and open-execution scans."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CONVEYOR_AGENT_SUPERVISOR_ENABLED", "true")

from conveyor.agents.supervisor.runtime import executions as exec_mod
from conveyor.agents.supervisor.runtime import process as proc_mod
from conveyor.agents.supervisor.runtime import recovery as rec_mod
from conveyor.agents.supervisor.runtime.locks import acquire_worktree_lock, record_lock_writer_pgid
from conveyor.agents.supervisor.runtime.models import RECOVERY_LIMITATIONS
from conveyor.agents.supervisor.runtime.store import _connect, _canonical_path
from conveyor.agents.supervisor.runtime.tasks import create_task, get_task
from conveyor.core.config import Settings


def _make_settings(tmp: Path) -> Settings:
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
    )


def _same_boot_identity(tag: str = "100.1") -> str:
    boot = proc_mod._boot_id() or "linux-00000000-0000-0000-0000-000000000001"
    return f"{boot}:501:{tag}"


def _other_boot_identity() -> str:
    boot = proc_mod._boot_id()
    other = "darwin-1.1" if not boot.startswith("darwin-1.1") else "linux-00000000-0000-0000-0000-000000000009"
    return f"{other}:501:100.1"


class TestSupervisorRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-rec-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.settings = _make_settings(self.tmp)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._wt_counter = 0
        self.same_boot_id = _same_boot_identity()
        self.other_boot_id = _other_boot_identity()
        self.other_owner_id = _same_boot_identity("200.2")
        self.dead_owner_id = _same_boot_identity("300.3")
        self.other_owner_pid = os.getpid() + 1000
        self.dead_owner_pid = os.getpid() + 2000

    def _new_dispatched_task(self, name: str = "t") -> tuple[dict, str]:
        self._wt_counter += 1
        wt = self.tmp / f"wt-{self._wt_counter}-{name}"
        wt.mkdir()
        task = create_task(
            self.settings,
            goal=name,
            repo_path=str(self.repo),
            worktree_path=str(wt),
            base_sha="deadbeef",
        )
        wp = _canonical_path(str(wt))
        acquire_worktree_lock(self.settings, wp, task["id"])
        conn = _connect(self.settings)
        try:
            with conn:
                conn.execute(
                    "UPDATE supervisor_tasks SET state = 'dispatching', stage = 'dispatching' WHERE id = ?",
                    (task["id"],),
                )
        finally:
            conn.close()
        return task, wp

    def _insert_execution(
        self,
        *,
        execution_id: str,
        task_id: str,
        status: str = "running",
        pid: int | None = 4242,
        pgid: int | None = 4242,
        process_identity: str = "",
        owner_pid: int | None = None,
        owner_process_identity: str = "",
        started_at: str = "2026-01-01T00:00:00+00:00",
    ) -> None:
        conn = _connect(self.settings)
        try:
            with conn:
                conn.execute(
                    """INSERT INTO supervisor_executions
                       (execution_id, task_id, role, executor, model, prompt_sha256,
                        pid, pgid, process_identity, owner_id, owner_pid, owner_process_identity,
                        status, started_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        execution_id,
                        task_id,
                        "implementer",
                        "fake",
                        "",
                        "00",
                        pid,
                        pgid,
                        process_identity,
                        f"owner:{owner_pid or 0}",
                        owner_pid,
                        owner_process_identity,
                        status,
                        started_at,
                    ),
                )
        finally:
            conn.close()

    def _execution_row(self, execution_id: str) -> dict:
        conn = _connect(self.settings)
        try:
            row = conn.execute(
                "SELECT * FROM supervisor_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            self.assertIsNotNone(row)
            return dict(row)
        finally:
            conn.close()

    def _lock_row(self, wp: str) -> dict | None:
        conn = _connect(self.settings)
        try:
            row = conn.execute(
                "SELECT * FROM supervisor_locks WHERE worktree_path = ?",
                (wp,),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def _run_recovery(
        self,
        *,
        verify=lambda pid, ident: False,
        pgid_alive=lambda pgid: False,
        inspect_pid=lambda pid: ("dead", {}),
        owner_alive=None,
    ) -> tuple[list[dict], list[tuple]]:
        kills: list[tuple] = []

        def fake_kill(pgid, **kwargs):
            kills.append((pgid, kwargs))

        with (
            patch.object(rec_mod, "_verify_process_identity", side_effect=verify),
            patch.object(rec_mod, "_pgid_alive", side_effect=pgid_alive),
            patch.object(rec_mod, "_inspect_pid_kernel", side_effect=inspect_pid),
            patch.object(rec_mod, "kill_process_group", side_effect=fake_kill),
        ):
            result = rec_mod.recover_on_startup(self.settings, owner_alive=owner_alive)
        return result, kills

    def test_live_handle_keeps_task_without_reporting(self) -> None:
        task, wp = self._new_dispatched_task("live")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-live",
            task_id=tid,
            process_identity=self.same_boot_id,
        )
        handle = SimpleNamespace(task_id=tid, proc=None)
        rec_mod._LIVE["ex-live"] = handle
        self.addCleanup(lambda: rec_mod._LIVE.pop("ex-live", None))

        result, kills = self._run_recovery()

        self.assertEqual(result, [])
        self.assertEqual(len(kills), 0)
        self.assertEqual(get_task(self.settings, tid)["state"], "dispatching")
        self.assertIsNotNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-live")["status"], "running")

    def test_spawning_with_live_owner_is_kept_running(self) -> None:
        task, wp = self._new_dispatched_task("spawn-live")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-spawn-live",
            task_id=tid,
            status="spawning",
            owner_pid=self.other_owner_pid,
            owner_process_identity=self.other_owner_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: ident == self.other_owner_id,
        )

        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-spawn-live",
            "action": "kept_running",
        }])
        self.assertEqual(len(kills), 0)
        self.assertEqual(get_task(self.settings, tid)["state"], "dispatching")
        self.assertIsNotNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-spawn-live")["status"], "spawning")

    def test_spawning_with_dead_owner_retains_fence(self) -> None:
        task, wp = self._new_dispatched_task("spawn-dead")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-spawn-dead",
            task_id=tid,
            status="spawning",
            owner_pid=self.dead_owner_pid,
            owner_process_identity=self.dead_owner_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: False,
        )

        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-spawn-dead",
            "action": "uncertain_fence_retained",
            "limitation": "spawning_uncertain_liveness",
        }])
        self.assertEqual(len(kills), 0)
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "dispatching")
        self.assertEqual(
            t_doc["metadata"]["recovery_limitation"],
            "spawning execution cannot prove child dead; lock fence retained",
        )
        self.assertIsNotNone(self._lock_row(wp))
        ex = self._execution_row("ex-spawn-dead")
        self.assertEqual(ex["status"], "spawning")
        self.assertEqual(
            json.loads(ex["metadata_json"])["recovery_limitation"],
            "spawning_uncertain_fence_retained",
        )

    def test_owner_alive_true_keeps_running(self) -> None:
        task, wp = self._new_dispatched_task("cb-true")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-cb-true",
            task_id=tid,
            process_identity=self.same_boot_id,
        )

        result, kills = self._run_recovery(owner_alive=lambda pid, ident: True)

        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-cb-true",
            "action": "kept_running",
        }])
        self.assertEqual(len(kills), 0)
        self.assertEqual(get_task(self.settings, tid)["state"], "dispatching")
        self.assertIsNotNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-cb-true")["status"], "running")

    def test_owner_alive_none_keeps_running_with_limitation(self) -> None:
        task, wp = self._new_dispatched_task("cb-none")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-cb-none",
            task_id=tid,
            process_identity=self.same_boot_id,
        )

        result, kills = self._run_recovery(owner_alive=lambda pid, ident: None)

        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-cb-none",
            "action": "kept_running",
            "limitation": "uncertain_liveness_fence_retained",
        }])
        self.assertEqual(len(kills), 0)
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "dispatching")
        self.assertEqual(
            t_doc["metadata"]["recovery_limitation"],
            "owner_alive returned unknown (None); writer fence retained",
        )
        self.assertIsNotNone(self._lock_row(wp))
        ex = self._execution_row("ex-cb-none")
        self.assertEqual(ex["status"], "running")
        self.assertEqual(
            json.loads(ex["metadata_json"])["recovery_limitation"],
            "uncertain_liveness_fence_retained",
        )

    def test_owner_alive_false_skips_other_owner_and_kills_matching_child(self) -> None:
        task, wp = self._new_dispatched_task("cb-false")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-cb-false",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
            owner_pid=self.other_owner_pid,
            owner_process_identity=self.other_owner_id,
        )
        verify_calls: list[tuple[int, str]] = []

        def verify(pid, ident):
            verify_calls.append((pid, ident))
            return ident == self.same_boot_id

        result, kills = self._run_recovery(
            verify=verify,
            pgid_alive=lambda pgid: False,
            owner_alive=lambda pid, ident: False,
        )

        self.assertEqual(verify_calls, [(4242, self.same_boot_id)])
        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0][0], 4242)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-cb-false",
            "action": "interrupted",
            "detail": "stale_owned_child_terminated",
        }])
        self.assertEqual(get_task(self.settings, tid)["state"], "interrupted")
        self.assertIsNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-cb-false")["status"], "failed")

    def test_other_live_supervisor_keeps_running(self) -> None:
        task, wp = self._new_dispatched_task("other-sup")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-other-sup",
            task_id=tid,
            process_identity=self.same_boot_id,
            owner_pid=self.other_owner_pid,
            owner_process_identity=self.other_owner_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: ident == self.other_owner_id,
        )

        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-other-sup",
            "action": "kept_running",
        }])
        self.assertEqual(len(kills), 0)
        self.assertEqual(get_task(self.settings, tid)["state"], "dispatching")
        self.assertIsNotNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-other-sup")["status"], "running")

    def test_matching_child_killed_and_interrupted(self) -> None:
        task, wp = self._new_dispatched_task("match-killed")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-match-killed",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
        )
        pg_checks = iter([True, False])

        result, kills = self._run_recovery(
            verify=lambda pid, ident: True,
            pgid_alive=lambda pgid: next(pg_checks),
        )

        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0][0], 4242)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-match-killed",
            "action": "interrupted",
            "detail": "stale_owned_child_terminated",
        }])
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "interrupted")
        self.assertEqual(t_doc["error"], "supervisor restarted; stale owned child process terminated")
        self.assertIsNone(self._lock_row(wp))
        ex = self._execution_row("ex-match-killed")
        self.assertEqual(ex["status"], "failed")
        self.assertEqual(ex["error"], "stale owned child terminated during startup recovery")
        ex_meta = json.loads(ex["metadata_json"])
        self.assertEqual(ex_meta["recovery_action"], "stale_child_terminated")
        self.assertEqual(ex_meta["limitations"], list(RECOVERY_LIMITATIONS))

    def test_matching_child_survives_kill_retains_fence(self) -> None:
        task, wp = self._new_dispatched_task("match-survives")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-match-survives",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: True,
            pgid_alive=lambda pgid: True,
        )

        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0][0], 4242)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-match-survives",
            "action": "uncertain_fence_retained",
            "limitation": "pgid_survived_kill",
        }])
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "dispatching")
        self.assertEqual(
            t_doc["metadata"]["recovery_limitation"],
            "stale child pgid 4242 survived kill; writer fence retained",
        )
        self.assertIsNotNone(self._lock_row(wp))
        ex = self._execution_row("ex-match-survives")
        self.assertEqual(ex["status"], "running")
        self.assertEqual(
            json.loads(ex["metadata_json"])["recovery_limitation"],
            "pgid_survived_kill_fence_retained",
        )

    def test_previous_boot_interrupts_without_kill(self) -> None:
        task, wp = self._new_dispatched_task("prev-boot")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-prev-boot",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.other_boot_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: False,
            pgid_alive=lambda pgid: True,
            inspect_pid=lambda pid: ("alive", {}),
        )

        self.assertEqual(len(kills), 0)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-prev-boot",
            "action": "interrupted",
            "detail": "previous_boot",
        }])
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "interrupted")
        self.assertEqual(t_doc["error"], "process restarted; executor process proven gone (previous_boot)")
        self.assertIsNone(self._lock_row(wp))
        ex = self._execution_row("ex-prev-boot")
        self.assertEqual(ex["status"], "failed")
        self.assertEqual(ex["error"], "executor process ended before result was recorded (previous_boot)")

    def test_reused_pid_interrupts_without_kill(self) -> None:
        task, wp = self._new_dispatched_task("reused")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-reused",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: False,
            pgid_alive=lambda pgid: True,
            inspect_pid=lambda pid: ("alive", {}),
        )

        self.assertEqual(len(kills), 0)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-reused",
            "action": "interrupted",
            "detail": "stale_pid_reused_unrelated_untouched",
        }])
        self.assertEqual(get_task(self.settings, tid)["state"], "interrupted")
        self.assertIsNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-reused")["status"], "failed")

    def test_process_gone_interrupts_without_kill(self) -> None:
        task, wp = self._new_dispatched_task("gone")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-gone",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: False,
            pgid_alive=lambda pgid: False,
            inspect_pid=lambda pid: ("dead", {}),
        )

        self.assertEqual(len(kills), 0)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-gone",
            "action": "interrupted",
            "detail": "process_gone",
        }])
        self.assertEqual(get_task(self.settings, tid)["state"], "interrupted")
        self.assertIsNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-gone")["status"], "failed")

    def test_orphan_descendants_killed_and_interrupted(self) -> None:
        task, wp = self._new_dispatched_task("orphan-killed")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-orphan-killed",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
        )
        pg_checks = iter([True, False])

        result, kills = self._run_recovery(
            verify=lambda pid, ident: False,
            pgid_alive=lambda pgid: next(pg_checks),
            inspect_pid=lambda pid: ("dead", {}),
        )

        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0][0], 4242)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-orphan-killed",
            "action": "interrupted",
            "detail": "orphan_descendants_terminated",
        }])
        self.assertEqual(get_task(self.settings, tid)["state"], "interrupted")
        self.assertIsNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-orphan-killed")["status"], "failed")

    def test_orphan_descendants_survive_retains_fence(self) -> None:
        task, wp = self._new_dispatched_task("orphan-survives")
        tid = task["id"]
        record_lock_writer_pgid(self.settings, tid, 4242)
        self._insert_execution(
            execution_id="ex-orphan-survives",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: False,
            pgid_alive=lambda pgid: True,
            inspect_pid=lambda pid: ("zombie", {}),
        )

        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0][0], 4242)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-orphan-survives",
            "action": "uncertain_fence_retained",
            "limitation": "orphan_descendants_survived",
        }])
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "dispatching")
        self.assertEqual(
            t_doc["metadata"]["recovery_limitation"],
            "cannot prove writer dead (orphan_descendants_survived); lock fence retained",
        )
        self.assertIsNotNone(self._lock_row(wp))
        ex = self._execution_row("ex-orphan-survives")
        self.assertEqual(ex["status"], "running")
        self.assertEqual(
            json.loads(ex["metadata_json"])["recovery_limitation"],
            "orphan_descendants_survived",
        )

    def test_no_identity_pid_and_group_gone_interrupts(self) -> None:
        task, wp = self._new_dispatched_task("no-id-gone")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-no-id-gone",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity="",
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: None,
            pgid_alive=lambda pgid: False,
            inspect_pid=lambda pid: ("dead", {}),
        )

        self.assertEqual(len(kills), 0)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-no-id-gone",
            "action": "interrupted",
            "detail": "unidentified_pid_gone",
        }])
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "interrupted")
        self.assertEqual(t_doc["error"], "process restarted; executor pid/pgid gone")
        self.assertIsNone(self._lock_row(wp))
        ex = self._execution_row("ex-no-id-gone")
        self.assertEqual(ex["status"], "failed")
        self.assertEqual(ex["error"], "executor process gone at recovery (no live pid/pgid)")

    def test_no_identity_group_alive_retains_fence(self) -> None:
        task, wp = self._new_dispatched_task("no-id-alive")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-no-id-alive",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity="",
        )

        result, kills = self._run_recovery(
            verify=lambda pid, ident: None,
            pgid_alive=lambda pgid: True,
            inspect_pid=lambda pid: ("dead", {}),
        )

        self.assertEqual(len(kills), 0)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-no-id-alive",
            "action": "kept_running",
            "limitation": "unknown_process_liveness_fence_retained",
        }])
        t_doc = get_task(self.settings, tid)
        self.assertEqual(t_doc["state"], "dispatching")
        self.assertIn("unknown/unverifiable", t_doc["metadata"]["recovery_limitation"])
        self.assertIsNotNone(self._lock_row(wp))
        ex = self._execution_row("ex-no-id-alive")
        self.assertEqual(ex["status"], "running")
        self.assertEqual(
            json.loads(ex["metadata_json"])["recovery_limitation"],
            "unknown_process_liveness_fence_retained",
        )

    def test_recovers_running_row_older_than_500_finished_rows(self) -> None:
        task, wp = self._new_dispatched_task("old-running")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-old-running",
            task_id=tid,
            pid=4242,
            pgid=4242,
            process_identity=self.same_boot_id,
            started_at="2025-01-01T00:00:00+00:00",
        )
        conn = _connect(self.settings)
        try:
            with conn:
                conn.executemany(
                    """INSERT INTO supervisor_executions
                       (execution_id, task_id, role, executor, model, prompt_sha256,
                        pid, pgid, process_identity, owner_id, status, started_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?, 'succeeded', ?)""",
                    [
                        (
                            f"ex-done-{i}",
                            "other-task",
                            "implementer",
                            "fake",
                            "",
                            "00",
                            None,
                            None,
                            "",
                            "owner:0",
                            f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
                        )
                        for i in range(505)
                    ],
                )
        finally:
            conn.close()

        result, kills = self._run_recovery(
            verify=lambda pid, ident: False,
            pgid_alive=lambda pgid: False,
            inspect_pid=lambda pid: ("dead", {}),
        )

        self.assertEqual(len(kills), 0)
        self.assertEqual(result, [{
            "task_id": tid,
            "execution_id": "ex-old-running",
            "action": "interrupted",
            "detail": "process_gone",
        }])
        self.assertEqual(get_task(self.settings, tid)["state"], "interrupted")
        self.assertIsNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-old-running")["status"], "failed")

    def test_cancel_task_signals_running_row_older_than_100_newer_rows(self) -> None:
        task, wp = self._new_dispatched_task("cancel-old")
        tid = task["id"]
        self._insert_execution(
            execution_id="ex-cancel-old",
            task_id=tid,
            pid=5151,
            pgid=5151,
            process_identity=self.same_boot_id,
            started_at="2025-01-01T00:00:00+00:00",
        )
        conn = _connect(self.settings)
        try:
            with conn:
                conn.executemany(
                    """INSERT INTO supervisor_executions
                       (execution_id, task_id, role, executor, model, prompt_sha256,
                        pid, pgid, process_identity, owner_id, status, started_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?, 'succeeded', ?)""",
                    [
                        (
                            f"ex-newer-{i}",
                            tid,
                            "implementer",
                            "fake",
                            "",
                            "00",
                            None,
                            None,
                            "",
                            "owner:0",
                            f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
                        )
                        for i in range(105)
                    ],
                )
        finally:
            conn.close()

        kills: list[int] = []
        with (
            patch.object(exec_mod, "_verify_process_identity", return_value=True),
            patch.object(exec_mod, "_pgid_alive", return_value=False),
            patch.object(exec_mod, "kill_process_group", side_effect=lambda pgid, **kw: kills.append(pgid)),
        ):
            out = rec_mod.cancel_task(self.settings, tid, reason="operator cancel")

        self.assertEqual(kills, [5151])
        self.assertEqual(out["state"], "cancelled")
        self.assertIsNone(self._lock_row(wp))
        self.assertEqual(self._execution_row("ex-cancel-old")["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
