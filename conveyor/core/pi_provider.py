"""Pi provider resolution, saved/chat-bridge selection, and local readiness."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from conveyor.core.pi_models import (
    PI_BUILTIN_PROVIDERS,
    PiProviderConfigError,
    _ENV_KEY_RE,
    _PI_API_KEY_ENV_OVERRIDE,
    _VALID_ENV_NAME,
    _unrepresentable_provider_error,
    build_pi_models_json,
    normalize_pi_model,
    pi_api_key_env,
    sanitize_pi_provider_id,
)


# Registrable domains that identify a provider. A chat base URL matches only
# when its host is exactly one of these or a subdomain of one. No endpoint is
# invented, and a provider missing from this map never matches by name.
_CANONICAL_PROVIDER_DOMAINS = {
    "stepfun": ("stepfun.com", "stepfun.ai"),
}

# Pi has no provider of its own on a fresh install, and the first-run promise is
# 「内置 Pi 只要配好模型就能用」. When 模型设置 holds a chat model (an
# OpenAI-compatible endpoint + model name + key) and Pi has no configuration of
# its own, Pi runs that chat model as a WHOLE: one generated provider whose
# endpoint, model name, wire api and key all come from that same chat source.
# A model name from one source is never combined with an endpoint from another
# (that mixing sent the chat model name to DeepSeek and came back 401).
PI_CHAT_BRIDGE_PROVIDER = "conveyor-chat"
# Env var name Pi resolves for the bridged key: the very variable the chat tier
# already reads, so no new credential name appears in models.json and
# ``prepare_pi_child_env`` hands the child exactly this one key.
PI_CHAT_BRIDGE_KEY_ENV = "CONVEYOR_CHAT_API_KEY"


@dataclass(frozen=True)
class PiProviderSelection:
    """Resolved Pi provider/model/credential for one child run.

    Follows Conveyor's precedence: explicit ``CONVEYOR_PI_*`` (or
    ``settings.pi_*``) wins; otherwise the saved 模型设置 provider is bridged
    (``models_json`` is set); otherwise the chat model is bridged as a whole
    (``chat_bridge``); otherwise Pi's own default. Exactly one provider key is
    named in ``api_key_env``; the caller must hand only that key to the
    child and strip every other name in ``PI_PROVIDER_KEY_ENV``.
    """
    provider: str                  # --provider value (always non-empty)
    model: str                     # --model value ("" means omit it)
    api_key_env: str               # env var name carrying the single key
    api_key: str                   # resolved key value ("" when none)
    models_json: str | None        # models.json content to bridge, or None
    bridge_required: bool = False  # custom/explicit endpoint must be written
    config_error: str = ""         # actionable local error; empty when launchable
    chat_bridge: bool = False      # endpoint+model+key all from the chat tier


def pi_provider_id(settings: Any) -> str:
    """Pi provider id from CONVEYOR_PI_PROVIDER / settings.pi_provider."""
    return str(
        os.getenv("CONVEYOR_PI_PROVIDER")
        or getattr(settings, "pi_provider", "")
        or "deepseek"
    ).strip().lower() or "deepseek"


def pi_model_raw(settings: Any, *, default_model: str = "deepseek-v4-flash",
                 chat_model: bool = True) -> str:
    """Raw (un-normalized) Pi model name from CONVEYOR_PI_MODEL / settings.

    ``chat_model=False`` drops the chat-tier fallback (used by the Supervisor,
    whose precedence is explicit CONVEYOR_PI_* > saved 模型设置 > chat-model
    bridge > Pi default). The chat model still reaches the Supervisor through
    the chat-model bridge (``pi_chat_bridge``), which takes endpoint, model
    name and key together; this fallback alone never pairs a chat model name
    with another provider's endpoint. ``default_model`` is the terminal
    fallback; pass "" so ``--model`` is omitted and Pi picks its own default.
    """
    raw = os.getenv("CONVEYOR_PI_MODEL") or getattr(settings, "pi_model", "")
    if chat_model:
        raw = raw or getattr(settings, "chat_model", "")
    return str(raw or default_model).strip()


def read_pi_console_secret(settings: Any, key: str) -> str:
    """Read one provider key from the Web Console secret store.

    Mirrors ``subprocess_env.build_child_env``'s use of the secrets file so an
    operator-stored key still reaches pi under credential isolation. Never
    logs or returns anything but the value; failures are silent.
    """
    try:
        from conveyor.core.secret_store import path_for, read_secret
        secrets_path = getattr(settings, "secrets_file", None)
        if secrets_path is None and getattr(settings, "codex_memory_root", None) is not None:
            secrets_path = path_for(settings)
        if secrets_path is None:
            return ""
        stored = read_secret(secrets_path, key)
    except Exception:
        return ""
    return stored.strip() if isinstance(stored, str) else ""


def pi_explicit_provider_config(settings: Any) -> bool:
    """True when CONVEYOR_PI_PROVIDER/MODEL or settings.pi_provider/model is set."""
    return any(
        str(value or "").strip()
        for value in (
            os.getenv("CONVEYOR_PI_PROVIDER"),
            os.getenv("CONVEYOR_PI_MODEL"),
            getattr(settings, "pi_provider", ""),
            getattr(settings, "pi_model", ""),
        )
    )


def pi_saved_provider(settings: Any) -> dict[str, str] | None:
    """Saved 模型设置 provider to bridge into Pi, unless explicit config exists."""
    if pi_explicit_provider_config(settings):
        return None
    from conveyor.core.provider_config import get_saved_provider
    saved = get_saved_provider(settings)
    if saved is None or not _ENV_KEY_RE.fullmatch(saved.get("env_key", "")):
        return None
    return saved


def _provider_ids_match(left: str, right: str) -> bool:
    a = sanitize_pi_provider_id(left)
    b = sanitize_pi_provider_id(right)
    return bool(a) and a == b and a != "conveyor"


def _valid_base_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and not parsed.username and not parsed.password


def _explicit_pi_base_url(settings: Any) -> str:
    return str(
        os.getenv("CONVEYOR_PI_BASE_URL")
        or getattr(settings, "pi_base_url", "")
        or getattr(settings, "conveyor_pi_base_url", "")
        or ""
    ).strip().rstrip("/")


def _explicit_wire_override(settings: Any) -> str:
    return str(
        os.getenv("CONVEYOR_PI_WIRE_API")
        or os.getenv("PI_WIRE_API")
        or getattr(settings, "pi_wire_api", "")
        or ""
    ).strip()


def _saved_provider_record(settings: Any) -> dict[str, str] | None:
    """Saved 模型设置 metadata for the active provider, even when the key is absent.

    Unlike ``get_saved_provider`` this does not hide the endpoint when the key
    is missing, and it never contacts the provider. The key is included only
    when it is already in the environment or the provider env file.
    """
    try:
        from conveyor.core.provider_config import (
            _parse_simple_config,
            _read_env_value,
            config_path,
            env_path,
        )
        path = config_path(settings)
        if not path.exists():
            return None
        top, providers = _parse_simple_config(path.read_text(encoding="utf-8", errors="replace"))
        provider_id = str(top.get("model_provider") or "").strip()
        provider = providers.get(provider_id, {})
        base_url = str(provider.get("base_url") or "").strip().rstrip("/")
        if not provider_id or not base_url:
            return None
        env_key = str(provider.get("env_key") or "").strip()
        secret = ""
        if _ENV_KEY_RE.fullmatch(env_key):
            secret = str(os.getenv(env_key) or _read_env_value(env_path(), env_key) or "").strip()
        else:
            env_key = ""
        return {
            "provider_id": provider_id,
            "provider_name": str(provider.get("name") or provider_id),
            "base_url": base_url,
            "model": str(top.get("model") or "").strip(),
            "wire_api": str(provider.get("wire_api") or "responses").strip().lower(),
            "env_key": env_key,
            "api_key": secret,
        }
    except Exception:
        return None


def _host_is_canonical_provider(provider: str, hostname: str) -> bool:
    """True when ``hostname`` is the provider's domain or a subdomain of it."""
    host = str(hostname or "").strip().lower().rstrip(".")
    domains = _CANONICAL_PROVIDER_DOMAINS.get(sanitize_pi_provider_id(provider))
    if not host or not domains or any(sep in host for sep in ("/", "\\", " ", "@")):
        return False
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _chat_endpoint(settings: Any) -> str:
    """模型设置 chat base URL (``CONVEYOR_CHAT_BASE_URL`` / ``settings.chat_base_url``)."""
    return str(
        os.getenv("CONVEYOR_CHAT_BASE_URL")
        or getattr(settings, "chat_base_url", "")
        or getattr(settings, "conveyor_chat_base_url", "")
        or os.getenv("MINIMAX_BASE_URL")
        or ""
    ).strip().rstrip("/")


def _chat_model_name(settings: Any) -> str:
    """模型设置 chat model name (``CONVEYOR_CHAT_MODEL`` / ``settings.chat_model``)."""
    return str(
        os.getenv("CONVEYOR_CHAT_MODEL")
        or getattr(settings, "chat_model", "")
        or getattr(settings, "conveyor_chat_model", "")
        or os.getenv("MINIMAX_CHAT_MODEL")
        or ""
    ).strip()


def _chat_api_key(settings: Any) -> str:
    """模型设置 chat key. Never logged; only ever handed to a child process."""
    return str(
        os.getenv("CONVEYOR_CHAT_API_KEY")
        or getattr(settings, "chat_api_key", "")
        or getattr(settings, "conveyor_chat_api_key", "")
        or os.getenv("MINIMAX_API_KEY")
        or ""
    ).strip()


def chat_bridge_provider_name(model: str) -> str:
    """Chinese label for the UI: Pi runs the very model the chat uses."""
    name = str(model or "").strip()
    return f"和对话用同一个模型（{name}）" if name else "和对话用同一个模型"


def pi_chat_bridge(settings: Any) -> dict[str, str] | None:
    """模型设置 chat tier as one whole Pi provider, or None when unusable.

    Endpoint, model name, wire api and key are read from the same chat source,
    so a chat model name is never sent to another provider's endpoint (the
    live failure: chat model ``fake-model`` on a custom endpoint was sent to
    DeepSeek and came back 401). Returns None when the endpoint is missing or
    not a valid http(s) URL, or when no chat model is configured: no endpoint
    and no model name is invented, and Pi keeps its own default instead.
    """
    base_url = _chat_endpoint(settings)
    if not base_url or not _valid_base_url(base_url):
        return None
    model = _chat_model_name(settings)
    if not model:
        return None
    return {
        "provider_id": PI_CHAT_BRIDGE_PROVIDER,
        "base_url": base_url,
        "model": model,
        "wire_api": "chat",
        "env_key": PI_CHAT_BRIDGE_KEY_ENV,
        "api_key": _chat_api_key(settings),
    }


def _matching_chat_endpoint(settings: Any, provider: str) -> tuple[str, str] | None:
    """Chat base URL only when its host is that provider's canonical domain.

    Matching is a DNS-label boundary (``api.stepfun.com``, ``api.stepfun.ai``).
    A provider name inside an unrelated host (``notstepfun.example``,
    ``evil-stepfun.example``) is not a match, and a provider with no canonical
    domain never matches a host substring. Otherwise the caller must use
    ``CONVEYOR_PI_BASE_URL`` or saved metadata for the same provider. No
    endpoint is invented. Wire API for this chat bridge stays openai-completions
    unless the operator set an explicit wire override.
    """
    raw = _chat_endpoint(settings)
    if not raw or not _valid_base_url(raw):
        return None
    if not _host_is_canonical_provider(provider, urlparse(raw).hostname or ""):
        return None
    return raw, _chat_api_key(settings)


def _dump_models_json(provider_id: str, base_url: str, model: str, wire_api: str, env_key: str) -> str:
    return json.dumps(
        build_pi_models_json({
            "provider_id": provider_id,
            "base_url": base_url,
            "model": model,
            "wire_api": wire_api,
            "env_key": env_key,
        }),
        ensure_ascii=False,
        indent=2,
    ) + "\n"


def _selection_from_saved(saved: dict[str, str], settings: Any) -> PiProviderSelection:
    wire = _explicit_wire_override(settings) or saved.get("wire_api") or "chat"
    try:
        models_json = _dump_models_json(
            saved["provider_id"], saved["base_url"], saved.get("model") or "", wire, saved["env_key"],
        )
    except PiProviderConfigError as exc:
        return PiProviderSelection(
            provider=sanitize_pi_provider_id(saved["provider_id"]),
            model=saved.get("model") or "",
            api_key_env=saved.get("env_key") or "",
            api_key=saved.get("api_key") or "",
            models_json=None,
            bridge_required=True,
            config_error=str(exc),
        )
    return PiProviderSelection(
        provider=sanitize_pi_provider_id(saved["provider_id"]),
        model=saved.get("model") or "",
        api_key_env=saved["env_key"],
        api_key=saved.get("api_key") or "",
        models_json=models_json,
        bridge_required=True,
    )


def _selection_from_chat_bridge(
    bridge: dict[str, str], settings: Any, explicit_model: str,
) -> PiProviderSelection:
    """One selection whose endpoint, wire api and key come from the chat tier.

    The model name is the chat model, unless the operator named a Pi model
    explicitly (``CONVEYOR_PI_MODEL`` / ``settings.pi_model``): that name then
    travels with the chat endpoint. Either way the pair is consistent — a
    custom model name is never sent to DeepSeek's endpoint, which is the
    mixing that produced the 401 in the first place.
    """
    provider = sanitize_pi_provider_id(bridge["provider_id"])
    model = normalize_pi_model(provider, explicit_model or bridge["model"])
    wire = _explicit_wire_override(settings) or bridge["wire_api"]
    key = bridge["api_key"] or read_pi_console_secret(settings, bridge["env_key"])
    config_error = ""
    models_json: str | None = None
    if not provider:
        config_error = _unrepresentable_provider_error(bridge["provider_id"])
    elif not model:
        config_error = (
            "内置 Pi 复用了对话模型，但拿不到模型名。"
            "请到 设置 › 模型设置 填写模型，或设置 CONVEYOR_PI_MODEL。"
            "未填写时不会改用别的服务商。"
        )
    else:
        try:
            models_json = _dump_models_json(
                provider, bridge["base_url"], model, wire, bridge["env_key"],
            )
        except PiProviderConfigError as exc:
            config_error = str(exc)
    if not config_error and not key:
        config_error = (
            f"内置 Pi 复用了对话模型（{model}），但没有 API Key。"
            "请到 设置 › 模型设置 填写密钥。此检查只看本地配置，没有验证远程登录。"
        )
    return PiProviderSelection(
        provider=provider,
        model=model,
        api_key_env=bridge["env_key"],
        api_key=key,
        models_json=models_json,
        bridge_required=True,
        config_error=config_error,
        chat_bridge=True,
    )


def _explicit_pi_provider_name(settings: Any) -> str:
    """Explicit Pi provider id, or "" when the operator named none."""
    return str(
        os.getenv("CONVEYOR_PI_PROVIDER")
        or getattr(settings, "pi_provider", "")
        or ""
    ).strip()


def resolve_pi_provider(
    settings: Any,
    *,
    base_env: Any = None,
    model_fallback: str = "deepseek-v4-flash",
    chat_model: bool = True,
    allow_saved: bool = True,
) -> PiProviderSelection:
    """Resolve provider/model/credential for a Pi child run.

    Precedence: explicit CONVEYOR_PI_* / settings.pi_* > saved 模型设置 provider
    > chat-model bridge > Pi default. An explicit provider still gets a
    generated models.json when its endpoint is known (``CONVEYOR_PI_BASE_URL``,
    then the saved provider with the same id, then an explicit chat base URL
    whose host is that provider's canonical domain). A different saved provider
    is never used. Built-in providers keep Pi's own endpoint when no endpoint is
    configured. The Supervisor passes ``model_fallback=""`` and
    ``chat_model=False``; the chat-model bridge still applies there (the 项目
    roles default to Pi, so 「配好模型就能用」 must hold for them too), it just
    never leaks in through the chat-tier model fallback. Only the chosen
    provider key is resolved. No network call.
    """
    env = os.environ if base_env is None else base_env
    explicit = pi_explicit_provider_config(settings)
    if allow_saved and not explicit:
        saved = pi_saved_provider(settings)
        if saved is not None:
            return _selection_from_saved(saved, settings)

    raw_provider = pi_provider_id(settings)
    provider = sanitize_pi_provider_id(raw_provider)
    if not provider:
        explicit_model = str(
            os.getenv("CONVEYOR_PI_MODEL") or getattr(settings, "pi_model", "") or ""
        ).strip()
        return PiProviderSelection(
            provider="",
            model=explicit_model,
            api_key_env="",
            api_key="",
            models_json=None,
            bridge_required=True,
            config_error=_unrepresentable_provider_error(raw_provider),
        )
    matched = None
    if allow_saved:
        record = _saved_provider_record(settings)
        if record is not None and _provider_ids_match(record["provider_id"], provider):
            matched = record

    explicit_model = str(os.getenv("CONVEYOR_PI_MODEL") or getattr(settings, "pi_model", "") or "").strip()

    # 对话模型桥接（优先级低于显式 CONVEYOR_PI_* 和已保存服务商）：Pi 自己没有
    # 提供商、没有接口地址时，整个采用「模型设置」里的对话模型——接口、模型名、
    # wire api 和密钥都来自同一处，绝不把别处的模型名配别处的接口。
    bridge = pi_chat_bridge(settings) if allow_saved else None
    if (
        bridge is not None
        and matched is None
        and not _explicit_pi_provider_name(settings)
        and not _explicit_pi_base_url(settings)
    ):
        return _selection_from_chat_bridge(bridge, settings, explicit_model)

    if explicit_model:
        model = normalize_pi_model(provider, explicit_model)
    elif matched and matched.get("model"):
        model = matched["model"]
    else:
        raw_model = pi_model_raw(settings, default_model=model_fallback, chat_model=chat_model)
        # pi_model_raw repeats the explicit model; blank means omit --model.
        if explicit_model:
            raw_model = explicit_model
        elif not chat_model:
            raw_model = model_fallback
        model = normalize_pi_model(provider, raw_model) if raw_model else ""

    override = (os.getenv(_PI_API_KEY_ENV_OVERRIDE) or "").strip()
    if _VALID_ENV_NAME.fullmatch(override):
        api_key_env = override
    elif matched and _ENV_KEY_RE.fullmatch(matched.get("env_key", "")):
        api_key_env = matched["env_key"]
    else:
        api_key_env = pi_api_key_env(provider)

    chat_match = _matching_chat_endpoint(settings, provider)
    base_url = _explicit_pi_base_url(settings)
    source = ""
    config_error = ""
    if base_url:
        if not _valid_base_url(base_url):
            config_error = (
                "CONVEYOR_PI_BASE_URL 不是合法的 http(s) 地址。"
                "请填写该提供商自己的接口，不要留空，也不会改用别的服务商。"
            )
        else:
            source = "explicit"
    elif matched and matched.get("base_url"):
        if not _valid_base_url(matched["base_url"]):
            config_error = (
                f"模型设置里提供商 {provider} 的接口地址不合法。"
                "请改正该服务商的 base_url，不会改用别的服务商。"
            )
        else:
            base_url = matched["base_url"]
            source = "saved"
    elif chat_match is not None:
        base_url = chat_match[0]
        source = "chat"

    wire_override = _explicit_wire_override(settings)
    if config_error:
        wire_token = wire_override or "chat"
    elif wire_override:
        wire_token = wire_override
    elif source == "saved" and matched is not None:
        wire_token = matched.get("wire_api") or "responses"
    else:
        wire_token = "chat"

    value = str(env.get(api_key_env) or os.getenv(api_key_env) or "").strip()
    if not value and provider == "deepseek":
        value = str(
            os.getenv("CONVEYOR_CHAT_API_KEY")
            or getattr(settings, "chat_api_key", None)
            or ""
        ).strip()
    if not value and source == "chat" and chat_match is not None:
        value = chat_match[1]
    if not value and matched and matched.get("api_key"):
        value = matched["api_key"]
    if not value:
        value = read_pi_console_secret(settings, api_key_env)

    builtin = provider in PI_BUILTIN_PROVIDERS
    needs_bridge = bool(source) or (not builtin and (explicit or provider != "deepseek"))
    models_json: str | None = None
    if not config_error and needs_bridge:
        if not source:
            config_error = (
                f"Pi 不认识提供商 {provider}，而且没有可用的接口地址。"
                "请设置 CONVEYOR_PI_BASE_URL，或在「模型设置」里保存同名服务商。"
                "不会使用另一个服务商的地址或密钥，也不会向服务商发起探测。"
            )
        elif not model:
            config_error = (
                f"Pi 提供商 {provider} 使用自定义接口，但没有模型名。"
                "请设置 CONVEYOR_PI_MODEL。未填写时不会改用对话模型。"
            )
        else:
            try:
                models_json = _dump_models_json(provider, base_url, model, wire_token, api_key_env)
            except PiProviderConfigError as exc:
                config_error = str(exc)
        if needs_bridge and not config_error and not value:
            config_error = (
                f"Pi 提供商 {provider} 缺少密钥环境变量 {api_key_env}。"
                "请配置该变量或在同名模型设置里保存密钥。"
                "此检查只看本地配置，没有验证远程登录。"
            )
    return PiProviderSelection(
        provider=provider,
        model=model,
        api_key_env=api_key_env,
        api_key=value,
        models_json=models_json,
        bridge_required=needs_bridge,
        config_error=config_error,
    )


def describe_pi_provider(
    settings: Any,
    *,
    model_fallback: str = "deepseek-v4-flash",
    chat_model: bool = True,
) -> dict[str, Any]:
    """Local readiness for the Pi worker. Does not call the provider."""
    explicit = pi_explicit_provider_config(settings)
    selection = resolve_pi_provider(
        settings, model_fallback=model_fallback, chat_model=chat_model,
    )
    record = _saved_provider_record(settings)
    provider_name = None
    model: str | None = None
    if selection.chat_bridge:
        # Pi 复用了「模型设置」里的对话模型：接口和模型名同一处，UI 直接说明。
        provider_name = chat_bridge_provider_name(selection.model)
        model = selection.model or None
    elif record is not None and _provider_ids_match(record["provider_id"], selection.provider):
        provider_name = record.get("provider_name") or None
        model = selection.model or record.get("model") or None
    elif not explicit and selection.bridge_required and selection.models_json:
        provider_name = selection.provider
        model = selection.model or None
    configured = not selection.config_error and bool(selection.api_key) and (
        not selection.bridge_required or bool(selection.models_json)
    )
    hint = ""
    if not configured:
        if selection.config_error:
            hint = selection.config_error
        elif not selection.api_key and (explicit or selection.bridge_required):
            hint = (
                f"Pi 提供商 {selection.provider} 缺少密钥环境变量 {selection.api_key_env}。"
                "此检查只看本地配置，没有验证远程登录。"
            )
    return {
        "configured": configured,
        "explicit": explicit,
        "provider_name": provider_name,
        "model": model,
        "hint": hint,
        "provider": selection.provider,
    }
