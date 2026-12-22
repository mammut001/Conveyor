"""Worker management routes for the Web Console."""
from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

logger = logging.getLogger("conveyor.web")


def _post_detect(handler: Any, settings: Any, workers: Any) -> None:
    payload = workers.get_workers_payload(settings, force_detect=True)
    handler._json(HTTPStatus.OK, payload)
    return


def _post_order(handler: Any, settings: Any, workers: Any, body: Any) -> None:
    order = body.get("order") if isinstance(body, dict) else None
    enabled = body.get("enabled") if isinstance(body, dict) else None
    if not isinstance(order, list) or not isinstance(enabled, list):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "order and enabled must be lists", "code": "invalid_format"})
        return
    catalog_ids = set(workers.get_catalog_ids())
    for wid in order:
        if wid not in catalog_ids:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{wid}'", "code": "unknown_worker"})
            return
    for wid in enabled:
        if wid not in catalog_ids:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{wid}'", "code": "unknown_worker"})
            return
    payload = workers.update_order_and_enabled(settings, order, enabled)
    handler._json(HTTPStatus.OK, payload)
    return


def _post_install(handler: Any, settings: Any, workers: Any, parts: list[str], body: Any) -> None:
    worker_id = parts[2]
    if not getattr(settings, "workers_install_enabled", False):
        handler._json(HTTPStatus.FORBIDDEN, {"error": "install disabled", "code": "install_disabled"})
        return
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    if not isinstance(body, dict) or body.get("confirm") is not True:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "confirmation required", "code": "confirm_required"})
        return
    if not catalog_worker.get("install_command"):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "install unsupported", "code": "install_unsupported"})
        return
    result = workers.install_worker(settings, worker_id)
    handler._json(HTTPStatus.OK, result)
    return


def _post_reset_quota(handler: Any, settings: Any, workers: Any, parts: list[str]) -> None:
    worker_id = parts[2]
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    workers.reset_quota(settings, worker_id)
    payload = workers.get_workers_payload(settings)
    handler._json(HTTPStatus.OK, payload)
    return


def _post_check(handler: Any, settings: Any, workers: Any, parts: list[str]) -> None:
    worker_id = parts[2]
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    from conveyor.agents import worker_check
    try:
        result = handler._await(
            worker_check.check_worker(settings, worker_id),
            timeout=worker_check.DEFAULT_TIMEOUT_SECONDS + 20.0,
        )
    except Exception:
        logger.warning("worker check for %s failed", worker_id, exc_info=True)
        handler._json(HTTPStatus.BAD_GATEWAY, {"error": "测试没有跑完，请稍后再试", "code": "check_failed"})
        return
    payload = workers.get_workers_payload(settings)
    handler._json(HTTPStatus.OK, {"check": result, **payload})
    return


def _post_model(handler: Any, settings: Any, workers: Any, parts: list[str], body: Any) -> None:
    worker_id = parts[2]
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    if not isinstance(body, dict) or "model" not in body:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "model field is required", "code": "missing_model"})
        return
    model = body.get("model")
    try:
        payload = workers.set_worker_model(settings, worker_id, model)
        handler._json(HTTPStatus.OK, payload)
    except workers.ModelsUnsupportedError:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "该执行者不支持选择模型", "code": "models_unsupported"})
    except workers.UnknownModelError:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown model '{model}'", "code": "unknown_model"})
    except workers.ModelsFetchError as exc:
        handler._json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "code": "models_fetch_failed"})
    return


def _post_usage_refresh(handler: Any, settings: Any, workers: Any) -> None:
    payload = workers.refresh_usage_now(settings)
    handler._json(HTTPStatus.OK, payload)
    return


def _post_threshold(handler: Any, settings: Any, workers: Any, parts: list[str], body: Any) -> None:
    worker_id = parts[2]
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    value = body.get("threshold_percent") if isinstance(body, dict) else None
    try:
        payload = workers.set_worker_threshold(settings, worker_id, value)
    except workers.BadThresholdError:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "阈值需要是 1 到 100 之间的整数", "code": "bad_threshold"})
        return
    handler._json(HTTPStatus.OK, payload)
    return


def _post_login_start(handler: Any, settings: Any, workers: Any, parts: list[str]) -> None:
    worker_id = parts[2]
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    from conveyor.agents import workers_login
    try:
        session_info = workers_login.start_login_session(settings, worker_id)
        handler._json(HTTPStatus.OK, session_info)
    except workers_login.LoginUnsupportedError:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "该执行者不支持在线登录", "code": "login_unsupported"})
    return


def _post_login_code(handler: Any, settings: Any, workers: Any, parts: list[str], body: Any) -> None:
    worker_id = parts[2]
    session_id = parts[4]
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    code = body.get("code") if isinstance(body, dict) else None
    from conveyor.agents import workers_login
    try:
        session_info = workers_login.send_login_code(settings, worker_id, session_id, code)
        handler._json(HTTPStatus.OK, session_info)
    except workers_login.BadCodeError:
        # The login session stays alive: the owner can fix the code and resubmit.
        extra: dict[str, Any] = {}
        try:
            current = workers_login.get_login_session(settings, worker_id, session_id)
            extra = {"session": current["session"], "state": current["state"]}
        except Exception:
            pass
        handler._json(HTTPStatus.BAD_REQUEST, {
            "error": workers_login.BAD_CODE_MESSAGE, "code": "bad_code", **extra,
        })
    except workers_login.SessionNotFoundError:
        handler._json(HTTPStatus.NOT_FOUND, {"error": workers_login.SESSION_NOT_FOUND_MESSAGE, "code": "session_not_found"})
    except workers_login.SessionInactiveError:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": workers_login.SESSION_INACTIVE_MESSAGE, "code": "session_inactive"})
    return


def _post_login_cancel(handler: Any, settings: Any, workers: Any, parts: list[str]) -> None:
    worker_id = parts[2]
    session_id = parts[4]
    catalog_worker = workers.get_catalog_worker(worker_id)
    if catalog_worker is None:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
        return
    from conveyor.agents import workers_login
    try:
        session_info = workers_login.cancel_login_session(settings, worker_id, session_id)
        handler._json(HTTPStatus.OK, session_info)
    except workers_login.SessionNotFoundError:
        handler._json(HTTPStatus.NOT_FOUND, {"error": workers_login.SESSION_NOT_FOUND_MESSAGE, "code": "session_not_found"})
    return


def handle_get(handler: Any, parts: list[str]) -> bool:
    if parts[:2] != ["api", "workers"]:
        return False
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    if not getattr(settings, "workers_enabled", False):
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        return True
    from conveyor.agents import workers
    if len(parts) == 2:
        payload = workers.get_workers_payload(settings)
        handler._json(HTTPStatus.OK, payload)
        return True
    if len(parts) == 4 and parts[3] == "models":
        worker_id = parts[2]
        catalog_worker = workers.get_catalog_worker(worker_id)
        if catalog_worker is None:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
            return True
        try:
            models, cached_at = workers.get_worker_models(worker_id, settings=settings)
            handler._json(HTTPStatus.OK, {"models": models, "cached_at": cached_at})
        except workers.ModelsUnsupportedError:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "该执行者不支持选择模型", "code": "models_unsupported"})
        except workers.ModelsFetchError as exc:
            handler._json(HTTPStatus.BAD_GATEWAY, {"error": str(exc), "code": "models_fetch_failed"})
        return True
    if len(parts) == 5 and parts[3] == "login":
        worker_id = parts[2]
        session_id = parts[4]
        catalog_worker = workers.get_catalog_worker(worker_id)
        if catalog_worker is None:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": f"unknown worker '{worker_id}'", "code": "unknown_worker"})
            return True
        from conveyor.agents import workers_login
        try:
            session_info = workers_login.get_login_session(settings, worker_id, session_id)
            handler._json(HTTPStatus.OK, session_info)
        except workers_login.SessionNotFoundError:
            handler._json(HTTPStatus.NOT_FOUND, {"error": workers_login.SESSION_NOT_FOUND_MESSAGE, "code": "session_not_found"})
        return True
    handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
    return True


def handle_post(handler: Any, parts: list[str], body: Any) -> bool:
    if parts[:2] != ["api", "workers"]:
        return False
    settings = getattr(handler.server.control, "settings", None)
    if settings is None:
        from conveyor.core.config import load_runtime_settings
        settings = load_runtime_settings()
    if not getattr(settings, "workers_enabled", False):
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        return True
    from conveyor.agents import workers
    if len(parts) == 3 and parts[2] == "detect":
        _post_detect(handler, settings, workers)
        return True
    if len(parts) == 3 and parts[2] == "order":
        _post_order(handler, settings, workers, body)
        return True
    if len(parts) == 4 and parts[3] == "install":
        _post_install(handler, settings, workers, parts, body)
        return True
    if len(parts) == 4 and parts[3] == "reset-quota":
        _post_reset_quota(handler, settings, workers, parts)
        return True
    if len(parts) == 4 and parts[3] == "check":
        _post_check(handler, settings, workers, parts)
        return True
    if len(parts) == 4 and parts[3] == "model":
        _post_model(handler, settings, workers, parts, body)
        return True
    if len(parts) == 4 and parts[2] == "usage" and parts[3] == "refresh":
        _post_usage_refresh(handler, settings, workers)
        return True
    if len(parts) == 4 and parts[3] == "threshold":
        _post_threshold(handler, settings, workers, parts, body)
        return True
    if len(parts) == 5 and parts[3] == "login" and parts[4] == "start":
        _post_login_start(handler, settings, workers, parts)
        return True
    if len(parts) == 6 and parts[3] == "login" and parts[5] == "code":
        _post_login_code(handler, settings, workers, parts, body)
        return True
    if len(parts) == 6 and parts[3] == "login" and parts[5] == "cancel":
        _post_login_cancel(handler, settings, workers, parts)
        return True
    handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
    return True
