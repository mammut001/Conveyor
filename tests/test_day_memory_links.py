"""MEMORY.md lies in a project folder: a link of that name must not show or change what it leads to."""
from __future__ import annotations

import dataclasses
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conveyor.core.atomic_file import read_text_no_link
from personal_tools.memory_v2_import import _markdown_lines
from runner import CodexRunner
from scripts.compress_day import _archive_day
from tests.test_pi_backend import _make_settings


class DayMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.settings = dataclasses.replace(_make_settings(root), codex_task_root=root / "tasks", codex_memory_root=root / "memory")
        self.runner = CodexRunner(self.settings)
        self.day = self.runner._today_worktree_path()
        self.day.mkdir(parents=True)
        self.secret = root / "secret.txt"
        self.secret.write_text("- INSIDE\n")
        # MEMORY.md.tmp is where a new version used to be written first.
        for name in ("MEMORY.md", "MEMORY.md.tmp"):
            (self.day / name).symlink_to(self.secret)

    async def add(self, text: str) -> str:
        async def ready() -> Path:
            return self.day
        with patch.object(self.runner, "_ensure_today_worktree", ready):
            return await self.runner.append_memo("fact", text)

    async def test_notes_that_cannot_be_read_are_not_removed(self) -> None:
        memory = self.day / "MEMORY.md"
        memory.unlink()
        memory.write_text("## fact\n- keep me\n")
        day = datetime.strptime(self.day.name, "day-%Y-%m-%d")
        with patch.object(Path, "read_text", side_effect=PermissionError), self.assertRaises(PermissionError):
            await _archive_day(self.settings, day, day)
        self.assertIn(b"keep me", memory.read_bytes())

    def test_the_link_is_not_shown(self) -> None:
        self.assertEqual(self.runner.read_memory(), "")
        self.assertEqual(self.runner._memory_context_text(SimpleNamespace(worktree_path=self.day)), "")
        self.assertEqual(list(_markdown_lines(self.settings)), [])

    async def test_a_note_goes_into_a_file_of_its_own(self) -> None:
        self.assertIn("记下了", await self.add("周五开会"))
        self.assertEqual(self.secret.read_text(), "- INSIDE\n")
        self.assertFalse((self.day / "MEMORY.md").is_symlink())
        self.assertIn("周五开会", self.runner.read_memory())
        self.assertNotIn("INSIDE", self.runner.read_memory())
        await self.add("周六休息")
        self.assertIn("周五开会", self.runner.read_memory())
        self.assertIn("周六休息", self.runner.read_memory())

    async def test_the_link_is_not_archived(self) -> None:
        today = datetime.combine(self.runner._user_today(), datetime.min.time())
        await _archive_day(self.settings, today, today)
        self.assertEqual(self.secret.read_text(), "- INSIDE\n")
        for path in self.settings.codex_memory_root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"INSIDE", path.read_bytes(), path.name)

    def test_only_a_regular_file_is_read(self) -> None:
        self.assertEqual(read_text_no_link(self.secret), "- INSIDE\n")
        self.assertEqual(read_text_no_link(self.day), "")
        self.assertEqual(read_text_no_link(self.day / "missing.md"), "")


if __name__ == "__main__":
    unittest.main()
