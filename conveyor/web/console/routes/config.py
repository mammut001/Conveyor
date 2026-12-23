"""Provider and intent-decider config routes for the Web Console."""
from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

logger = logging.getLogger("conveyor.web")


def _get_provider(handler: Any) -> None:
    handler._json(HTTPStatus.OK, handler.server.control.provider_config())


def _get_intent_decider(handler: Any) -> None:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    from conveyor.agents.intent_decider import get_intent_decider_config
    handler._json(HTTPStatus.OK, get_intent_decider_config(settings))


def _get_provider_models(handler: Any) -> None:
    from conveyor.core.provider_config import fetch_provider_models, ProviderModelsError
    try:
        models = fetch_provider_models(handler.server.control.settings)
        handler._json(HTTPStatus.OK, {"models": models})
    except ProviderModelsError as exc:
        handler._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": str(exc)})
    except Exception as exc:
        logger.exception("Failed to fetch provider models")
        handler._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": "获取模型列表失败"})


def _post_provider_models(handler: Any, body: Any) -> None:
    from conveyor.core.provider_config import fetch_provider_models_with_hint, ProviderModelsError, ApiKeyRequiredError
    draft = body if isinstance(body, dict) else {}
    try:
        models, suggested_base_url = fetch_provider_models_with_hint(handler.server.control.settings, draft=draft)
        payload: dict[str, Any] = {"models": models}
        if suggested_base_url:
            payload["suggested_base_url"] = suggested_base_url
        handler._json(HTTPStatus.OK, payload)
    except ApiKeyRequiredError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"code": "api_key_required", "error": str(exc)})
    except ProviderModelsError as exc:
        handler._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": str(exc)})
    except Exception:
        logger.exception("Failed to fetch provider models")
        handler._json(HTTPStatus.BAD_GATEWAY, {"code": "models_fetch_failed", "error": "获取模型列表失败"})


def _post_provider(handler: Any, body: Any) -> None:
    result = handler.server.control.update_provider_config(body)
    # 模型设置换了：上次「可以用」不再描述新设置，作废重测。
    try:
        from conveyor.agents import workers as workers_mod
        workers_mod.clear_worker_checks(handler.server.control.settings)
    except Exception:
        logger.warning("Failed clearing worker checks after provider update", exc_info=True)
    handler._json(HTTPStatus.OK, {"ok": True, "config": result})


def _post_provider_activate(handler: Any, body: Any) -> None:
    payload = body if isinstance(body, dict) else {}
    try:
        result = handler.server.control.activate_provider_config(payload)
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    # Choosing another provider makes the last worker check describe the wrong setup: clear it.
    try:
        from conveyor.agents import workers as workers_mod
        workers_mod.clear_worker_checks(handler.server.control.settings)
    except Exception:
        logger.warning("Failed clearing worker checks after provider activation", exc_info=True)
    handler._json(HTTPStatus.OK, {"ok": True, "config": result})


def _post_intent_decider(handler: Any, body: Any) -> None:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    from conveyor.agents.intent_decider import save_intent_decider_config
    try:
        result = save_intent_decider_config(settings, body if isinstance(body, dict) else {})
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    handler._json(HTTPStatus.OK, {"ok": True, "config": result})


def _post_intent_decider_test(handler: Any, body: Any) -> None:
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    from conveyor.agents.intent_decider import test_intent_decider
    status, payload = test_intent_decider(settings, body if isinstance(body, dict) else None)
    handler._json(status, payload)


def handle_get(handler: Any, path: str) -> bool:
    if path == "/api/config/provider":
        _get_provider(handler)
        return True
    if path == "/api/config/intent-decider":
        _get_intent_decider(handler)
        return True
    if path == "/api/config/provider/models":
        _get_provider_models(handler)
        return True
    return False


def handle_post(handler: Any, path: str, body: Any) -> bool:
    if path == "/api/config/provider/models":
        _post_provider_models(handler, body)
        return True
    if path == "/api/config/provider":
        _post_provider(handler, body)
        return True
    if path == "/api/config/provider/activate":
        _post_provider_activate(handler, body)
        return True
    if path == "/api/config/intent-decider":
        _post_intent_decider(handler, body)
        return True
    if path == "/api/config/intent-decider/test":
        _post_intent_decider_test(handler, body)
        return True
    return False
