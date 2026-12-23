"""Pi provider model catalog, env-key mapping, and models.json helpers."""
from __future__ import annotations

import os
import re
from typing import Any


# Env var NAME pi resolves from its own environment for each provider's API
# key (see pi's models.json ``apiKey`` entries, e.g. ``"apiKey":
# "STEPFUN_API_KEY"``). Only the mapped key of the selected provider is ever
# handed to the child process, so one provider's credential cannot leak into
# another provider's run.
PI_PROVIDER_KEY_ENV = {
    "deepseek": "DEEPSEEK_API_KEY",
    "stepfun": "STEPFUN_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "google": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "xai": "XAI_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}

# Operators may point Conveyor at a differently named key env var; anything
# that is not a valid env var name is ignored.
_PI_API_KEY_ENV_OVERRIDE = "CONVEYOR_PI_API_KEY_ENV"
_VALID_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


def pi_api_key_env(provider: str) -> str:
    """Env var name carrying the API key of ``provider`` for the Pi CLI."""
    override = (os.getenv(_PI_API_KEY_ENV_OVERRIDE) or "").strip()
    if _VALID_ENV_NAME.fullmatch(override):
        return override
    prov = (provider or "").strip().lower()
    mapped = PI_PROVIDER_KEY_ENV.get(prov)
    if mapped:
        return mapped
    slug = re.sub(r"[^A-Z0-9]+", "_", (prov or "").upper()).strip("_")
    return f"{slug}_API_KEY"

_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

_PI_PROVIDER_ID_MAX = 40


def sanitize_pi_provider_id(raw: str) -> str:
    """Canonical Pi provider id, or "" when the id cannot be represented.

    Separators, including underscores, become hyphens. The result is lowercase
    and at most 40 characters. Symbol-only and longer ids are refused: nothing
    is truncated, and no substitute id is invented.
    """
    cleaned = re.sub(r"[^a-z0-9-]+", "-", str(raw or "").strip().lower()).strip("-")
    if not cleaned or len(cleaned) > _PI_PROVIDER_ID_MAX:
        return ""
    return cleaned


def _unrepresentable_provider_error(raw: str) -> str:
    return (
        f"Pi 提供商 ID {raw!r} 不能写成 Pi 的提供商名。"
        "请使用 1 到 40 位字母、数字和连字符；下划线会写成连字符。"
        "过长的名称不会被截断，也不会改用别的提供商。"
    )


# MODELS keys from the pinned vendored Pi 1.5.0 catalog
# vendor/pi/node_modules/@earendil-works/pi-ai/dist/models.generated.js.
# stepfun is not in that catalog. minimax, minimax-cn, azure, and kimi-coding are.
# A provider in this set keeps Pi's built-in endpoint when none is configured.
PI_BUILTIN_PROVIDER_SNAPSHOT = frozenset({
    "amazon-bedrock",
    "ant-ling",
    "anthropic",
    "azure",
    "baseten",
    "cerebras",
    "cloudflare-ai-gateway",
    "cloudflare-workers-ai",
    "deepseek",
    "fireworks",
    "github-copilot",
    "google",
    "google-vertex",
    "groq",
    "huggingface",
    "kimi-coding",
    "meta",
    "minimax",
    "minimax-cn",
    "mistral",
    "moonshotai",
    "moonshotai-cn",
    "nvidia",
    "openai",
    "openai-codex",
    "opencode",
    "opencode-go",
    "openrouter",
    "qwen-token-plan",
    "qwen-token-plan-cn",
    "qwen-token-plan-individual",
    "radius",
    "together",
    "typesafe",
    "vercel-ai-gateway",
    "xai",
    "xiaomi",
    "xiaomi-token-plan-ams",
    "xiaomi-token-plan-cn",
    "xiaomi-token-plan-sgp",
    "zai",
    "zai-coding-cn",
})
PI_BUILTIN_PROVIDERS = PI_BUILTIN_PROVIDER_SNAPSHOT

# Conveyor wire_api tokens this bridge can put in models.json ``api``.
_PI_WIRE_API_ALIASES = {
    "responses": "openai-responses",
    "openai-responses": "openai-responses",
    "response": "openai-responses",
    "chat": "openai-completions",
    "openai-completions": "openai-completions",
    "completions": "openai-completions",
    "chat-completions": "openai-completions",
}


class PiProviderConfigError(RuntimeError):
    """Local Pi provider configuration cannot be launched. No network call."""


def pi_wire_api_name(wire_api: str, *, default: str = "openai-completions") -> str:
    """Map a Conveyor wire_api token to Pi's models.json ``api`` value.

    Only openai-completions and openai-responses (and their current aliases)
    are ready. Any other token, including ``openai-bogus``, is a configuration
    error. The saved operator value is not rewritten.
    """
    raw = str(wire_api or "").strip().lower().replace("_", "-")
    if not raw:
        return default
    mapped = _PI_WIRE_API_ALIASES.get(raw)
    if mapped:
        return mapped
    raise PiProviderConfigError(
        "CONVEYOR_PI_WIRE_API 无法识别。请使用 chat（openai-completions）或 responses（openai-responses）。"
    )


def _pi_env_ref(env_key: str) -> str:
    """models.json apiKey reference. Always ``$NAME``, never the secret."""
    name = str(env_key or "").strip()
    if name.startswith("$"):
        name = name[1:]
    if not _ENV_KEY_RE.fullmatch(name):
        raise PiProviderConfigError(
            f"Pi 密钥环境变量名 {env_key!r} 不合法。请使用类似 STEPFUN_API_KEY 的名称，不要写入密钥本身。"
        )
    return "$" + name


def build_pi_models_json(saved: dict[str, str]) -> dict[str, Any]:
    """models.json for Pi. Never contains the key; apiKey is ``$ENV_NAME`` for Pi 1.5.0."""
    model = str(saved.get("model") or "").strip()
    env_name = str(saved.get("env_key") or "")
    if env_name.startswith("$"):
        env_name = env_name[1:]
    provider: dict[str, Any] = {
        "baseUrl": str(saved.get("base_url") or "").strip(),
        "api": pi_wire_api_name(str(saved.get("wire_api") or "")),
        "apiKey": _pi_env_ref(env_name),
        "models": [{"id": model, "name": model}] if model else [],
    }
    provider_id = sanitize_pi_provider_id(saved["provider_id"])
    if not provider_id:
        raise PiProviderConfigError(_unrepresentable_provider_error(str(saved.get("provider_id") or "")))
    return {
        "providers": {
            provider_id: provider,
        }
    }


def normalize_pi_model(provider: str, raw_model: str) -> str:
    """Normalize the model name for the selected Pi provider.

    Only DeepSeek aliases are rewritten; every other provider's model name is
    passed through verbatim (possibly empty, in which case ``--model`` is
    omitted and pi picks its own default).
    """
    prov = (provider or "deepseek").strip().lower()
    model = (raw_model or "").strip()
    if prov == "deepseek":
        if model in {"", "deepseek-flash", "deepseek-chat", "deepseek-v3"}:
            return "deepseek-v4-flash"
        if model in {"deepseek-reasoner", "deepseek-r1", "deepseek-pro"}:
            return "deepseek-v4-pro"
    return model
