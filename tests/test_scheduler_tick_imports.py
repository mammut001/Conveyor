"""tests/test_scheduler_tick_imports.py — the 60 s tick must not load the heavy stack."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_python(code: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT), CONVEYOR_ENV_FILE=os.devnull)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


class SchedulerTickImportTests(unittest.TestCase):
    def test_tick_import_skips_handlers_runner_and_personal_registry(self) -> None:
        proc = _run_python(
            "import sys\n"
            "import scripts.scheduler_tick\n"
            "heavy = {'handlers.commands', 'handlers.dispatch', 'personal_tools.registry'}\n"
            "print(sorted(m for m in sys.modules if m in heavy\n"
            "             or m == 'runner' or m.startswith('runner.')))"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertEqual(proc.stdout.strip(), "[]", "tick import pulled in the heavy stack")

    def test_package_attribute_registers_tools_like_registry_module(self) -> None:
        proc = _run_python(
            "import personal_tools\n"
            "lazy = set(personal_tools.PERSONAL_TOOL_REGISTRY)\n"
            "print(len(lazy) > 0)\n"
            "print(lazy == set(personal_tools.registry.PERSONAL_TOOL_REGISTRY))"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertEqual(proc.stdout.split(), ["True", "True"])

    def test_registry_import_first_registers_the_same_tools(self) -> None:
        proc = _run_python(
            "import personal_tools.registry as registry\n"
            "import personal_tools\n"
            "print(len(registry.PERSONAL_TOOL_REGISTRY) > 0)\n"
            "print(set(personal_tools.PERSONAL_TOOL_REGISTRY)\n"
            "      == set(registry.PERSONAL_TOOL_REGISTRY))"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertEqual(proc.stdout.split(), ["True", "True"])

    def test_danger_level_is_one_object_across_modules(self) -> None:
        proc = _run_python(
            "from handlers.tools.registry import DangerLevel as handler_level\n"
            "from personal_tools.base import DangerLevel as base_level\n"
            "print(handler_level is base_level)"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertEqual(proc.stdout.strip(), "True", "two DangerLevel classes would break comparisons")

    def test_submodule_import_still_works(self) -> None:
        proc = _run_python(
            "from personal_tools import notes\n"
            "print(notes.__name__)"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertEqual(proc.stdout.strip(), "personal_tools.notes")

    def test_unknown_package_attribute_raises(self) -> None:
        proc = _run_python(
            "import personal_tools\n"
            "try:\n"
            "    personal_tools.nope\n"
            "except AttributeError:\n"
            "    print('ok')"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertEqual(proc.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
