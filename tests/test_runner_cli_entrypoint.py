"""Tests for `python -m runner` entrypoint and tool registry command hints."""
from __future__ import annotations

import importlib
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from runner.prefetch import _tool_registry_text


class RunnerCliEntrypointTest(unittest.TestCase):
    def test_module_help_exits_zero_and_names_memorize(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "runner", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("memorize", proc.stdout)

    def test_importing_main_has_no_side_effects(self) -> None:
        with patch("runner.cli.main") as mock_main:
            sys.modules.pop("runner.__main__", None)
            importlib.import_module("runner.__main__")
        mock_main.assert_not_called()

    def test_tool_registry_uses_runner_home_and_lists_reminders(self) -> None:
        job = SimpleNamespace(sandbox="danger-full-access", mode=None)
        text = _tool_registry_text(object(), job)
        self.assertNotIn("Use: python -m runner", text)
        self.assertIn('cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m runner recall-memory', text)
        self.assertIn('cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m runner recall-journal', text)
        self.assertIn(
            'cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m personal_tools.cli reminders.create "明天早上8点 开会"',
            text,
        )
        self.assertIn(
            'cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m personal_tools.cli reminders.list',
            text,
        )
        self.assertIn("cannot change or cancel a reminder", text)
        self.assertIn("「取消提醒 <编号>」", text)


if __name__ == "__main__":
    unittest.main()
