"""Keep lower import layers from depending on the modules built on top of them."""
from __future__ import annotations

import ast
import importlib
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]

# (package directory, forbidden module prefix, allowed (file, module) exceptions)
LAYER_RULES = (
    ("conveyor/browser", "personal_tools", set()),
)

ALONE_MODULES = (
    "conveyor.browser.browser_g3_approval_gate",
    "conveyor.browser.browser_g3_reconciliation",
    "conveyor.browser.browser_g3_telegram",
    "conveyor.browser.workflow_browser_g3",
    "conveyor.browser.workflow_browser_g3_store",
)

PRODUCT_PACKAGES = (
    "agent_coordination", "channel", "conveyor", "handlers", "mcp_client",
    "nodes", "personal_tools", "runner", "security",
)

# Old import path -> the module it is now an alias of.
MOVED_MODULES = {
    "handlers.tools.registry": "conveyor.core.tool_registry",
    "handlers.tools.audit": "conveyor.core.tool_audit",
    "handlers.tools.confirm": "conveyor.core.tool_confirm",
    "conveyor.agents.agent_events": "conveyor.core.agent_events",
    "conveyor.channels.voice_transcription": "conveyor.core.voice_transcription",
    "conveyor.browser.egress_proxy": "conveyor.core.egress_proxy",
    "conveyor.browser.egress_host_rules": "conveyor.core.egress_host_rules",
    "conveyor.browser.egress_policy": "conveyor.core.egress_policy",
    "conveyor.web.web_push": "conveyor.core.web_push",
    "conveyor.channels.feishu_text_api": "conveyor.core.feishu_text_api",
    "conveyor.channels.approval_relay_db": "conveyor.core.approval_relay_db",
    "conveyor.channels.approval_relay_notifiers": "conveyor.core.approval_relay_notifiers",
    "conveyor.automation.routines_cron": "conveyor.core.routines_cron",
    "conveyor.automation.routines_store": "conveyor.core.routines_store",
    "conveyor.automation.routines_runs": "conveyor.core.routines_runs",
    "runner.pi_models": "conveyor.core.pi_models",
    "runner.pi_provider": "conveyor.core.pi_provider",
    "conveyor.agents.workers": "conveyor.core.workers",
    "conveyor.agents.workers_catalog": "conveyor.core.workers_catalog",
    "conveyor.agents.workers_probe": "conveyor.core.workers_probe",
    "conveyor.agents.workers_state": "conveyor.core.workers_state",
    "conveyor.agents.worker_usage": "conveyor.core.worker_usage",
    "conveyor.agents.goal_loop": "conveyor.automation.goal_loop",
    "handlers.session": "conveyor.agents.chat_session",
    "conveyor.channels.voice_web": "conveyor.web.voice_web",
    "scripts.job_metadata": "conveyor.core.job_metadata",
    "conveyor.automation.routines_hooks": "conveyor.core.routines_hooks",
}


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

    def test_tool_lookups_go_through_the_package_that_fills_the_table(self) -> None:
        """conveyor.core.tool_registry alone is empty in a fresh process."""
        lookups = {"TOOL_REGISTRY", "get_tool", "requires_confirmation"}
        violations = []
        for directory in PRODUCT_PACKAGES:
            for path in sorted((ROOT / directory).rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                if rel.startswith("handlers/tools/"):
                    continue
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                    if not isinstance(node, ast.ImportFrom):
                        continue
                    names = {alias.name for alias in node.names}
                    if (node.module == "conveyor.core.tool_registry" and names & lookups
                            or node.module == "conveyor.core" and "tool_registry" in names):
                        violations.append(f"{rel}:{node.lineno}")
        self.assertEqual(violations, [])

        code = ("from handlers.tools.registry import TOOL_REGISTRY; "
                "from agent_coordination import agent_delegation; "
                "agent_delegation._installed_policy(); "
                "assert TOOL_REGISTRY, 'built-in tools are missing'")
        proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                              env=dict(os.environ, PYTHONPATH=str(ROOT)),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])

    def test_moved_modules_keep_their_old_path(self) -> None:
        for old, new in MOVED_MODULES.items():
            with self.subTest(module=old):
                self.assertIs(importlib.import_module(old), importlib.import_module(new))


if __name__ == "__main__":
    unittest.main()
