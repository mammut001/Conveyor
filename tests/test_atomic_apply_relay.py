"""Fault-injection regression tests for Apply and cross-channel tool approvals."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from conveyor.channels import approval_relay
from channel.types import InboundMessage
from handlers.tools.confirm import clear_all_pending, create_pending, get_pending
from handlers.tools.runner import execute_confirmed
from conveyor.core.refinement_store import RefinementStore, stable_session_id
from runner.operators.jobs import apply_job
from runner.types import Job, JobMode
from runner.worktree import _copy_validated_untracked_files, _create_worktree, _git, _job_worktree_path, _remove_worktree, _validate_reuse_worktree


class Runner:
    _git = _git
    _job_worktree_path = _job_worktree_path
    _create_worktree = _create_worktree
    _validate_reuse_worktree = _validate_reuse_worktree
    _remove_worktree = _remove_worktree
    _copy_validated_untracked_files = _copy_validated_untracked_files
    apply_job = apply_job

    def __init__(self, settings):
        self.settings = settings
        self.current_job = self.last_job = None


class Port:
    def __init__(self):
        self.replies = []

    async def reply(self, _msg, text):
        self.replies.append(text)
        return "reply-id"


class AtomicApplyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Conveyor Test"], cwd=self.repo, check=True)
        (self.repo / "README.md").write_text("base\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=self.repo, check=True, capture_output=True)
        self.settings = SimpleNamespace(
            codex_workspace_root=self.repo.resolve(),
            codex_task_root=(root / "tasks").resolve(),
            codex_memory_root=(root / "memory").resolve(),
            conveyor_max_worktrees_bytes=1024 * 1024 * 1024,
            conveyor_apply_allow_high_risk=False,
            conveyor_apply_max_untracked_bytes=1024 * 1024,
            user_timezone="UTC",
        )
        (self.settings.codex_task_root / "worktrees").mkdir(parents=True, exist_ok=True)
        self.runner = Runner(self.settings)
        self.store = RefinementStore(self.settings)
        self.session = stable_session_id("web", "test", "operator")
        job = Job("runtime-atomic", JobMode.FIX, "update", "danger-full-access")
        job.refinement_session_id = self.session
        job.refinement_channel = "web"
        job.refinement_operator_id = "operator"
        job.refinement_source_chat_id = "test"
        self.worktree = asyncio.run(self.runner._create_worktree(job))
        self.assertIsNotNone(self.store.active(self.session))

    def tearDown(self):
        subprocess.run(["git", "worktree", "prune"], cwd=self.repo, check=False, capture_output=True)

    def _write_patch(self):
        (self.worktree / "README.md").write_text("changed\n")
        (self.worktree / "docs").mkdir(exist_ok=True)
        (self.worktree / "docs" / "NEW.txt").write_text("new file\n")

    def _assert_rolled_back(self):
        self.assertEqual((self.repo / "README.md").read_text(), "base\n")
        self.assertFalse((self.repo / "docs" / "NEW.txt").exists())
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo).strip(), b"")
        self.assertIsNotNone(self.store.active(self.session))

    def test_tracked_patch_reversed_after_untracked_copy_failure(self):
        self._write_patch()
        with patch.object(Runner, "_copy_validated_untracked_files", side_effect=OSError("disk full")):
            result = asyncio.run(self.runner.apply_job("q1", self.worktree))
        self.assertIn("Rollback", result)
        self._assert_rolled_back()

    def test_partial_copy_cleaned_even_if_copy2_writes_then_errors(self):
        self._write_patch()
        def partial_copy(_source, target):
            target.write(b"partial")
            raise OSError("simulated disk full")
        with patch("runner.worktree.shutil.copyfileobj", side_effect=partial_copy):
            result = asyncio.run(self.runner.apply_job("q2", self.worktree))
        self.assertIn("Rollback", result)
        self._assert_rolled_back()

    def test_exclusive_create_never_overwrites_racing_target(self):
        self._write_patch()
        # A real competing process installs the target immediately before "xb".
        target = self.repo / "docs" / "NEW.txt"
        target.parent.mkdir(exist_ok=True)
        original_open = Path.open

        def racing_open(path, mode="r", *args, **kwargs):
            if path.resolve() == target.resolve() and mode == "xb":
                subprocess.run(
                    [
                        sys.executable, "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(b'user file created during apply')",
                        str(target),
                    ],
                    check=True,
                    capture_output=True,
                )
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=racing_open):
            result = asyncio.run(self.runner.apply_job("q-race", self.worktree))
        self.assertIn("Apply failed", result)
        self.assertEqual(target.read_bytes(), b"user file created during apply")
        self.assertEqual((self.repo / "README.md").read_text(), "base\n")
        self.assertIsNotNone(self.store.active(self.session))

    def test_finalization_failure_rolls_back_both_file_types(self):
        self._write_patch()
        from conveyor.core.refinement_store import RefinementMutation

        original_close = RefinementMutation.close

        def deny_sqlite_commit(mutation, *, state, reason):
            def authorizer(action, arg1, _arg2, _database, _trigger):
                if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            mutation.conn.set_authorizer(authorizer)
            return original_close(mutation, state=state, reason=reason)

        with patch.object(RefinementMutation, "close", deny_sqlite_commit):
            result = asyncio.run(self.runner.apply_job("q-finalize", self.worktree))
        self.assertIn("Rollback", result)
        self._assert_rolled_back()

    def test_cancelled_apply_compensates_and_propagates(self):
        self._write_patch()
        with patch.object(Runner, "_copy_validated_untracked_files", side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(self.runner.apply_job("q-cancelled", self.worktree))
        self._assert_rolled_back()

    def test_failed_reverse_patch_reports_manual_review(self):
        self._write_patch()
        # Force the copier to fail; then intercept only git apply --reverse.
        original_exec = asyncio.create_subprocess_exec
        async def intercept(*args, **kwargs):
            if args[:2] == ("git", "apply") and "--reverse" in args:
                raise OSError("simulated rollback failure")
            return await original_exec(*args, **kwargs)
        with (
            patch.object(Runner, "_copy_validated_untracked_files", side_effect=OSError("disk full")),
            patch("runner.operators.jobs.asyncio.create_subprocess_exec", side_effect=intercept),
        ):
            result = asyncio.run(self.runner.apply_job("q-reverse", self.worktree))
        self.assertIn("manual review", result)
        self.assertIsNotNone(self.store.active(self.session))

    def test_untracked_path_symlink_parent_blocked(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "note.txt").write_text("note")
        (self.worktree / "docs").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "outside worktree"):
            asyncio.run(self.runner._copy_validated_untracked_files(self.worktree, ["docs/note.txt"]))
        self.assertEqual((outside / "note.txt").read_text(), "note")


class RelayFailClosedTests(unittest.TestCase):
    def setUp(self):
        # No global feature flags (egress, draft cards, isolation, etc.) can
        # redirect this relay-only test into unrelated background services.
        isolated_env = patch.dict(os.environ, {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "CONVEYOR_EGRESS_PROXY": "0",
            "CONVEYOR_DRAFT_CARDS": "0",
            "CONVEYOR_ENV_ISOLATION": "0",
        }, clear=True)
        isolated_env.start()
        self.addCleanup(isolated_env.stop)
        clear_all_pending()
        if approval_relay._notify_executor is not None:
            approval_relay._notify_executor.shutdown(wait=True)
            approval_relay._notify_executor = None
        if sys.version_info >= (3, 10):
            self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        else:
            self.temp = tempfile.TemporaryDirectory()

        def _cleanup_temp():
            try:
                self.temp.cleanup()
            except OSError:
                pass

        self.addCleanup(_cleanup_temp)
        root = Path(self.temp.name)
        self.settings = SimpleNamespace(
            approval_relay_enabled=True, approval_inbox_enabled=True,
            approval_relay_db=root / "relay.db", codex_memory_root=root / "memory",
            codex_task_root=root / "tasks",
        )
        self.msg = InboundMessage(channel="telegram", operator_id="op", chat_id="chat",
                                  message_id=None, text="确认")
        self.port = Port()

    def tearDown(self):
        clear_all_pending()
        if approval_relay._notify_executor is not None:
            approval_relay._notify_executor.shutdown(wait=True)
            approval_relay._notify_executor = None
        # Checkpoint and close the SQLite handle before TemporaryDirectory
        # cleanup; tests may have used WAL mode on Windows as well as Linux.
        if self.settings.approval_relay_db.is_file():
            conn = sqlite3.connect(self.settings.approval_relay_db, timeout=1)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()

    def test_missing_published_row_refuses_execution_and_preserves_action(self):
        pending = create_pending("notes.add", "hello", "op", "chat", "telegram")
        with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock) as execute:
            asyncio.run(execute_confirmed(self.msg, self.port, self.settings, pending.token))
            execute.assert_not_awaited()
        self.assertIsNotNone(get_pending(pending.token))
        self.assertIn("不可验证", self.port.replies[-1])

    def test_database_io_failure_refuses_execution_and_can_retry(self):
        pending = create_pending("notes.add", "hello", "op", "chat", "telegram")
        self.assertTrue(approval_relay.publish(self.settings, pending, summary="note"))
        with patch("conveyor.channels.approval_relay._connect", side_effect=OSError("database unavailable")):
            with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock) as execute:
                asyncio.run(execute_confirmed(self.msg, self.port, self.settings, pending.token))
                execute.assert_not_awaited()
        self.assertIsNotNone(get_pending(pending.token))
        with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock, return_value="ok") as execute:
            asyncio.run(execute_confirmed(self.msg, self.port, self.settings, pending.token))
            execute.assert_awaited_once()
        self.assertIsNone(get_pending(pending.token))

    def test_unopenable_sqlite_path_refuses_execution(self):
        pending = create_pending("notes.add", "hello", "op", "chat", "telegram")
        self.settings.approval_relay_db.mkdir()
        with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock) as execute:
            asyncio.run(execute_confirmed(self.msg, self.port, self.settings, pending.token))
            execute.assert_not_awaited()
        self.assertIsNotNone(get_pending(pending.token))
        self.assertIn("不可验证", self.port.replies[-1])

    def test_duplicate_confirmation_runs_dangerous_tool_at_most_once(self):
        pending = create_pending("notes.add", "hello", "op", "chat", "telegram")
        self.assertTrue(approval_relay.publish(self.settings, pending, summary="note"))
        self.assertEqual(
            approval_relay.decide(
                self.settings, pending.token, True, via="telegram", decided_by="op"
            ),
            "won",
        )
        with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock, return_value="ok") as execute:
            asyncio.run(execute_confirmed(self.msg, self.port, self.settings, pending.token))
            asyncio.run(execute_confirmed(self.msg, self.port, self.settings, pending.token))
            execute.assert_awaited_once()
        self.assertIsNone(get_pending(pending.token))
        self.assertEqual(approval_relay.get_relay_row(self.settings, pending.token)["status"], "done")

    def test_expired_relay_row_refuses_even_if_local_action_pending(self):
        pending = create_pending("notes.add", "hello", "op", "chat", "telegram")
        self.assertTrue(approval_relay.publish(self.settings, pending, summary="note"))
        conn = approval_relay._connect(self.settings)
        try:
            with conn:
                conn.execute("UPDATE relay_approvals SET expires_at=0 WHERE token=?", (pending.token,))
        finally:
            conn.close()
        with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock) as execute:
            asyncio.run(execute_confirmed(self.msg, self.port, self.settings, pending.token))
            execute.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
