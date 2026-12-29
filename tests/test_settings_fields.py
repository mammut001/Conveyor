"""Settings: secrets are not printed."""
from __future__ import annotations

import dataclasses
import os
import re
import tempfile
import unittest
from unittest.mock import patch

from conveyor.core import config
from conveyor.core.config import SENSITIVE_FIELDS, Settings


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


if __name__ == "__main__":
    unittest.main()
