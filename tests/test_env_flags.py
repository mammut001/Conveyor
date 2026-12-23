from __future__ import annotations

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from channel import feishu_audio
from conveyor.agents import agent_security
from conveyor.channels import voice_transcription
from conveyor.core import config
from conveyor.core.env_flags import TRUE_WORDS, env_flag, is_true
from nodes import registry as nodes_registry

REPO_ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("conveyor", "channel", "runner", "agent_coordination", "nodes")
_TRUTH_WORDS = frozenset({"1", "true", "yes", "on"})

# Captured from conveyor/core/config.py _load_codex_fields before this change.
_GOLDEN_UNSET: dict[str, bool | None] = {
    "conveyor_session_enabled": True,
    "conveyor_apply_allow_high_risk": False,
    "conveyor_feishu_require_allowlist": False,
    "conveyor_web_enabled": False,
    "conveyor_web_allow_plaintext": False,
    "web_fetch_enabled": True,
    "chat_vision": False,
    "chat_tools_enabled": False,
    "chat_tool_condense": True,
    "file_search_enabled": True,
    "conveyor_desktop_node_enabled": False,
    "conveyor_desktop_screenshot_allow_upload": False,
    "conveyor_desktop_upload_enabled": False,
    "conveyor_desktop_auto_thumbnail_on_observe": True,
    "conveyor_computer_use_enabled": False,
    "conveyor_computer_direct_enabled": False,
    "conveyor_computer_always_direct": False,
    "conveyor_computer_allow_login_passwords": False,
    "conveyor_takeover_enabled": False,
    "agents_enabled": False,
    "agent_desktops_enabled": False,
    "live_screen_enabled": False,
    "live_screen_control_enabled": True,
    "routines_enabled": False,
    "webhooks_enabled": False,
    "hooks_enabled": False,
    "workers_enabled": True,
    "workers_install_enabled": True,
    "workers_unsandboxed": False,
    "memory_v2_enabled": False,
    "agent_notes_enabled": None,
    "long_term_memory_enabled": False,
    "long_term_memory_shared": True,
    "long_term_memory_groups": False,
    "approval_inbox_enabled": False,
    "draft_cards_enabled": False,
    "skills_enabled": False,
    "workflows_enabled": False,
    "env_isolation": True,
    "egress_proxy_enabled": False,
    "child_env_scope_provider_keys": False,
    "pwa_enabled": False,
    "web_mobile_ui": False,
    "mcp_enabled": False,
    "approval_relay_enabled": False,
    "subagents_enabled": False,
    "background_subagents_enabled": False,
    "agent_supervisor_enabled": False,
    "teammate_enabled": True,
    "goal_notify_enabled": True,
    "goal_digests_enabled": True,
}

_ALL_FLAG_ENVS = (
    "CONVEYOR_SESSION_ENABLED",
    "CONVEYOR_APPLY_ALLOW_HIGH_RISK",
    "CONVEYOR_FEISHU_REQUIRE_ALLOWLIST",
    "CONVEYOR_WEB_ENABLED",
    "CONVEYOR_WEB_ALLOW_PLAINTEXT",
    "WEB_FETCH_ENABLED",
    "CONVEYOR_CHAT_VISION",
    "CONVEYOR_CHAT_TOOLS",
    "CONVEYOR_CHAT_TOOL_CONDENSE",
    "FILE_SEARCH_ENABLED",
    "CONVEYOR_DESKTOP_NODE_ENABLED",
    "CONVEYOR_DESKTOP_SCREENSHOT_ALLOW_UPLOAD",
    "CONVEYOR_DESKTOP_UPLOAD_ENABLED",
    "CONVEYOR_DESKTOP_AUTO_THUMBNAIL_ON_OBSERVE",
    "CONVEYOR_COMPUTER_USE_ENABLED",
    "CONVEYOR_COMPUTER_DIRECT_ENABLED",
    "CONVEYOR_COMPUTER_ALWAYS_DIRECT",
    "CONVEYOR_COMPUTER_ALLOW_LOGIN_PASSWORDS",
    "CONVEYOR_TAKEOVER_ENABLED",
    "CONVEYOR_AGENTS_ENABLED",
    "CONVEYOR_AGENT_DESKTOPS_ENABLED",
    "CONVEYOR_LIVE_SCREEN_ENABLED",
    "CONVEYOR_LIVE_SCREEN_CONTROL",
    "CONVEYOR_ROUTINES_ENABLED",
    "CONVEYOR_WEBHOOKS_ENABLED",
    "CONVEYOR_HOOKS_ENABLED",
    "CONVEYOR_WORKERS_ENABLED",
    "CONVEYOR_WORKERS_INSTALL",
    "CONVEYOR_WORKERS_UNSANDBOXED",
    "CONVEYOR_MEMORY_V2",
    "CONVEYOR_AGENT_NOTES",
    "CONVEYOR_LONG_TERM_MEMORY",
    "CONVEYOR_LONG_TERM_MEMORY_SHARED",
    "CONVEYOR_LONG_TERM_MEMORY_GROUPS",
    "CONVEYOR_APPROVAL_INBOX_ENABLED",
    "CONVEYOR_DRAFT_CARDS",
    "CONVEYOR_SKILLS_ENABLED",
    "CONVEYOR_WORKFLOWS_ENABLED",
    "CONVEYOR_ENV_ISOLATION",
    "CONVEYOR_EGRESS_PROXY",
    "CONVEYOR_CHILD_ENV_SCOPE_PROVIDER_KEYS",
    "CONVEYOR_PWA",
    "CONVEYOR_WEB_MOBILE_UI",
    "CONVEYOR_MCP_ENABLED",
    "CONVEYOR_APPROVAL_RELAY_ENABLED",
    "CONVEYOR_SUBAGENTS_ENABLED",
    "CONVEYOR_SUBAGENTS",
    "CONVEYOR_AGENT_SUPERVISOR_ENABLED",
    "CONVEYOR_ANTIGRAVITY_SUPERVISOR_ENABLED",
    "CONVEYOR_TEAMMATE_ENABLED",
    "CONVEYOR_GOAL_NOTIFY",
    "CONVEYOR_GOAL_DIGESTS",
)

_FIXED_CONFIG_ON_SWITCHES = (
    ("CONVEYOR_SESSION_ENABLED", "conveyor_session_enabled"),
    ("WEB_FETCH_ENABLED", "web_fetch_enabled"),
    ("FILE_SEARCH_ENABLED", "file_search_enabled"),
    ("CONVEYOR_FEISHU_REQUIRE_ALLOWLIST", "conveyor_feishu_require_allowlist"),
    ("CONVEYOR_APPLY_ALLOW_HIGH_RISK", "conveyor_apply_allow_high_risk"),
    ("CONVEYOR_DESKTOP_SCREENSHOT_ALLOW_UPLOAD", "conveyor_desktop_screenshot_allow_upload"),
)


def _load_fields(extra_env: dict[str, str]) -> dict:
    with tempfile.TemporaryDirectory() as td:
        clean = {k: v for k, v in os.environ.items() if k not in _ALL_FLAG_ENVS}
        clean.update({
            "CONVEYOR_ENV_FILE": os.devnull,
            "CODEX_WORKSPACE_ROOT": td,
            "CODEX_TASK_ROOT": td,
            "CODEX_MEMORY_ROOT": td,
        })
        clean.update(extra_env)
        with patch.dict(os.environ, clean, clear=True):
            return config._load_codex_fields(os.devnull)


def _is_env_read_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "getenv":
        return isinstance(func.value, ast.Name) and func.value.id == "os"
    if isinstance(func, ast.Attribute) and func.attr == "get":
        val = func.value
        if isinstance(val, ast.Attribute) and val.attr == "environ":
            return isinstance(val.value, ast.Name) and val.value.id == "os"
        if isinstance(val, ast.Name) and val.id == "env":
            return True
    return False


def _is_truth_word_collection(node: ast.AST) -> bool:
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)) or len(node.elts) < 2:
        return False
    vals = [
        elt.value.lower()
        for elt in node.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    ]
    return len(vals) == len(node.elts) and set(vals) <= _TRUTH_WORDS


class TestEnvFlags(unittest.TestCase):
    def test_true_words(self) -> None:
        self.assertEqual(TRUE_WORDS, frozenset({"1", "true", "yes", "on"}))

    def test_is_true_accepts_all_words_with_case_and_spaces(self) -> None:
        for word in ("1", "true", "yes", "on"):
            self.assertTrue(is_true(word))
            self.assertTrue(is_true(word.upper()))
            self.assertTrue(is_true(f"  {word.upper()}\t\n"))

    def test_is_true_rejects_false_and_empty_values(self) -> None:
        for value in ("", "   ", None, "0", "off", "no", "random", "false"):
            self.assertFalse(is_true(value), msg=f"expected False for {value!r}")

    def test_env_flag_defaults_and_empty_string(self) -> None:
        self.assertFalse(env_flag("MISSING_FLAG", False, env={}))
        self.assertTrue(env_flag("MISSING_FLAG", True, env={}))
        # A set but empty variable must stay False even when default is True.
        self.assertFalse(env_flag("EMPTY_FLAG", True, env={"EMPTY_FLAG": ""}))
        self.assertTrue(env_flag("ON_FLAG", False, env={"ON_FLAG": "ON"}))

    def test_config_golden_unset_and_true(self) -> None:
        unset = _load_fields({})
        for field, expected in _GOLDEN_UNSET.items():
            self.assertEqual(unset[field], expected, msg=f"unset mismatch for {field}")

        all_true = _load_fields({name: "true" for name in _ALL_FLAG_ENVS})
        for field in _GOLDEN_UNSET:
            self.assertIs(all_true[field], True, msg=f"true mismatch for {field}")

    def test_config_empty_does_not_use_true_default(self) -> None:
        empty = _load_fields({
            "CONVEYOR_SESSION_ENABLED": "",
            "WEB_FETCH_ENABLED": "",
            "FILE_SEARCH_ENABLED": "",
            "CONVEYOR_ENV_ISOLATION": "",
        })
        self.assertIs(empty["conveyor_session_enabled"], False)
        self.assertIs(empty["web_fetch_enabled"], False)
        self.assertIs(empty["file_search_enabled"], False)
        self.assertIs(empty["env_isolation"], False)

    def test_agent_notes_three_states(self) -> None:
        self.assertIsNone(_load_fields({})["agent_notes_enabled"])
        self.assertIsNone(_load_fields({"CONVEYOR_AGENT_NOTES": ""})["agent_notes_enabled"])
        self.assertIsNone(_load_fields({"CONVEYOR_AGENT_NOTES": "   "})["agent_notes_enabled"])
        self.assertIs(_load_fields({"CONVEYOR_AGENT_NOTES": "on"})["agent_notes_enabled"], True)
        self.assertIs(_load_fields({"CONVEYOR_AGENT_NOTES": "false"})["agent_notes_enabled"], False)

    def test_agent_supervisor_enabled_fallback_and_empty_override(self) -> None:
        self.assertIs(
            _load_fields({"CONVEYOR_ANTIGRAVITY_SUPERVISOR_ENABLED": "true"})["agent_supervisor_enabled"],
            True,
        )
        self.assertIs(
            _load_fields({
                "CONVEYOR_AGENT_SUPERVISOR_ENABLED": "",
                "CONVEYOR_ANTIGRAVITY_SUPERVISOR_ENABLED": "true",
            })["agent_supervisor_enabled"],
            False,
        )

    def test_approval_relay_warns_without_inbox(self) -> None:
        with self.assertLogs("conveyor.config", level="WARNING") as logs:
            fields = _load_fields({"CONVEYOR_APPROVAL_RELAY_ENABLED": "true"})
        self.assertIs(fields["approval_relay_enabled"], False)
        self.assertTrue(any("CONVEYOR_APPROVAL_INBOX_ENABLED" in m for m in logs.output))

    def test_subagents_enabled_requires_chat_tools(self) -> None:
        self.assertIs(_load_fields({"CONVEYOR_SUBAGENTS_ENABLED": "true"})["subagents_enabled"], False)
        self.assertIs(
            _load_fields({"CONVEYOR_SUBAGENTS_ENABLED": "true", "CONVEYOR_CHAT_TOOLS": "true"})["subagents_enabled"],
            True,
        )

    def test_eight_switches_accept_on(self) -> None:
        for env_name, field in _FIXED_CONFIG_ON_SWITCHES:
            fields = _load_fields({env_name: "on"})
            self.assertIs(fields[field], True, msg=f"{env_name}=on should set {field}=True")

        with patch.dict(os.environ, {"CONVEYOR_STT_ENABLED": "on", "CONVEYOR_FEISHU_AUDIO": "on"}, clear=False):
            self.assertTrue(voice_transcription.enabled())
            self.assertTrue(feishu_audio.audio_enabled())

    def test_nodes_registry_and_agent_security_call_time(self) -> None:
        self.assertTrue(nodes_registry._is_desktop_enabled(env={"CONVEYOR_DESKTOP_NODE_ENABLED": "on"}))
        self.assertFalse(nodes_registry._is_desktop_enabled(env={"CONVEYOR_DESKTOP_NODE_ENABLED": "off"}))
        with patch.dict(os.environ, {"CONVEYOR_AGENTS_KILL": "on"}, clear=False):
            self.assertTrue(agent_security.killed())
        with patch.dict(os.environ, {"CONVEYOR_AGENTS_KILL": "off"}, clear=False):
            self.assertFalse(agent_security.killed())

    def test_no_inline_env_word_tuples_in_source(self) -> None:
        offenders: list[str] = []
        for root in SCAN_DIRS:
            for path in sorted((REPO_ROOT / root).rglob("*.py")):
                rel = path.relative_to(REPO_ROOT).as_posix()
                if rel == "conveyor/core/env_flags.py":
                    continue
                if rel.startswith("conveyor/automation/overnight_"):
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
                for node in ast.walk(tree):
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    has_env_read = any(_is_env_read_call(sub) for sub in ast.walk(node))
                    if not has_env_read:
                        continue
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Compare) and any(
                            isinstance(op, (ast.In, ast.NotIn)) for op in sub.ops
                        ):
                            for comp in sub.comparators:
                                if _is_truth_word_collection(comp):
                                    offenders.append(f"{rel}:{sub.lineno}")
        self.assertEqual(offenders, [], msg=f"Inline env truth-word tuples found: {offenders}")


if __name__ == "__main__":
    unittest.main()
