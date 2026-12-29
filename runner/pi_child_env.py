"""Pi child config directories and isolated child environment preparation."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from conveyor.core.pi_models import (
    PI_PROVIDER_KEY_ENV,
    PiProviderConfigError,
)
from conveyor.core.pi_provider import (
    PiProviderSelection,
)


_EMPTY_PI_MODELS_JSON = '{"providers": {}}\n'
_ISOLATED_PI_DIR_NAME = "isolated"


def pi_coding_agent_dir(settings: Any, models_json: str) -> Path:
    """Deterministic config directory for one non-secret selection.

    The digest covers the generated models.json (provider, endpoint, wire api,
    model, ``$ENV`` name). Key values are not part of the path.
    """
    root = getattr(settings, "codex_task_root", None)
    if root is None or not str(root).strip():
        raise PiProviderConfigError("没有任务目录（codex_task_root），无法写入 Pi 的 models.json。")
    digest = hashlib.sha256(models_json.encode("utf-8")).hexdigest()[:20]
    return Path(root) / "pi-agent" / digest


def write_pi_provider_config(settings: Any, models_json: str) -> Path:
    """Write a fresh models.json. Replaces a stale plain env name at this path."""
    directory = pi_coding_agent_dir(settings, models_json)
    directory.mkdir(parents=True, exist_ok=True)
    from conveyor.core.provider_config import _atomic_write
    _atomic_write(directory / "models.json", models_json, 0o600)
    return directory


def pi_isolated_agent_dir(settings: Any) -> Path:
    """Private config directory for a built-in run that has no custom bridge.

    This is not the legacy ``pi-agent/models.json`` path and not ``~/.pi/agent``.
    """
    root = getattr(settings, "codex_task_root", None)
    if root is None or not str(root).strip():
        raise PiProviderConfigError(
            "没有任务目录（codex_task_root），无法建立 Pi 的隔离配置。"
            "已停止，不会改用本机 ~/.pi/agent。"
        )
    return Path(root) / "pi-agent" / _ISOLATED_PI_DIR_NAME


def write_pi_isolated_config(settings: Any) -> Path:
    """Clean private Pi config: empty providers, no auth.json or settings.json.

    Pi 1.5.0 loads auth, settings, and models.json from ``PI_CODING_AGENT_DIR``
    and otherwise from ``~/.pi/agent``. An empty ``providers`` object adds no
    custom endpoint, so built-in catalog providers stay on their own endpoints.
    """
    directory = pi_isolated_agent_dir(settings)
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("auth.json", "settings.json"):
        path = directory / name
        if path.exists() or path.is_symlink():
            path.unlink()
    from conveyor.core.provider_config import _atomic_write
    _atomic_write(directory / "models.json", _EMPTY_PI_MODELS_JSON, 0o600)
    return directory


def prepare_pi_child_env(env: dict[str, str], settings: Any, selection: PiProviderSelection) -> PiProviderSelection:
    """Point ``env`` at one private config dir and inject only the chosen key.

    Every run sets ``PI_CODING_AGENT_DIR``, including built-in providers with
    no bridge. A bridge that cannot be written, or an isolation directory that
    cannot be written, raises. Callers must not fall back to ``~/.pi/agent``,
    a stale ``pi-agent/models.json``, or another provider.
    """
    if selection.config_error:
        raise PiProviderConfigError(selection.config_error)
    if selection.bridge_required:
        if not selection.models_json:
            raise PiProviderConfigError(
                f"Pi 提供商 {selection.provider} 需要 models.json，但没有生成配置。"
                "已停止，避免使用过期或别的提供商。"
            )
        try:
            directory = write_pi_provider_config(settings, selection.models_json)
        except PiProviderConfigError:
            raise
        except OSError as exc:
            raise PiProviderConfigError(
                f"无法写入 Pi 提供商 {selection.provider} 的 models.json（{exc}）。"
                "已停止，避免使用过期配置或改跑别的提供商。"
            ) from exc
    else:
        try:
            directory = write_pi_isolated_config(settings)
        except PiProviderConfigError:
            raise
        except OSError as exc:
            raise PiProviderConfigError(
                "无法写入 Pi 的隔离配置目录，已停止。"
                "不会改用本机 ~/.pi/agent，也不会加载已有的 pi-agent 配置。"
                f"（{exc}）"
            ) from exc
    env["PI_CODING_AGENT_DIR"] = str(directory)
    if selection.api_key:
        env[selection.api_key_env] = selection.api_key
    for other_key in set(PI_PROVIDER_KEY_ENV.values()) - {selection.api_key_env}:
        env.pop(other_key, None)
    env["PI_OFFLINE"] = "1"
    env["PI_TELEMETRY"] = "0"
    return selection
