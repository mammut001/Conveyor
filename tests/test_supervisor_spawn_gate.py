"""Tests for LauncherGate and reserve_execution."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from conveyor.agents.agent_supervisor import (
    RoleConfig,
    cancel_task,
    create_task,
    dispatch_task,
    list_executions,
)
from conveyor.agents.supervisor.runtime.executions import reserve_execution
from conveyor.agents.supervisor.runtime.spawn_gate import LauncherGate
from conveyor.agents.supervisor.runtime.store import _connect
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
        agent_supervisor_task_timeout_seconds=10,
        agent_supervisor_validation_commands=(),
        agent_supervisor_validation_timeout_seconds=15,
    )


def _git(*argv: str, cwd: Path) -> str:
    r = subprocess.run(["git", *argv], cwd=str(cwd), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {argv} failed: {r.stderr[:300]}")
    return (r.stdout or "").strip()


def _open_fd_count() -> int:
    return len(os.listdir("/dev/fd"))


class LauncherGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-gate-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_released_gate_runs_command_with_args(self) -> None:
        gate = LauncherGate.open()
        cmd = [
            sys.executable,
            "-c",
            "import sys; print('|'.join(sys.argv[1:]))",
            "alpha",
            "beta",
        ]
        wrapped = gate.wrap(cmd)
        proc = subprocess.Popen(
            wrapped,
            pass_fds=gate.pass_fds,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        gate.close_read()
        gate.release()
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), "alpha|beta")

    def test_aborted_gate_exits_125_without_running_command(self) -> None:
        marker = self.tmp / "ran"
        gate = LauncherGate.open()
        cmd = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('yes')",
            str(marker),
        ]
        wrapped = gate.wrap(cmd)
        proc = subprocess.Popen(
            wrapped,
            pass_fds=gate.pass_fds,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        gate.close_read()
        gate.abort()
        _out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 125, err)
        self.assertFalse(marker.exists())

    def test_release_abort_close_read_twice_leak_no_fd(self) -> None:
        before = _open_fd_count()
        gate1 = LauncherGate.open()
        gate1.close_read()
        gate1.close_read()
        gate1.release()
        gate1.release()
        gate1.abort()
        gate1.abort()
        self.assertEqual(_open_fd_count(), before)

        gate2 = LauncherGate.open()
        gate2.abort()
        gate2.abort()
        gate2.release()
        gate2.close_read()
        gate2.close_read()
        self.assertEqual(_open_fd_count(), before)

    def test_wrap_returns_cmd_unchanged_when_pipe_fails(self) -> None:
        cmd = [sys.executable, "-c", "print('ok')"]
        with patch("conveyor.agents.supervisor.runtime.spawn_gate.os.pipe", side_effect=OSError("EMFILE")):
            gate = LauncherGate.open()
        self.assertEqual(gate.pass_fds, ())
        self.assertEqual(gate.wrap(cmd), cmd)
        gate.close_read()
        gate.release()
        gate.abort()


class ReserveExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-reserve-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        _git("init", "-q", cwd=self.repo)
        _git("config", "user.email", "reserve@test.local", cwd=self.repo)
        _git("config", "user.name", "Reserve", cwd=self.repo)
        (self.repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git("add", "app.py", cwd=self.repo)
        _git("commit", "-qm", "initial", cwd=self.repo)
        self.head = _git("rev-parse", "HEAD", cwd=self.repo)
        self.wt = self.tmp / "wt"
        _git("worktree", "add", "--detach", str(self.wt), self.head, cwd=self.repo)
        self.settings = _make_settings(self.tmp)
        self.role = RoleConfig("implementer", "probe", None, ["read", "write"], "worktree")

    def tearDown(self) -> None:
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

    def test_reserve_inserts_spawning_row_and_sets_writer_status(self) -> None:
        task = self._new_dispatched_task("reserve-ok")
        digest, terminal = reserve_execution(
            self.settings,
            execution_id="ex-reserve-1",
            task_id=task["id"],
            role=self.role,
            executor="operator-validation",
            prompt_sha="abc123",
            owner_id="owner-1",
            owner_pid=os.getpid(),
            owner_identity="ident-1",
            started="2026-01-01T00:00:00+00:00",
            spawn_digest="dig-1",
        )
        self.assertEqual(terminal, "")
        self.assertEqual(digest, "dig-1")
        execs = list_executions(self.settings, task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]["execution_id"], "ex-reserve-1")
        self.assertEqual(execs[0]["status"], "spawning")
        conn = _connect(self.settings)
        try:
            row = conn.execute(
                "SELECT writer_status FROM supervisor_locks WHERE task_id = ?",
                (task["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["writer_status"], "spawning")

    def test_reserve_on_terminal_task_inserts_nothing(self) -> None:
        task = self._new_dispatched_task("reserve-terminal")
        cancel_task(self.settings, task["id"], reason="stop")
        _digest, terminal = reserve_execution(
            self.settings,
            execution_id="ex-reserve-2",
            task_id=task["id"],
            role=self.role,
            executor="operator-validation",
            prompt_sha="abc123",
            owner_id="owner-1",
            owner_pid=os.getpid(),
            owner_identity="ident-1",
            started="2026-01-01T00:00:00+00:00",
            spawn_digest="",
        )
        self.assertEqual(terminal, "cancelled")
        self.assertEqual(list_executions(self.settings, task_id=task["id"]), [])


if __name__ == "__main__":
    unittest.main()
