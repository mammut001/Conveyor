"""Regression: hourly GC must never delete supervisor-managed worktrees.

clean_old_worktrees treats every non-day- entry under <task_root>/worktrees
as legacy. worktrees/supervisor holds all supervisor goal worktrees, so it
must be skipped (see PROTECTED_WORKTREE_DIRS in runner/operators/maintain.py).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from conveyor.core.config import Settings  # noqa: E402
from conveyor.core.refinement_store import RefinementStore  # noqa: E402
from runner import CodexRunner  # noqa: E402
from runner.operators import maintain  # noqa: E402


def _age(path: Path, hours: float = 48) -> Path:
    ts = time.time() - hours * 3600
    os.utime(path, (ts, ts))
    return path


def _write_job(settings: Settings, job_id: str, *, state: str, worktree_path: Path | None = None) -> Path:
    log_dir = settings.codex_task_root / "logs" / job_id
    log_dir.mkdir(parents=True, exist_ok=True)
    meta = {"id": job_id, "mode": "run", "state": state}
    if worktree_path is not None:
        meta["worktree_path"] = str(worktree_path)
    (log_dir / "job.json").write_text(json.dumps(meta), encoding="utf-8")
    return log_dir


def _settings(tmp: Path) -> Settings:
    return Settings(
        telegram_bot_token="fake",
        telegram_allowed_user_id=0,
        codex_workspace_root=tmp / "ws",
        codex_bin="codex",
        codex_task_root=tmp / "task",
        codex_model=None,
        codex_timeout_seconds=60,
        telegram_progress_seconds=20,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=tmp / "memory",
        user_timezone="UTC",
    )


class MaintainWorktreeProtectionTests(unittest.TestCase):
    def _runner(self, settings: Settings, today: date = date(2026, 6, 4)) -> tuple[CodexRunner, list[Path]]:
        runner = CodexRunner(settings)
        runner._user_today = lambda _day=None: today  # type: ignore[method-assign]
        removed: list[Path] = []

        async def _fake_remove(path: Path) -> None:
            removed.append(path)
            shutil.rmtree(path, ignore_errors=True)

        runner._remove_worktree = _fake_remove  # type: ignore[method-assign]
        return runner, removed

    def test_supervisor_dir_is_kept_and_only_expected_entries_removed(self) -> None:
        today = date(2026, 6, 4)
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            settings = _settings(tmp)
            wt_root = settings.codex_task_root / "worktrees"
            wt_root.mkdir(parents=True)

            today_dir = wt_root / f"day-{today.isoformat()}"
            today_dir.mkdir()
            # keep_days=7 keeps today + 7 prior days; the 8th prior day is outside the window.
            for back in range(1, 9):
                (wt_root / f"day-{(today - timedelta(days=back)).isoformat()}").mkdir()
            old_day = wt_root / f"day-{(today - timedelta(days=8)).isoformat()}"  # no MEMORY.md
            supervisor_goal = wt_root / "supervisor" / "sup-abc"
            supervisor_goal.mkdir(parents=True)
            (supervisor_goal / "unmerged.txt").write_text("goal work\n", encoding="utf-8")
            legacy = wt_root / "some-legacy-dir"
            legacy.mkdir()
            _age(legacy)

            runner, removed = self._runner(settings, today)

            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(set(removed), {old_day, legacy})
            self.assertTrue((wt_root / "supervisor").is_dir())
            self.assertTrue((supervisor_goal / "unmerged.txt").is_file())
            self.assertTrue(today_dir.is_dir())
            self.assertIn("Cleaned 1 legacy worktrees and 1 old daily worktrees", summary)
            self.assertNotIn("still in use", summary)

    def test_running_job_worktree_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            wt_root = settings.codex_task_root / "worktrees"
            wt = wt_root / "20261223-121731-running1"
            wt.mkdir(parents=True)
            (wt / "in-progress.txt").write_text("work", encoding="utf-8")
            _age(wt)
            _write_job(settings, wt.name, state="running", worktree_path=wt)

            runner, removed = self._runner(settings)
            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue((wt / "in-progress.txt").is_file())
            self.assertIn("Kept 1 job worktrees still in use.", summary)

    def test_completed_unapplied_job_worktree_is_kept_while_record_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            wt_root = settings.codex_task_root / "worktrees"
            wt = wt_root / "20261223-121731-done0001"
            wt.mkdir(parents=True)
            (wt / "unapplied.txt").write_text("patch", encoding="utf-8")
            _age(wt)
            _write_job(settings, wt.name, state="completed", worktree_path=wt)

            runner, removed = self._runner(settings)
            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue((wt / "unapplied.txt").is_file())
            self.assertIn("Kept 1 job worktrees still in use.", summary)

    def test_active_refinement_chain_without_record_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            wt_root = settings.codex_task_root / "worktrees"
            wt = wt_root / "20261223-121731-chain001"
            wt.mkdir(parents=True)
            (wt / "refined.txt").write_text("turn 2", encoding="utf-8")
            _age(wt)
            RefinementStore(settings).bind_new(
                session_id="web:s1",
                channel="web",
                operator_id="op1",
                source_chat_id="c1",
                worktree_path=wt,
                runtime_job_id="gone-record",
                queue_job_id="q1",
            )

            runner, removed = self._runner(settings)
            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue((wt / "refined.txt").is_file())
            self.assertIn("Kept 1 job worktrees still in use.", summary)

    def test_old_unreferenced_worktree_without_record_or_chain_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            wt_root = settings.codex_task_root / "worktrees"
            wt = wt_root / "20261220-000000-stale001"
            wt.mkdir(parents=True)
            _age(wt)

            runner, removed = self._runner(settings)
            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [wt])
            self.assertFalse(wt.exists())
            self.assertIn("Cleaned 1 legacy worktrees", summary)
            self.assertNotIn("still in use", summary)

    def test_young_legacy_worktree_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            wt_root = settings.codex_task_root / "worktrees"
            wt = wt_root / "20261223-121731-fresh001"
            wt.mkdir(parents=True)

            runner, removed = self._runner(settings)
            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue(wt.is_dir())
            self.assertIn("Kept 1 job worktrees still in use.", summary)

    def test_refinement_store_error_keeps_legacy_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            wt_root = settings.codex_task_root / "worktrees"
            wt = wt_root / "20261220-000000-old00001"
            wt.mkdir(parents=True)
            _age(wt)

            runner, removed = self._runner(settings)
            broken_store = mock.Mock()
            broken_store.active_for_worktree.side_effect = RuntimeError("db locked")
            with mock.patch("conveyor.core.refinement_store.RefinementStore", return_value=broken_store):
                summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue(wt.is_dir())
            self.assertIn("Kept 1 job worktrees still in use.", summary)

            removed.clear()
            with mock.patch("conveyor.core.refinement_store.RefinementStore", side_effect=RuntimeError("db missing")):
                summary2 = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue(wt.is_dir())
            self.assertIn("Kept 1 job worktrees still in use.", summary2)

    def test_job_records_error_keeps_all_legacy_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            wt_root = settings.codex_task_root / "worktrees"
            wt1 = wt_root / "20261220-000000-old00001"
            wt2 = wt_root / "20261220-000001-old00002"
            wt1.mkdir(parents=True)
            wt2.mkdir(parents=True)
            _age(wt1)
            _age(wt2)

            runner, removed = self._runner(settings)
            runner.job_records = mock.Mock(side_effect=OSError("disk error"))  # type: ignore[method-assign]
            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue(wt1.is_dir())
            self.assertTrue(wt2.is_dir())
            self.assertIn("Kept 2 job worktrees still in use.", summary)

    def test_clean_old_jobs_keeps_running_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            settings = _settings(Path(tmp_str))
            d1 = _write_job(settings, "20261223-120001-runlane1", state="running")
            d2 = _write_job(settings, "20261223-120002-runlane2", state="running")
            d3 = _write_job(settings, "20261223-120000-olddone1", state="completed")

            runner = CodexRunner(settings)
            summary = asyncio.run(runner.clean_old_jobs(keep=1))

            self.assertTrue(d1.is_dir())
            self.assertTrue(d2.is_dir())
            self.assertFalse(d3.exists())
            self.assertEqual(summary, "Cleaned 1 log dirs. Kept 1 recent jobs.")

    def test_symlink_entries_are_not_removed(self) -> None:
        today = date(2026, 6, 4)
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            settings = _settings(tmp)
            wt_root = settings.codex_task_root / "worktrees"
            wt_root.mkdir(parents=True)
            outside = tmp / "outside-real-dir"
            outside.mkdir()
            (outside / "keep.txt").write_text("x", encoding="utf-8")
            link = wt_root / "link-to-outside"
            link.symlink_to(outside, target_is_directory=True)

            runner = CodexRunner(settings)
            runner._user_today = lambda _day=None: today  # type: ignore[method-assign]
            removed: list[Path] = []

            async def _fake_remove(path: Path) -> None:
                removed.append(path)

            runner._remove_worktree = _fake_remove  # type: ignore[method-assign]
            asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(removed, [])
            self.assertTrue((outside / "keep.txt").is_file())

    def test_protected_set_contains_supervisor(self) -> None:
        self.assertIn("supervisor", maintain.PROTECTED_WORKTREE_DIRS)


if __name__ == "__main__":
    unittest.main()
