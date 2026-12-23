"""Keep lower import layers from depending on the modules built on top of them."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]

# (package directory, forbidden module prefix, allowed (file, module) exceptions)
LAYER_RULES = (
    ("conveyor/browser", "personal_tools", {
        ("conveyor/browser/browser_approvals_admin.py",
         "personal_tools.browser_approval_scope"),
    }),
)

ALONE_MODULES = (
    "conveyor.browser.browser_g3_approval_gate",
    "conveyor.browser.browser_g3_reconciliation",
    "conveyor.browser.browser_g3_telegram",
    "conveyor.browser.workflow_browser_g3",
    "conveyor.browser.workflow_browser_g3_store",
)


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    """Every absolute module an import statement names, at any nesting depth."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module))
    return found


def _matches(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


class ImportLayerTests(unittest.TestCase):
    def test_layer_rules_hold(self) -> None:
        violations = []
        scanned = 0
        for directory, forbidden, exceptions in LAYER_RULES:
            for path in sorted((ROOT / directory).rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                scanned += 1
                for lineno, module in _imported_modules(path):
                    if not _matches(module, forbidden):
                        continue
                    if any(rel == allowed_file and _matches(module, allowed_module)
                           for allowed_file, allowed_module in exceptions):
                        continue
                    violations.append(f"{rel}:{lineno}: imports {module}")
        self.assertGreater(scanned, 0)
        self.assertEqual(violations, [])

    def test_modules_import_on_their_own(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        for module in ALONE_MODULES:
            with self.subTest(module=module):
                proc = subprocess.run(
                    [sys.executable, "-c", f"import {module}"],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
