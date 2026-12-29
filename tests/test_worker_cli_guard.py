"""Tests for tests/worker_cli_guard.py."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from tests import worker_cli_guard
except ImportError:
    import worker_cli_guard


def _make_fake_cli(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class WorkerCliGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_which = shutil.which
        self.addCleanup(setattr, shutil, "which", self._orig_which)
        # Ensure each test starts without an existing guard wrapper.
        while getattr(shutil.which, "_worker_cli_guard", False):
            shutil.which = shutil.which.__wrapped__  # type: ignore[attr-defined]
        self._tmp = tempfile.TemporaryDirectory(prefix="worker-cli-guard-")
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_hides_fake_agy_in_recorded_dir_and_allows_prepended_dir(self) -> None:
        recorded_dir = self.root / "recorded"
        later_dir = self.root / "later"
        recorded_dir.mkdir()
        later_dir.mkdir()
        _make_fake_cli(recorded_dir, "agy")
        later_agy = _make_fake_cli(later_dir, "agy")

        with patch.dict(os.environ, {"PATH": str(recorded_dir)}):
            worker_cli_guard.install()
            self.assertIsNone(shutil.which("agy"))

            os.environ["PATH"] = f"{later_dir}{os.pathsep}{recorded_dir}"
            found = shutil.which("agy")
            self.assertIsNotNone(found)
            self.assertEqual(Path(found).resolve(), later_agy.resolve())

    def test_unrelated_name_is_untouched(self) -> None:
        recorded_dir = self.root / "recorded"
        recorded_dir.mkdir()
        fake_git = _make_fake_cli(recorded_dir, "git")

        with patch.dict(os.environ, {"PATH": str(recorded_dir)}):
            worker_cli_guard.install()
            found = shutil.which("git")
            self.assertIsNotNone(found)
            self.assertEqual(Path(found).resolve(), fake_git.resolve())

    def test_second_install_does_not_wrap_twice(self) -> None:
        worker_cli_guard.install()
        first = shutil.which
        worker_cli_guard.install()
        self.assertIs(shutil.which, first)

    def test_provider_key_is_removed_and_value_never_printed(self) -> None:
        secret = "sk-guard-test-secret-never-print-987654"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": secret}):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                worker_cli_guard.install()
            self.assertNotIn("DEEPSEEK_API_KEY", os.environ)
        combined = stdout.getvalue() + stderr.getvalue()
        self.assertIn("DEEPSEEK_API_KEY", combined)
        self.assertNotIn(secret, combined)


if __name__ == "__main__":
    unittest.main()
