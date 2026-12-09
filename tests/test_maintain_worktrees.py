"""Regression: hourly GC must never delete supervisor-managed worktrees.

clean_old_worktrees treats every non-day- entry under <task_root>/worktrees
as legacy. worktrees/supervisor holds all supervisor goal worktrees, so it
must be skipped (see PROTECTED_WORKTREE_DIRS in runner/operators/maintain.py).
"""
from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from conveyor.core.config import Settings  # noqa: E402
from runner import CodexRunner  # noqa: E402
from runner.operators import maintain  # noqa: E402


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

            runner = CodexRunner(settings)
            runner._user_today = lambda _day=None: today  # type: ignore[method-assign]
            removed: list[Path] = []

            async def _fake_remove(path: Path) -> None:
                removed.append(path)
                shutil.rmtree(path, ignore_errors=True)

            runner._remove_worktree = _fake_remove  # type: ignore[method-assign]

            summary = asyncio.run(runner.clean_old_worktrees(keep_days=7))

            self.assertEqual(set(removed), {old_day, legacy})
            self.assertTrue((wt_root / "supervisor").is_dir())
            self.assertTrue((supervisor_goal / "unmerged.txt").is_file())
            self.assertTrue(today_dir.is_dir())
            self.assertIn("Cleaned 1 legacy worktrees and 1 old daily worktrees", summary)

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
