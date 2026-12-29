"""How a setting is read from its environment variable, and that no setting is forgotten."""
from __future__ import annotations

import dataclasses
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conveyor.core import config
from conveyor.core.config import SENSITIVE_FIELDS, Settings
from conveyor.core.env_fields import flag, number, read_env_fields, text, words

REPO_ROOT = Path(__file__).resolve().parent.parent

# The chat accounts: load_settings, load_runtime_settings and load_feishu_settings each read them their own way.
ACCOUNT_FIELDS = {
    "telegram_bot_token", "telegram_allowed_user_id", "lark_app_id", "lark_app_secret", "lark_allowed_open_id",
}
# Set from the memory folder when their variable is not set.
FOLDER_FIELDS = {"secrets_file", "mcp_config_path", "approval_relay_db"}


@dataclasses.dataclass
class Example:
    on: bool = flag("T_ON", True)
    name: str = text("T_NAME", "T_OLD_NAME", default="nobody")
    kind: str | None = text("T_KIND", lower=True)
    count: int = number("T_COUNT", 5, low=1, high=10)
    rate: float = number("T_RATE", 2.0)
    actions: tuple[str, ...] = words("T_ACTIONS", ("look", "click"), lower=True)
    plain: int = 3


def read(**env: str) -> dict:
    with patch.dict(os.environ, env, clear=True):
        return read_env_fields(Example)


class ReadEnvFieldsTests(unittest.TestCase):
    def test_a_variable_that_is_not_set_gives_the_default(self) -> None:
        self.assertEqual(read(), {
            "on": True, "name": "nobody", "kind": None, "count": 5, "rate": 2.0, "actions": ("look", "click"),
        })
        self.assertEqual(Example(**read()), Example())

    def test_a_blank_variable(self) -> None:
        for blank in ("", "  "):
            found = read(T_ON=blank, T_NAME=blank, T_KIND=blank, T_COUNT=blank, T_RATE=blank, T_ACTIONS=blank)
            self.assertEqual(found, {
                "on": False, "name": "nobody", "kind": None, "count": 5, "rate": 2.0, "actions": (),
            })

    def test_spaces_and_case(self) -> None:
        found = read(T_NAME=" Ann Lee ", T_KIND=" Big ", T_COUNT=" 7 ", T_ACTIONS="Look, ,SCROLL ")
        self.assertEqual(
            (found["name"], found["kind"], found["count"], found["actions"]), ("Ann Lee", "big", 7, ("look", "scroll")),
        )

    def test_the_first_name_that_is_not_blank_wins(self) -> None:
        self.assertEqual(read(T_OLD_NAME="old")["name"], "old")
        self.assertEqual(read(T_NAME=" ", T_OLD_NAME="old")["name"], "old")
        self.assertEqual(read(T_NAME="new", T_OLD_NAME="old")["name"], "new")

    def test_a_number_outside_the_limits_becomes_the_nearest_limit(self) -> None:
        self.assertEqual([read(T_COUNT=value)["count"] for value in ("-3", "0", "1", "10", "99")], [1, 1, 1, 10, 10])

    def test_a_value_that_is_not_a_number_names_the_variable(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "^T_COUNT must be an integer$"):
            read(T_COUNT="2.5")
        with self.assertRaisesRegex(RuntimeError, "^T_RATE must be a number$"):
            read(T_RATE="fast")


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = {
            "HOME": temp.name,
            "CODEX_WORKSPACE_ROOT": f"{temp.name}/ws",
            "CODEX_TASK_ROOT": f"{temp.name}/tasks",
            "CODEX_MEMORY_ROOT": f"{temp.name}/mem",
        }
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_setting_is_loaded(self) -> None:
        names = {field.name for field in dataclasses.fields(Settings)}
        self.assertEqual(names - set(config._load_codex_fields(os.devnull)), ACCOUNT_FIELDS)

    def test_a_default_in_the_class_is_the_default_of_the_loader(self) -> None:
        loaded = config._load_codex_fields(os.devnull)
        for field in dataclasses.fields(Settings):
            if field.default is dataclasses.MISSING or field.name in ACCOUNT_FIELDS | FOLDER_FIELDS:
                continue
            with self.subTest(field.name):
                self.assertEqual(loaded[field.name], field.default)

    def test_the_missing_token_is_named_before_the_missing_user(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN$"):
            config.load_settings(os.devnull)
        os.environ["TELEGRAM_BOT_TOKEN"] = "123:abc"
        with self.assertRaisesRegex(RuntimeError, "TELEGRAM_ALLOWED_USER_ID$"):
            config.load_settings(os.devnull)

    def test_the_feishu_bot_has_no_telegram_token_unless_one_is_set(self) -> None:
        os.environ.update(LARK_APP_ID="cli_x", LARK_APP_SECRET="s", TELEGRAM_ALLOWED_USER_ID="42")
        self.assertEqual(config.load_feishu_settings(os.devnull).telegram_bot_token, "")
        os.environ["TELEGRAM_BOT_TOKEN"] = " "
        self.assertEqual(config.load_feishu_settings(os.devnull).telegram_bot_token, "")
        os.environ["TELEGRAM_BOT_TOKEN"] = "123:abc"
        self.assertEqual(config.load_feishu_settings(os.devnull).telegram_bot_token, "123:abc")

    def test_blank_delays_mean_no_second_try(self) -> None:
        self.assertEqual(config._load_codex_fields(os.devnull)["codex_retry_429_delays_seconds"], (300, 900, 1800))
        os.environ["CODEX_RETRY_429_DELAYS_SECONDS"] = ""
        self.assertEqual(config._load_codex_fields(os.devnull)["codex_retry_429_delays_seconds"], ())

    def test_blank_text_does_not_switch_web_search_on(self) -> None:
        os.environ["WEB_SEARCH_BACKEND"] = ""
        self.assertEqual(config._load_codex_fields(os.devnull)["web_search_backend"], "disabled")

    def test_secrets_are_hidden_when_settings_are_printed(self) -> None:
        secrets = {
            field.name for field in dataclasses.fields(Settings)
            if "str" in str(field.type) and re.search("token|secret|password|api_key", field.name)
        } - {"google_token_path"}  # where the file is, not what is in it
        self.assertLessEqual(secrets, SENSITIVE_FIELDS)

        settings = dataclasses.replace(
            config.load_runtime_settings(os.devnull), **{name: f"value-of-{name}" for name in SENSITIVE_FIELDS},
        )
        self.assertNotIn("value-of-", repr(settings))


class ReadOutsideTheSettingsTests(unittest.TestCase):
    """These processes read a few variables themselves. Blank means the default there too."""

    def test_the_desktop_server_listens_on_this_computer_only(self) -> None:
        # The server exits at import when the desktop node is enabled without a token.
        with patch.dict(os.environ, {"CONVEYOR_DESKTOP_AGENT_TOKEN": "test-token"}):
            from conveyor.entrypoints import desktop_agent_server as server

        for env in ({}, {"CONVEYOR_DESKTOP_AGENT_SERVER_HOST": ""}, {"CONVEYOR_DESKTOP_AGENT_SERVER_HOST": " "}):
            with self.subTest(env), patch.dict(os.environ, env), patch.object(server, "ThreadingHTTPServer") as opened:
                if not env:
                    os.environ.pop("CONVEYOR_DESKTOP_AGENT_SERVER_HOST", None)
                server.main()
                self.assertEqual(opened.call_args.args[0][0], "127.0.0.1")

    def test_folders_addresses_and_limits(self) -> None:
        from conveyor.core import voice_transcription, workers_state
        from conveyor.entrypoints import desktop_agent

        with patch.dict(os.environ, {"CODEX_MEMORY_ROOT": "", "CONVEYOR_CONTROL_PLANE_URL": "", "CONVEYOR_STT_MAX_BYTES": ""}):
            self.assertEqual(workers_state.get_state_path(None), Path("~/.codex/state/workers.json").expanduser())
            self.assertEqual(desktop_agent._control_plane_url(), "http://127.0.0.1:8766")
            self.assertEqual(voice_transcription.max_bytes(), voice_transcription.DEFAULT_MAX_BYTES)


class ExampleFileTests(unittest.TestCase):
    def test_the_code_reads_every_variable_in_the_example_file(self) -> None:
        names = set(re.findall(r"^#? ?([A-Z][A-Z0-9_]+)=", (REPO_ROOT / ".env.example").read_text("utf-8"), re.M))
        self.assertGreater(len(names), 100)
        found = subprocess.run(
            ["git", "grep", "-hoE", "[A-Z][A-Z0-9_]{3,}", "--", "*.py", "*.sh", "*.service", "*.yml", ":!tests"],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        )
        self.assertEqual(sorted(names - set(found.stdout.split())), [])


if __name__ == "__main__":
    unittest.main()
