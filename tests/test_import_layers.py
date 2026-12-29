"""Keep lower import layers from depending on the modules built on top of them."""
from __future__ import annotations

import ast
from collections.abc import Iterable
import functools
import importlib
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Lowest layer first. A module may import its own layer and the layers below it,
# at any nesting depth. The longest matching prefix decides.
LAYERS = (
    ("security",),
    ("conveyor.core",),
    ("channel", "nodes", "conveyor.channels.prefixed_port"),
    ("conveyor.browser", "conveyor.desktop", "mcp_client"),
    ("personal_tools",),
    # The approval gate: the tool runner needs it, so it sits below the channels.
    ("runner", "conveyor.channels.approval_relay", "conveyor.channels.outbound_draft_cards"),
    ("conveyor.agents", "agent_coordination"),
    ("handlers",),
    ("conveyor.channels", "conveyor.automation"),
    ("conveyor.web",),
    ("conveyor.entrypoints",),
)

# (importing module, imported module). This list may only get shorter.
ALLOWED_UPWARD = {
    # Runs a delegated turn with the chat tools. Importing them inside execute()
    # also installs the tool policy of a process that never loaded the chat.
    ("agent_coordination.agent_delegation_turn", "handlers.chat_tools"),
    ("agent_coordination.agent_delegation_turn", "handlers.tools.runner"),
    # Needs the table that handlers.tools fills with the built-in tools.
    ("agent_coordination.agent_telegram_presentation", "handlers.tools.registry"),
    # Ends the queue row of a job whose conversation changed hands, and reads
    # session files from before conversations had an id.
    ("conveyor.agents.agent_conversations", "handlers.job_queue"),
    ("conveyor.agents.agent_conversations", "handlers.session"),
    # The agent row says which display a computer task works on.
    ("conveyor.desktop.desktop_computer_backends", "conveyor.agents.agents"),
    ("conveyor.desktop.desktop_computer_requests", "conveyor.agents.agents"),
    # Whose memory a conversation reads and writes, and who owns a routine.
    ("personal_tools.memory_scope", "conveyor.agents.agent_context"),
    ("personal_tools.memory_scope", "conveyor.agents.agents"),
    ("personal_tools.routines", "conveyor.agents.named_agents"),
    # Registers functions of these modules as chat tools.
    ("personal_tools.registry", "conveyor.agents.agent_memory"),
    ("personal_tools.registry", "conveyor.automation.overnight_chat"),
    ("personal_tools.queue_tools", "handlers.job_queue"),
    # Publishes the approval card of a web form. A direct import, so that the
    # card can never be missing because nobody passed the publisher in.
    ("personal_tools.browser_submit", "conveyor.channels.approval_relay"),
}

# The largest group of modules that all need each other, imports inside
# functions included. It was 235 before December 2026. Lower it when it shrinks.
MAX_IMPORT_GROUP = 17

# Product code still on an old path of MOVED_MODULES. handlers.tools.registry is
# not listed: lookups have to use it, see the test about the tool table.
ALLOWED_OLD_PATHS = {
    ("conveyor.agents.agent_conversations", "handlers.session"),
    ("conveyor.entrypoints.web_console", "conveyor.browser.egress_proxy"),
    ("conveyor.entrypoints.web_console", "conveyor.channels.voice_web"),
    ("conveyor.entrypoints.web_console", "conveyor.web.web_push"),
}

# Product code that uses a file of scripts/. Those files have no layer and may
# import anything, so a new one has to be looked at and listed here.
ALLOWED_SCRIPTS = {
    # Sends a plain Telegram message from a timer, without the bot process.
    ("conveyor.automation.routines", "scripts.telegram_api"),
    ("handlers.jobs", "scripts.telegram_api"),
    ("personal_tools.briefing", "scripts.telegram_api"),
    ("personal_tools.sentry", "scripts.telegram_api"),
    ("personal_tools.topic_watch", "scripts.telegram_api"),
    ("handlers.tools.executors", "scripts.scheduler_probe"),
    # The report commands show the output of the operator scripts.
    *(("handlers.command_groups.host_reports", f"scripts.{name}") for name in (
        "auto_maintain", "diagnostics", "doctor", "edit_harness", "harness_common",
        "health_snapshot", "job_audit", "log_summary", "metadata_report",
        "metrics_report", "rate_limit_report", "security_audit", "smoke")),
}

ALONE_MODULES = (
    "conveyor.browser.browser_g3_approval_gate",
    "conveyor.browser.browser_g3_reconciliation",
    "conveyor.browser.browser_g3_telegram",
    "conveyor.browser.workflow_browser_g3",
    "conveyor.browser.workflow_browser_g3_store",
    "conveyor.core.agent_workspaces",
    "conveyor.core.approval_relay_db",
    "conveyor.core.outbound_policy",
    "conveyor.core.routines_store",
    "conveyor.core.tool_confirm",
    "conveyor.core.tool_registry",
    "conveyor.core.workers",
    "conveyor.agents.agent_supervisor_pool",
    "conveyor.agents.supervisor.goals.store",
    "conveyor.agents.supervisor.runtime.task_reads",
    "conveyor.agents.supervisor.service.store",
    "conveyor.agents.supervisor_diff",
    "conveyor.agents.supervisor_validation",
    "runner.worktree",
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
    "conveyor.web.console_secrets": "conveyor.core.secret_store",
}


@functools.lru_cache(maxsize=None)
def _product_modules() -> dict[str, Path]:
    """Dotted name -> file of every product module."""
    found = {}
    for package in PRODUCT_PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            parts = path.relative_to(ROOT).with_suffix("").parts
            found[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    return found


def _known(name: str) -> str | None:
    """The product module that `name` is, or is a member of."""
    while name and name not in _product_modules():
        name = name.rpartition(".")[0]
    return name or None


def _named_modules(node: ast.AST, package: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if node.level:
            parents = package.split(".")
            base = ".".join(parents[:len(parents) - node.level + 1] + ([base] if base else []))
        return [f"{base}.{alias.name}" for alias in node.names]
    if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name in {"__import__", "import_module"} and isinstance(node.args[0].value, str):
            return [node.args[0].value]
    return []


@functools.lru_cache(maxsize=None)
def _imports() -> dict[tuple[str, str], tuple[int, bool]]:
    """(importing module, imported module) -> (line, runs when the module loads)."""
    found: dict[tuple[str, str], tuple[int, bool]] = {}

    def visit(node: ast.AST, module: str, package: str, on_load: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.unparse(child.test):
                continue  # annotations only, never loaded
            for name in _named_modules(child, package):
                target = _known(name)
                if target and target != module:
                    line, loads = found.get((module, target), (child.lineno, False))
                    found[(module, target)] = (line, loads or on_load)
            in_function = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            visit(child, module, package, on_load and not in_function)

    for module, path in _product_modules().items():
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), module, package, True)
    return found


@functools.lru_cache(maxsize=None)
def _script_imports() -> dict[tuple[str, str], int]:
    """(importing module, module of scripts/) -> line."""
    found: dict[tuple[str, str], int] = {}
    for module, path in _product_modules().items():
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            for name in _named_modules(node, package):
                if name == "scripts" or name.startswith("scripts."):
                    found.setdefault((module, ".".join(name.split(".")[:2])), node.lineno)
    return found


def _layer(module: str) -> int | None:
    """Position in LAYERS of the longest prefix that covers `module`."""
    best, level = "", None
    for index, prefixes in enumerate(LAYERS):
        for prefix in prefixes:
            if len(prefix) > len(best) and (module == prefix or module.startswith(prefix + ".")):
                best, level = prefix, index
    return level


def _import_groups(edges: Iterable[tuple[str, str]]) -> list[list[str]]:
    """Groups of modules that all reach each other, largest first."""
    targets: dict[str, set[str]] = {}
    for importer, imported in edges:
        targets.setdefault(importer, set()).add(imported)
    reached = {}
    for start in targets:
        seen, todo = set(), [start]
        while todo:
            for name in targets.get(todo.pop(), ()):
                if name not in seen:
                    seen.add(name)
                    todo.append(name)
        reached[start] = seen
    groups = {tuple(sorted(name for name in seen if start in reached.get(name, ())))
              for start, seen in reached.items() if start in seen}
    return sorted((list(group) for group in groups), key=len, reverse=True)


def _where(importer: str) -> str:
    return _product_modules()[importer].relative_to(ROOT).as_posix()


class ImportLayerTests(unittest.TestCase):
    def test_every_module_has_a_layer(self) -> None:
        missing = [name for name in _product_modules() if name != "conveyor" and _layer(name) is None]
        self.assertGreater(len(_product_modules()), 400)
        self.assertEqual(missing, [], "add the new package to LAYERS")

    def test_modules_import_only_their_own_layer_or_lower_ones(self) -> None:
        upward = {
            edge: line for edge, (line, _) in _imports().items()
            if edge[0] not in MOVED_MODULES
            and None not in (_layer(edge[0]), _layer(edge[1])) and _layer(edge[1]) > _layer(edge[0])
        }
        new = [f"{_where(edge[0])}:{line} imports {edge[1]}"
               for edge, line in sorted(upward.items()) if edge not in ALLOWED_UPWARD]
        self.assertEqual(new, [], (
            "a lower layer imports a higher one. Move what it needs down, or let the "
            "caller pass it in; docs/repository-layout.md shows both"))
        self.assertEqual(sorted(ALLOWED_UPWARD - set(upward)), [],
                         "these imports are gone: delete them from ALLOWED_UPWARD")

    def test_no_import_cycle_while_modules_load(self) -> None:
        loading = [edge for edge, (_, on_load) in _imports().items() if on_load]
        self.assertEqual(_import_groups(loading), [])

    def test_groups_of_modules_that_need_each_other_stay_small(self) -> None:
        largest = _import_groups(_imports())[0]
        self.assertLessEqual(len(largest), MAX_IMPORT_GROUP, (
            "a new import connects these modules in a circle, so none can be changed or "
            "tested without the others. Import the module that defines the name instead "
            "of a facade, or pass the function in: " + ", ".join(largest)))

    def test_product_code_uses_the_new_paths(self) -> None:
        old = {edge: line for edge, (line, _) in _imports().items()
               if edge[1] in MOVED_MODULES and edge[1] != "handlers.tools.registry"}
        new = [f"{_where(edge[0])}:{line} imports {edge[1]}, now {MOVED_MODULES[edge[1]]}"
               for edge, line in sorted(old.items()) if edge not in ALLOWED_OLD_PATHS]
        self.assertEqual(new, [])
        self.assertEqual(sorted(ALLOWED_OLD_PATHS - set(old)), [],
                         "these imports are gone: delete them from ALLOWED_OLD_PATHS")

    def test_product_code_uses_only_the_listed_scripts(self) -> None:
        found = _script_imports()
        new = [f"{_where(edge[0])}:{line} imports {edge[1]}"
               for edge, line in sorted(found.items()) if edge not in ALLOWED_SCRIPTS]
        self.assertEqual(new, [], "scripts/ is outside the layers: move the shared part to conveyor/core/")
        self.assertEqual(sorted(ALLOWED_SCRIPTS - set(found)), [],
                         "these imports are gone: delete them from ALLOWED_SCRIPTS")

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
                    if isinstance(node, ast.Import):
                        if any(alias.name == "conveyor.core.tool_registry" for alias in node.names):
                            violations.append(f"{rel}:{node.lineno}")
                        continue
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
