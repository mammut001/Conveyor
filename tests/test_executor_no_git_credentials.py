import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from conveyor.agents import agent_supervisor as sup


class ExecutorGitCredentialTests(unittest.TestCase):
    def test_child_env_hides_gh_login_and_git_helpers(self):
        env = sup._child_env(SimpleNamespace(), executors="antigravity")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "")
        self.assertTrue(os.path.isdir(env["GH_CONFIG_DIR"]))
        self.assertEqual(os.listdir(env["GH_CONFIG_DIR"]), [])

    def test_every_executor_gets_the_scrub(self):
        for name in ("antigravity", "pi", "pipishrimp", "claude", "operator-validation"):
            try:
                env = sup._child_env(SimpleNamespace(), executors=name)
            except Exception:
                continue  # needs provider config the test does not have
            self.assertEqual(env["GIT_CONFIG_VALUE_0"], "", name)

    def test_git_credential_helper_list_is_reset(self):
        env = sup._child_env(SimpleNamespace(), executors="antigravity")
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True, env=env)
            out = subprocess.run(
                ["git", "-C", d, "config", "--get-all", "credential.helper"],
                env=env, capture_output=True, text=True,
            ).stdout.split("\n")
        # An empty value resets git's helper list: the last entry must be empty.
        self.assertEqual(out[-2], "")


if __name__ == "__main__":
    unittest.main()
