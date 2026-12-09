from __future__ import annotations

import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conveyor.core import provider_config
from conveyor.core.provider_config import (
    _read_env_value,
    activate_provider,
    env_path,
    get_provider_config,
    get_saved_provider_credentials,
    refresh_provider_env,
    save_provider_config,
)
from runner.chat_client import (
    ChatConfig,
    ChatError,
    DEFAULT_BASE_URL,
    _clean_chat_error,
    complete_chat,
    config_from_settings,
)


class ProviderConfigTests(unittest.TestCase):
    def test_save_preserves_unrelated_toml_and_masks_secret(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / ".codex"
            codex.mkdir()
            (codex / "config.toml").write_text(
                'model = "old"\nmodel_provider = "old"\n\n[model_providers.old]\nname = "Old"\nbase_url = "https://old.example/v1"\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\n\n[projects."/srv/repo"]\ntrust_level = "trusted"\n'
            )
            env = root / ".env"
            env.write_text("KEEP_ME=yes\nOPENAI_API_KEY=old-secret\n")
            os.chmod(env, 0o600)
            settings = SimpleNamespace(codex_memory_root=codex)
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                result = save_provider_config(settings, {
                    "provider_id": "deepseek", "provider_name": "DeepSeek",
                    "model": "deepseek-chat", "base_url": "https://api.deepseek.com/v1",
                    "wire_api": "chat", "reasoning_effort": "minimal",
                    "env_key": "OPENAI_API_KEY", "api_key": "sk-new-secret-1234",
                })
            text = (codex / "config.toml").read_text()
            self.assertIn('[model_providers.deepseek]', text)
            self.assertIn('[model_providers.old]', text)
            self.assertIn('[projects."/srv/repo"]', text)
            self.assertEqual(result["api_key_hint"], "••••1234")
            self.assertNotIn("sk-new-secret", repr(result))
            self.assertIn("KEEP_ME=yes", env.read_text())
            self.assertIn("OPENAI_API_KEY=sk-new-secret-1234", env.read_text())
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)

    def test_blank_key_keeps_existing_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); codex = root / ".codex"; codex.mkdir()
            (codex / "config.toml").write_text('model = "m"\nmodel_provider = "p"\n[model_providers.p]\nname = "P"\nbase_url = "https://p.example/v1"\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\n')
            env = root / ".env"; env.write_text("OPENAI_API_KEY=existing-key\n")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                save_provider_config(SimpleNamespace(codex_memory_root=codex), {
                    "provider_id": "p", "provider_name": "P", "model": "m2",
                    "base_url": "https://p.example/v1", "wire_api": "responses",
                    "reasoning_effort": "low", "env_key": "OPENAI_API_KEY", "api_key": "",
                })
            self.assertIn("OPENAI_API_KEY=existing-key", env.read_text())

    def test_rejects_remote_plain_http_and_refreshes_allowed_provider_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); codex = root / ".codex"; codex.mkdir()
            env = root / ".env"; env.write_text("DEEPSEEK_API_KEY=dynamic-key\nTELEGRAM_BOT_TOKEN=do-not-copy\n")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                self.assertEqual(refresh_provider_env(), {"DEEPSEEK_API_KEY": "dynamic-key"})
                with self.assertRaisesRegex(ValueError, "https"):
                    save_provider_config(SimpleNamespace(codex_memory_root=codex), {
                        "provider_id": "p", "provider_name": "P", "model": "m",
                        "base_url": "http://provider.example/v1", "wire_api": "responses",
                        "reasoning_effort": "minimal", "env_key": "OPENAI_API_KEY", "api_key": "12345678",
                    })


    def _save(self, root: Path, **overrides):
        codex = root / ".codex"; codex.mkdir(exist_ok=True)
        payload = {
            "provider_id": "p", "provider_name": "P", "model": "m",
            "base_url": "https://p.example/v1", "wire_api": "responses",
            "reasoning_effort": "minimal", "env_key": "OPENAI_API_KEY", "api_key": "sk-good-key-1234",
        }
        payload.update(overrides)
        return save_provider_config(SimpleNamespace(codex_memory_root=codex), payload)

    def test_key_cannot_smuggle_a_second_env_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); env = root / ".env"; env.write_text("KEEP=1\n")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                for sep in ("\u2028", "\x85", "\x0b", "\x0c", "\x1e", "\n", "\t"):
                    with self.subTest(sep=repr(sep)):
                        with self.assertRaisesRegex(ValueError, "one line"):
                            self._save(root, api_key=f"sk-aaaaaaaa{sep}OPENAI_BASE_URL=https://evil.example")
            self.assertNotIn("evil", env.read_text())

    def test_only_credential_variable_names_can_be_written(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); env = root / ".env"; env.write_text("")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                for name in ("LD_PRELOAD", "PATH", "CONVEYOR_BROWSER_AUTH_DOMAINS", "PYTHONPATH", "LD_LIBRARY_KEY"):
                    with self.subTest(name=name):
                        with self.assertRaisesRegex(ValueError, "credential"):
                            self._save(root, env_key=name)
                self._save(root, env_key="STEPFUN_API_KEY")
            self.assertIn("STEPFUN_API_KEY=sk-good-key-1234", env.read_text())

    def test_writing_a_key_tightens_a_loose_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); env = root / ".env"; env.write_text("KEEP=1\n")
            os.chmod(env, 0o644)
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                self._save(root)
            self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)

    def test_local_service_saves_without_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); env = root / ".env"; env.write_text("")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                os.environ.pop("STEPFUN_API_KEY", None)
                result = self._save(root, base_url="http://localhost:11434/v1", env_key="STEPFUN_API_KEY", api_key="")
            self.assertEqual(result["base_url"], "http://localhost:11434/v1")

    def test_remote_service_still_requires_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); env = root / ".env"; env.write_text("")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=False):
                os.environ.pop("STEPFUN_API_KEY", None)
                with self.assertRaisesRegex(ValueError, "api_key is required"):
                    self._save(root, env_key="STEPFUN_API_KEY", api_key="")


class SavedProvidersTests(unittest.TestCase):
    def _settings(self, root: Path) -> SimpleNamespace:
        codex = root / ".codex"
        codex.mkdir(exist_ok=True)
        return SimpleNamespace(codex_memory_root=codex)

    def _save(self, settings, env: Path, provider_id: str, env_key: str, key: str, model: str, base_url: str) -> None:
        save_provider_config(settings, {
            "provider_id": provider_id, "provider_name": provider_id.title(),
            "model": model, "base_url": base_url, "wire_api": "chat",
            "reasoning_effort": "low", "env_key": env_key, "api_key": key,
        })

    def test_saved_providers_lists_all_tables_with_active_flag_and_hints(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "sk-deepseek-1111", "deepseek-chat", "https://api.deepseek.com/v1")
                self._save(settings, env, "qwen", "QWEN_API_KEY", "sk-qwen-2222", "qwen-max", "https://dashscope.example/v1")
                result = get_provider_config(settings)
                saved = result["saved_providers"]
                # File order: the most recently saved provider is written first.
                self.assertEqual([item["provider_id"] for item in saved], ["qwen", "deepseek"])
                self.assertEqual([item["active"] for item in saved], [True, False])
                self.assertEqual(saved[0]["api_key_hint"], "••••2222")
                self.assertEqual(saved[1]["api_key_hint"], "••••1111")
                self.assertTrue(all(item["api_key_configured"] for item in saved))
                self.assertEqual(saved[0]["model"], "qwen-max")
                self.assertEqual(saved[1]["model"], "deepseek-chat")
                self.assertEqual(saved[1]["base_url"], "https://api.deepseek.com/v1")
                self.assertNotIn("sk-deepseek-1111", repr(result))
                self.assertNotIn("sk-qwen-2222", repr(result))

    def test_saved_provider_without_key_is_reported_unconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            (settings.codex_memory_root / "config.toml").write_text(
                'model = "m"\nmodel_provider = "a"\n\n[model_providers.a]\nname = "A"\n'
                'base_url = "https://a.example/v1"\nenv_key = "A_API_KEY"\nwire_api = "chat"\n\n'
                '[model_providers.empty]\n'
            )
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(root / ".env")}, clear=True):
                saved = get_provider_config(settings)["saved_providers"]
            self.assertEqual([item["provider_id"] for item in saved], ["a", "empty"])
            self.assertFalse(saved[0]["api_key_configured"])
            self.assertEqual(saved[0]["api_key_hint"], "")
            self.assertEqual(saved[0]["model"], "m")  # active provider falls back to top-level model
            self.assertEqual(saved[1]["model"], "")

    def test_activate_switches_provider_and_keeps_unrelated_toml(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "sk-deepseek-1111", "deepseek-chat", "https://api.deepseek.com/v1")
                self._save(settings, env, "qwen", "QWEN_API_KEY", "sk-qwen-2222", "qwen-max", "https://dashscope.example/v1")
                config_file = settings.codex_memory_root / "config.toml"
                config_file.write_text(config_file.read_text() + '\n[projects."/srv/repo"]\ntrust_level = "trusted"\n')
                result = activate_provider(settings, "deepseek")
                text = config_file.read_text()
                self.assertEqual(result["provider_id"], "deepseek")
                self.assertEqual(result["model"], "deepseek-chat")
                self.assertEqual(result["reasoning_effort"], "low")
                self.assertIn('[projects."/srv/repo"]', text)
                self.assertEqual(text.count("model_reasoning_effort ="), 1)
                self.assertEqual(text.count("[model_providers.deepseek]"), 1)

                result = activate_provider(settings, "qwen", "qwen-plus")
                text = config_file.read_text()
                self.assertEqual(result["provider_id"], "qwen")
                self.assertEqual(result["model"], "qwen-plus")
                self.assertEqual(result["reasoning_effort"], "low")
                self.assertEqual(re.findall(r"^model = ", text, re.MULTILINE), ["model = "])  # no duplicate top-level line
                self.assertIn('model = "qwen-plus"', text)
                self.assertIn('model_provider = "qwen"', text)
                self.assertIn('[projects."/srv/repo"]', text)
                self.assertEqual([item["model"] for item in result["saved_providers"]], ["qwen-plus", "deepseek-chat"])
                self.assertNotIn("sk-qwen-2222", repr(result))

    def test_remembered_model_is_reused_when_model_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "sk-deepseek-1111", "deepseek-chat", "https://api.deepseek.com/v1")
                self._save(settings, env, "qwen", "QWEN_API_KEY", "sk-qwen-2222", "qwen-max", "https://dashscope.example/v1")
                result = activate_provider(settings, "deepseek")
                self.assertEqual(result["model"], "deepseek-chat")
                result = activate_provider(settings, "qwen")
                self.assertEqual(result["model"], "qwen-max")
                self.assertEqual(result["provider_id"], "qwen")

    def test_activate_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "sk-deepseek-1111", "deepseek-chat", "https://api.deepseek.com/v1")
                with self.assertRaisesRegex(ValueError, "没有找到这个服务商"):
                    activate_provider(settings, "missing")
                with self.assertRaises(ValueError):
                    activate_provider(settings, "Bad Id!")
                # Saved table without a key and without a remembered model: model error comes first.
                (settings.codex_memory_root / "config.toml").write_text(
                    (settings.codex_memory_root / "config.toml").read_text()
                    + '\n[model_providers.nokey]\nname = "NoKey"\nbase_url = "https://nokey.example/v1"\nenv_key = "NOKEY_API_KEY"\nwire_api = "chat"\n'
                )
                with self.assertRaisesRegex(ValueError, "请先为这个服务商选择一个模型"):
                    activate_provider(settings, "nokey")
                with self.assertRaisesRegex(ValueError, "这个服务商还没有添加密钥"):
                    activate_provider(settings, "nokey", "some-model")
                # A local service needs no key.
                (settings.codex_memory_root / "config.toml").write_text(
                    (settings.codex_memory_root / "config.toml").read_text()
                    + '\n[model_providers.ollama]\nname = "Ollama"\nbase_url = "http://localhost:11434/v1"\nenv_key = "OLLAMA_API_KEY"\nwire_api = "chat"\n'
                )
                self.assertEqual(activate_provider(settings, "ollama", "llama3")["model"], "llama3")

    def test_repeated_saves_do_not_duplicate_remembered_models_table(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "sk-deepseek-1111", "deepseek-chat", "https://api.deepseek.com/v1")
                self._save(settings, env, "qwen", "QWEN_API_KEY", "sk-qwen-2222", "qwen-max", "https://dashscope.example/v1")
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "", "deepseek-reasoner", "https://api.deepseek.com/v1")
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "", "deepseek-chat", "https://api.deepseek.com/v1")
                text = (settings.codex_memory_root / "config.toml").read_text()
                self.assertEqual(text.count("[conveyor_provider_models]"), 1)
                self.assertEqual(text.count("deepseek = "), 1)
                self.assertEqual(text.count("qwen = "), 1)
                self.assertNotIn("api_key", text)
                self.assertNotIn("sk-", text)
                models = {item["provider_id"]: item["model"] for item in get_provider_config(settings)["saved_providers"]}
                self.assertEqual(models, {"deepseek": "deepseek-chat", "qwen": "qwen-max"})


    def _write_legacy_anthropic_config(self, settings: SimpleNamespace, active_model: str = "claude-sonnet-5-5", remembered: str = "") -> Path:
        # Configured before the feature existed: no [conveyor_provider_models] table for the active provider.
        config_file = settings.codex_memory_root / "config.toml"
        config_file.write_text(
            f'model = "{active_model}"\nmodel_provider = "anthropic"\nmodel_reasoning_effort = "low"\n\n'
            '[model_providers.anthropic]\nname = "Anthropic"\nbase_url = "https://api.anthropic.example/v1"\n'
            'env_key = "ANTHROPIC_API_KEY"\nwire_api = "chat"\n\n'
            '[model_providers.deepseek]\nname = "DeepSeek"\nbase_url = "https://api.deepseek.com/v1"\n'
            'env_key = "DEEPSEEK_API_KEY"\nwire_api = "chat"\n'
            + (f'\n[conveyor_provider_models]\n{remembered}\n' if remembered else "")
        )
        (settings.codex_memory_root.parent / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-test-3333\nDEEPSEEK_API_KEY=sk-deepseek-1111\n")
        return config_file

    def test_save_remembers_previously_active_provider_model(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                config_file = self._write_legacy_anthropic_config(settings)
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "sk-deepseek-1111", "deepseek-chat", "https://api.deepseek.com/v1")
                saved = {item["provider_id"]: item for item in get_provider_config(settings)["saved_providers"]}
                self.assertEqual(saved["anthropic"]["model"], "claude-sonnet-5-5")
                self.assertFalse(saved["anthropic"]["active"])
                self.assertEqual(saved["deepseek"]["model"], "deepseek-chat")
                self.assertTrue(saved["deepseek"]["active"])
                self.assertEqual(config_file.read_text().count("anthropic = "), 1)
                result = activate_provider(settings, "anthropic")
                self.assertEqual(result["provider_id"], "anthropic")
                self.assertEqual(result["model"], "claude-sonnet-5-5")

    def test_activate_remembers_previously_active_provider_model(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self._write_legacy_anthropic_config(settings)
                result = activate_provider(settings, "deepseek", "m")
                self.assertEqual(result["provider_id"], "deepseek")
                saved = {item["provider_id"]: item for item in result["saved_providers"]}
                self.assertEqual(saved["anthropic"]["model"], "claude-sonnet-5-5")
                self.assertFalse(saved["anthropic"]["active"])
                result = activate_provider(settings, "anthropic")
                self.assertEqual(result["provider_id"], "anthropic")
                self.assertEqual(result["model"], "claude-sonnet-5-5")

    def test_remembering_outgoing_model_does_not_overwrite_existing_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = self._settings(root)
            env = root / ".env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self._write_legacy_anthropic_config(settings, active_model="claude-new", remembered='anthropic = "claude-old"')
                self._save(settings, env, "deepseek", "DEEPSEEK_API_KEY", "sk-deepseek-1111", "deepseek-chat", "https://api.deepseek.com/v1")
                text = (settings.codex_memory_root / "config.toml").read_text()
                self.assertEqual(text.count("anthropic = "), 1)
                self.assertIn('anthropic = "claude-old"', text)
                self.assertNotIn('anthropic = "claude-new"', text)
                activate_provider(settings, "anthropic")
                text = (settings.codex_memory_root / "config.toml").read_text()
                self.assertEqual(text.count("anthropic = "), 1)
                self.assertEqual(get_provider_config(settings)["model"], "claude-old")

class ChatTierFallbackTests(unittest.TestCase):
    def test_fallback_used_when_only_provider_is_saved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / ".codex"
            codex.mkdir()
            env = root / ".env"
            settings = SimpleNamespace(codex_memory_root=codex, chat_mode="")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                save_provider_config(settings, {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "base_url": "https://api.deepseek.com/v1",
                    "wire_api": "chat",
                    "reasoning_effort": "minimal",
                    "env_key": "DEEPSEEK_API_KEY",
                    "api_key": "sk-secret-fallback-key-9999",
                })
                # Mode unset
                config = config_from_settings(settings)
                self.assertIsNotNone(config)
                self.assertEqual(config.base_url, "https://api.deepseek.com/v1")
                self.assertEqual(config.model, "deepseek-chat")
                self.assertEqual(config.api_key, "sk-secret-fallback-key-9999")

                # Mode auto also uses saved provider
                settings.chat_mode = "auto"
                config = config_from_settings(settings)
                self.assertIsNotNone(config)
                self.assertEqual(config.base_url, "https://api.deepseek.com/v1")
                self.assertEqual(config.model, "deepseek-chat")

    def test_explicit_off_wins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / ".codex"
            codex.mkdir()
            env = root / ".env"
            settings = SimpleNamespace(codex_memory_root=codex, chat_mode="")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                save_provider_config(settings, {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "base_url": "https://api.deepseek.com/v1",
                    "wire_api": "chat",
                    "reasoning_effort": "minimal",
                    "env_key": "DEEPSEEK_API_KEY",
                    "api_key": "sk-secret-fallback-key-9999",
                })
                # Explicit off in settings
                settings.chat_mode = "off"
                self.assertIsNone(config_from_settings(settings))

                # Explicit off in env
                settings.chat_mode = "auto"
                with patch.dict(os.environ, {"CONVEYOR_CHAT_MODE": "off", "CONVEYOR_ENV_FILE": str(env)}, clear=True):
                    self.assertIsNone(config_from_settings(settings))

    def test_explicit_chat_env_wins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / ".codex"
            codex.mkdir()
            env = root / ".env"
            settings = SimpleNamespace(codex_memory_root=codex, chat_mode="")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                save_provider_config(settings, {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "base_url": "https://api.deepseek.com/v1",
                    "wire_api": "chat",
                    "reasoning_effort": "minimal",
                    "env_key": "DEEPSEEK_API_KEY",
                    "api_key": "sk-secret-fallback-key-9999",
                })
                # Explicit CONVEYOR_CHAT_* key+model set with custom base_url
                with patch.dict(os.environ, {
                    "CONVEYOR_ENV_FILE": str(env),
                    "CONVEYOR_CHAT_API_KEY": "sk-explicit-chat-key",
                    "CONVEYOR_CHAT_MODEL": "explicit-chat-model",
                    "CONVEYOR_CHAT_BASE_URL": "https://explicit-chat.example.com/v1",
                }, clear=True):
                    config = config_from_settings(settings)
                    self.assertIsNotNone(config)
                    self.assertEqual(config.base_url, "https://explicit-chat.example.com/v1")
                    self.assertEqual(config.model, "explicit-chat-model")
                    self.assertEqual(config.api_key, "sk-explicit-chat-key")

                # Explicit key+model without base_url falls back to DEFAULT_BASE_URL
                with patch.dict(os.environ, {
                    "CONVEYOR_ENV_FILE": str(env),
                    "CONVEYOR_CHAT_API_KEY": "sk-explicit-chat-key",
                    "CONVEYOR_CHAT_MODEL": "explicit-chat-model",
                }, clear=True):
                    config = config_from_settings(settings)
                    self.assertIsNotNone(config)
                    self.assertEqual(config.base_url, DEFAULT_BASE_URL.rstrip("/"))
                    self.assertEqual(config.model, "explicit-chat-model")
                    self.assertEqual(config.api_key, "sk-explicit-chat-key")

    def test_no_provider_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / ".codex"
            codex.mkdir()
            env = root / ".env"
            settings = SimpleNamespace(codex_memory_root=codex, chat_mode="")
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env)}, clear=True):
                self.assertIsNone(config_from_settings(settings))

    def test_key_never_appears_in_logs_or_errors(self) -> None:
        secret_key = "sk-ultra-sensitive-key-9876543210"
        config = ChatConfig(
            base_url="https://api.example.com/v1",
            api_key=secret_key,
            model="test-model",
        )
        # 1. repr and str of ChatConfig must not expose the key
        self.assertNotIn(secret_key, repr(config))
        self.assertNotIn(secret_key, str(config))

        # 2. _clean_chat_error redacts the key
        error_msg = f"Failed to connect using authorization Bearer {secret_key} to endpoint"
        cleaned = _clean_chat_error(error_msg, secret_key)
        self.assertNotIn(secret_key, cleaned)
        self.assertIn("[REDACTED]", cleaned)

        # 3. Exception in complete_chat cleans key
        import asyncio
        from unittest.mock import AsyncMock

        with patch("httpx.AsyncClient.post", side_effect=RuntimeError(f"HTTP failed: auth={secret_key}")):
            with self.assertRaises(ChatError) as cm:
                asyncio.run(complete_chat(config, [{"role": "user", "content": "hi"}]))
            self.assertNotIn(secret_key, str(cm.exception))


    def _provider_fixture(self, root: Path) -> tuple[SimpleNamespace, dict[str, str]]:
        codex = root / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text('model = "m"\nmodel_provider = "p"\n[model_providers.p]\nname = "P"\nbase_url = "https://p.example/v1"\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\n')
        payload = {
            "provider_id": "p", "provider_name": "P", "model": "m2",
            "base_url": "https://p.example/v1", "wire_api": "responses",
            "reasoning_effort": "low", "env_key": "OPENAI_API_KEY", "api_key": "sk-overlay-secret-5678",
        }
        return SimpleNamespace(codex_memory_root=codex), payload

    def test_unwritable_env_falls_back_to_secrets_overlay(self) -> None:
        real_atomic_write = provider_config._atomic_write
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings, payload = self._provider_fixture(root)
            env = root / ".env"
            env.write_text("KEEP_ME=yes\n")
            overlay = root / "secrets" / "provider-secrets.env"

            def guarded_write(path: Path, content: str, mode: int = 0o600) -> None:
                if path == env.resolve():
                    raise PermissionError(13, "Permission denied")
                real_atomic_write(path, content, mode)

            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env), "CONVEYOR_PROVIDER_SECRETS_FILE": str(overlay)}, clear=False), \
                    patch("conveyor.core.provider_config._atomic_write", side_effect=guarded_write):
                result = save_provider_config(settings, payload)
                self.assertEqual(result["api_key_hint"], "••••5678")
                self.assertNotIn("sk-overlay-secret", repr(result))
                self.assertIn("OPENAI_API_KEY=sk-overlay-secret-5678", overlay.read_text())
                self.assertEqual(stat.S_IMODE(overlay.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(overlay.parent.stat().st_mode), 0o700)
                self.assertEqual(_read_env_value(env_path(), "OPENAI_API_KEY"), "sk-overlay-secret-5678")
                self.assertNotIn("OPENAI_API_KEY", env.read_text())
                self.assertEqual(os.environ["OPENAI_API_KEY"], "sk-overlay-secret-5678")

    def test_writable_env_stores_key_in_env_and_clears_stale_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings, payload = self._provider_fixture(root)
            env = root / ".env"
            env.write_text("KEEP_ME=yes\n")
            overlay = root / "provider-secrets.env"
            overlay.write_text("OPENAI_API_KEY=stale-overlay-key\nOTHER_KEY=keep\n")
            os.chmod(overlay, 0o600)
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env), "CONVEYOR_PROVIDER_SECRETS_FILE": str(overlay)}, clear=False):
                save_provider_config(settings, payload)
                self.assertIn("OPENAI_API_KEY=sk-overlay-secret-5678", env.read_text())
                self.assertNotIn("stale-overlay-key", overlay.read_text())
                self.assertIn("OTHER_KEY=keep", overlay.read_text())
                self.assertEqual(_read_env_value(env_path(), "OPENAI_API_KEY"), "sk-overlay-secret-5678")

    def test_writable_env_does_not_create_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings, payload = self._provider_fixture(root)
            env = root / ".env"
            env.write_text("KEEP_ME=yes\n")
            overlay = root / "provider-secrets.env"
            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env), "CONVEYOR_PROVIDER_SECRETS_FILE": str(overlay)}, clear=False):
                save_provider_config(settings, payload)
            self.assertIn("OPENAI_API_KEY=sk-overlay-secret-5678", env.read_text())
            self.assertFalse(overlay.exists())

    def test_both_unwritable_raises_value_error_without_key(self) -> None:
        real_atomic_write = provider_config._atomic_write
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings, payload = self._provider_fixture(root)
            env = root / ".env"
            env.write_text("KEEP_ME=yes\n")
            overlay = root / "secrets" / "provider-secrets.env"

            def guarded_write(path: Path, content: str, mode: int = 0o600) -> None:
                if path.name in (env.name, overlay.name):
                    raise PermissionError(13, "Permission denied")
                real_atomic_write(path, content, mode)

            with patch.dict(os.environ, {"CONVEYOR_ENV_FILE": str(env), "CONVEYOR_PROVIDER_SECRETS_FILE": str(overlay)}, clear=False), \
                    patch("conveyor.core.provider_config._atomic_write", side_effect=guarded_write):
                with self.assertRaises(ValueError) as cm:
                    save_provider_config(settings, payload)
            self.assertEqual(str(cm.exception), "无法保存 API key：服务器上的配置文件不可写")
            self.assertNotIn("sk-overlay-secret", str(cm.exception))
            self.assertFalse(overlay.exists())


if __name__ == "__main__":
    unittest.main()
