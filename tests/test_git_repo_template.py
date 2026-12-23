"""Tests for the cached git repository template helper."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.git_repo_template import init_repo


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class GitRepoTemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-tpl-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_two_copies_are_independent(self) -> None:
        repo_a = self.root / "a"
        repo_b = self.root / "b"
        head_a = init_repo(repo_a, {"README.md": "hello\n"}, "init")
        head_b = init_repo(repo_b, {"README.md": "hello\n"}, "init")
        self.assertEqual(head_a, head_b)

        (repo_a / "extra.txt").write_text("only in a\n", encoding="utf-8")
        _git(repo_a, "add", "extra.txt")
        _git(repo_a, "commit", "-qm", "second")

        self.assertNotEqual(_git(repo_a, "rev-parse", "HEAD"), head_a)
        self.assertEqual(_git(repo_b, "rev-parse", "HEAD"), head_b)
        self.assertFalse((repo_b / "extra.txt").exists())

    def test_custom_identity_does_not_affect_default_template(self) -> None:
        custom = self.root / "custom"
        default = self.root / "default"
        init_repo(
            custom,
            {"README.md": "same\n"},
            "same message",
            user_name="Custom Author",
            user_email="custom@example.invalid",
        )
        init_repo(default, {"README.md": "same\n"}, "same message")

        self.assertEqual(
            _git(custom, "log", "-1", "--format=%an <%ae>"),
            "Custom Author <custom@example.invalid>",
        )
        self.assertEqual(
            _git(default, "log", "-1", "--format=%an <%ae>"),
            "Supervisor Test <test@example.com>",
        )

    def test_existing_empty_dir_works_and_non_empty_raises(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        head = init_repo(empty, {"a.txt": "1\n"}, "init")
        self.assertEqual(_git(empty, "rev-parse", "HEAD"), head)

        non_empty = self.root / "non_empty"
        non_empty.mkdir()
        (non_empty / "keep.txt").write_text("stay\n", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            init_repo(non_empty, {"a.txt": "1\n"}, "init")
        self.assertEqual((non_empty / "keep.txt").read_text(encoding="utf-8"), "stay\n")

        regular_file = self.root / "file"
        regular_file.write_text("not a dir\n", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            init_repo(regular_file, {"a.txt": "1\n"}, "init")

    def test_status_porcelain_is_empty_after_copy(self) -> None:
        repo = self.root / "clean"
        init_repo(repo, {"dir/file.py": "x = 1\n"}, "init")
        self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_worktree_add_works_in_copy(self) -> None:
        repo = self.root / "main"
        wt = self.root / "wt"
        head = init_repo(repo, {"app.py": "VALUE = 1\n"}, "init")
        _git(repo, "worktree", "add", "--detach", str(wt), head)
        self.assertEqual(_git(wt, "rev-parse", "HEAD"), head)
        self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_plain_import_style_works(self) -> None:
        tests_dir = str(Path(__file__).resolve().parent)
        added = tests_dir not in sys.path
        if added:
            sys.path.insert(0, tests_dir)
        try:
            import git_repo_template

            repo = self.root / "plain_import"
            head = git_repo_template.init_repo(repo, {"a.txt": "ok\n"}, "init")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), head)
        finally:
            if added:
                sys.path.remove(tests_dir)


if __name__ == "__main__":
    unittest.main()
