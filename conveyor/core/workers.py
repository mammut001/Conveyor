from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from conveyor.core import worker_usage
from conveyor.core.workers_catalog import (
    ModelsUnsupportedError,
    ModelsFetchError,
    UnknownModelError,
    BadThresholdError,
    CATALOG,
    _CATALOG_BY_ID,
    get_catalog,
    get_catalog_ids,
    get_catalog_worker,
)
from conveyor.core.workers_probe import (
    CMD_AUTH_FAIL_PATTERN,
    AGY_AUTH_FAIL_PATTERN,
    _is_agy_error_line,
    _find_binary,
    detect_worker,
    parse_agy_models,
    _CMD_MODEL_ID_RE,
    _CMD_MODEL_STOP_RE,
    parse_cmd_models,
)
from conveyor.core.workers_state import (
    SWITCH_LOG_LIMIT,
    DEFAULT_COOLING_SECONDS,
    QUOTA_PATTERN,
    RESET_IN_PATTERN,
    parse_reset_seconds,
    classify_failure,
    get_state_path,
    load_workers_state,
    save_workers_state,
    workers_state_lock,
)

logger = logging.getLogger("conveyor.workers")


_REPO_ROOT = Path(__file__).resolve().parents[2]
PI_NEEDS_PROVIDER_HINT = "先在「设置 → 模型设置」里填服务商"

DEFAULT_THRESHOLD_PERCENT = 95
SWITCH_REASONS = ("threshold", "quota_error", "unavailable")


_detection_cache: dict[str, dict[str, Any]] = {}
_detection_cached_at: float = 0.0
# Bumped on clear so a probe that already started cannot store its result.
_detection_generation: int = 0
# Held for the whole probe so concurrent callers share one run.
_detection_lock = threading.Lock()
# Cache publish only. clear_detection_cache must not wait out the CLI probes.
_detection_cache_lock = threading.Lock()
# True while a stale-cache background refresh runs. Guarded by _detection_cache_lock.
_detection_refreshing = False


def _fresh_detections(now: float) -> dict[str, dict[str, Any]] | None:
    with _detection_cache_lock:
        if _detection_cache and (now - _detection_cached_at < 60.0):
            return _detection_cache
    return None


def detect_all_workers(force: bool = False) -> dict[str, dict[str, Any]]:
    global _detection_cache, _detection_cached_at
    if not force:
        cached = _fresh_detections(time.time())
        if cached is not None:
            return cached

    with _detection_lock:
        now = time.time()
        # Re-check after taking the lock. force=True probes again either way.
        if not force:
            cached = _fresh_detections(now)
            if cached is not None:
                return cached
        with _detection_cache_lock:
            generation = _detection_generation

        catalog = list(CATALOG)
        results: dict[str, dict[str, Any]] = {}
        if catalog:
            def _probe(worker_def: dict[str, Any]) -> dict[str, Any]:
                # Module global, resolved when the worker runs, so patches apply.
                return detect_worker(worker_def)

            with ThreadPoolExecutor(max_workers=len(catalog)) as pool:
                probed = list(pool.map(_probe, catalog))
            for worker_def, result in zip(catalog, probed):
                results[worker_def["id"]] = result

        with _detection_cache_lock:
            if generation == _detection_generation:
                _detection_cache = results
                _detection_cached_at = now
        return results


def detections_cached() -> bool:
    with _detection_cache_lock:
        return bool(_detection_cache)


def _refresh_detections() -> None:
    global _detection_refreshing
    try:
        detect_all_workers()
    except Exception:
        logger.debug("background worker detection failed", exc_info=True)
    finally:
        with _detection_cache_lock:
            _detection_refreshing = False


def _stale_detections(now: float) -> dict[str, dict[str, Any]] | None:
    """The cache at any age, or None when empty. Starts one refresh once it is past 60 s."""
    global _detection_refreshing
    with _detection_cache_lock:
        if not _detection_cache:
            return None
        cached = _detection_cache
        start = now - _detection_cached_at >= 60.0 and not _detection_refreshing
        if start:
            _detection_refreshing = True
    if start:
        # A daemon thread, not an asyncio task: asyncio.run would cancel the task.
        threading.Thread(target=_refresh_detections, name="worker-detect-refresh", daemon=True).start()
    return cached


async def async_detect_all_workers(force: bool = False, *, stale_ok: bool = False) -> dict[str, dict[str, Any]]:
    if stale_ok and not force:
        cached = _stale_detections(time.time())
        if cached is not None:
            return cached
    return await asyncio.to_thread(detect_all_workers, force)


def clear_detection_cache() -> None:
    global _detection_cache, _detection_cached_at, _detection_generation
    with _detection_cache_lock:
        _detection_cache = {}
        _detection_cached_at = 0.0
        _detection_generation += 1


def mark_cooling(
    settings: Any,
    worker_id: str,
    reset_seconds: int | float | None = None,
    reason: str | None = None,
) -> None:
    if reset_seconds is None or reset_seconds <= 0:
        reset_seconds = DEFAULT_COOLING_SECONDS
    with workers_state_lock(settings):
        state = load_workers_state(settings)
        cooling = state.setdefault("cooling", {})
        reset_at = int(time.time() + reset_seconds)
        cooling[worker_id] = {
            "reset_at": reset_at,
            "reason": reason or "quota cooling",
        }
        save_workers_state(settings, state)


def reset_quota(settings: Any, worker_id: str) -> None:
    with workers_state_lock(settings):
        state = load_workers_state(settings)
        cooling = state.get("cooling", {})
        if worker_id in cooling:
            del cooling[worker_id]
            save_workers_state(settings, state)


def clear_worker_checks(settings: Any) -> None:
    """模型设置换了：Pi 上次「可以用」不再描述新设置，作废重测。

    只有 Pi 的测试结果依赖 模型设置（别的执行者用自己的登录态），
    所以只清掉 "pi" 那一条。
    """
    with workers_state_lock(settings):
        state = load_workers_state(settings)
        if "pi" not in (state.get("last_check") or {}):
            return
        state["last_check"].pop("pi", None)
        save_workers_state(settings, state)


def _pi_provider_info(settings: Any) -> dict[str, Any]:
    """Local Pi readiness (no secrets, no provider network call)."""
    try:
        from conveyor.core.pi_provider import describe_pi_provider
        status = describe_pi_provider(settings)
    except Exception as exc:
        logger.debug("pi provider lookup failed: %s", type(exc).__name__)
        return {
            "configured": False,
            "explicit": False,
            "provider_name": None,
            "model": None,
            "config_hint": "",
        }
    return {
        "configured": bool(status.get("configured")),
        "explicit": bool(status.get("explicit")),
        "provider_name": status.get("provider_name"),
        "model": status.get("model"),
        "config_hint": status.get("hint") or "",
    }


def _assemble_workers_payload(
    settings: Any,
    detections: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    state = load_workers_state(settings)
    order = state.get("order", [item["id"] for item in CATALOG])
    enabled_set = set(state.get("enabled", [item["id"] for item in CATALOG]))
    cooling = state.get("cooling", {})
    models_state = state.get("models", {})
    thresholds = state.get("thresholds", {})
    last_checks = state.get("last_check", {})

    now = time.time()
    order_index = {wid: idx for idx, wid in enumerate(order)}

    workers_list: list[dict[str, Any]] = []
    for worker_def in CATALOG:
        wid = worker_def["id"]
        det = detections.get(wid, {})
        cool_info = cooling.get(wid)

        if cool_info and (cool_info.get("reset_at") is None or now < cool_info["reset_at"]):
            quota = {
                "state": "cooling",
                "reset_at": cool_info.get("reset_at"),
                "reason": cool_info.get("reason"),
            }
        else:
            quota = {
                "state": "available",
                "reset_at": None,
                "reason": None,
            }

        auth = det.get("auth", "unknown")
        provider_info = None
        auth_hint = None
        if wid == "pi":
            provider_info = _pi_provider_info(settings)
            auth = "ok" if provider_info["configured"] else "needs_login"
            if not provider_info["configured"]:
                auth_hint = provider_info.get("config_hint") or PI_NEEDS_PROVIDER_HINT

        priority = order_index.get(wid, len(order))
        usage = worker_usage.get_usage(wid)
        threshold = thresholds.get(wid, DEFAULT_THRESHOLD_PERCENT)
        workers_list.append({
            "id": wid,
            "label": worker_def["label"],
            "installed": det.get("installed", False),
            "version": det.get("version"),
            "path": det.get("path"),
            "auth": auth,
            "auth_hint": auth_hint,
            "provider": provider_info,
            "login_command": worker_def["login_command"],
            "install_command": worker_def["install_command"],
            "install_supported": worker_def["install_command"] is not None,
            "runnable": worker_def["runnable"],
            "enabled": wid in enabled_set,
            "priority": priority,
            "quota": quota,
            "models_supported": bool(
                worker_def.get("models_command") or worker_def.get("models") or worker_def.get("models_source")
            ),
            "model": models_state.get(wid),
            "login_supported": bool(worker_def.get("login_command")),
            "usage": usage,
            "threshold_percent": threshold,
            "over_threshold": usage_over_threshold(usage, threshold, now),
            "last_check": last_checks.get(wid),
        })

    workers_list.sort(key=lambda w: w["priority"])
    active_worker = pick_worker(settings, workers_list=workers_list, record=False)
    active_id = active_worker["id"] if active_worker else None

    return {
        "enabled": getattr(settings, "workers_enabled", False),
        "install_enabled": getattr(settings, "workers_install_enabled", False),
        "workers": workers_list,
        "active": active_id,
        "switch_log": list(state.get("switch_log", []))[-SWITCH_LOG_LIMIT:],
    }


def get_workers_payload(settings: Any, force_detect: bool = False) -> dict[str, Any]:
    detections = detect_all_workers(force=force_detect)
    return _assemble_workers_payload(settings, detections)


async def async_get_workers_payload(
    settings: Any, force_detect: bool = False, *, stale_ok: bool = False,
) -> dict[str, Any]:
    if stale_ok:
        detections = await async_detect_all_workers(force=force_detect, stale_ok=True)
    else:
        detections = await async_detect_all_workers(force=force_detect)
    return _assemble_workers_payload(settings, detections)


UNSANDBOXED_REASON = "需要在服务器上开启 CONVEYOR_WORKERS_UNSANDBOXED 才能让它改代码"
GROK_NO_RUN_REASON = "Super Grok 暂不支持只读提问"
# Workers whose FIX flags (--yolo / --always-approve) allow arbitrary shell.
_UNSANDBOXED_FIX = {"cmd", "grok"}
# Workers with no verified read-only mode for RUN jobs.
_NO_READONLY_RUN = {"grok"}


def mode_eligibility(settings: Any, worker_id: str, mode: Any) -> tuple[bool, str | None]:
    """Whether a worker may run a job of this mode ("run"/"fix" or JobMode)."""
    m = str(getattr(mode, "value", mode) or "").lower()
    if m == "run" and worker_id in _NO_READONLY_RUN:
        return False, GROK_NO_RUN_REASON
    if m == "fix" and worker_id in _UNSANDBOXED_FIX and not getattr(settings, "workers_unsandboxed", False):
        return False, UNSANDBOXED_REASON
    return True, None


def _live_windows(usage: dict[str, Any] | None, now: float) -> list[dict[str, Any]]:
    """Windows that are still running (a window past its reset is unknown/fresh)."""
    result = []
    for window in (usage or {}).get("windows") or []:
        used = window.get("used_percent")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        reset = window.get("resets_at")
        if isinstance(reset, (int, float)) and reset <= now:
            continue
        result.append(window)
    return result


def usage_over_threshold(usage: dict[str, Any] | None, threshold: int, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return any(w["used_percent"] >= threshold for w in _live_windows(usage, now))


def usage_load(usage: dict[str, Any] | None, now: float | None = None) -> float:
    now = time.time() if now is None else now
    return max((float(w["used_percent"]) for w in _live_windows(usage, now)), default=0.0)


def _is_eligible(worker: dict[str, Any]) -> bool:
    return bool(
        worker["enabled"]
        and worker["installed"]
        and worker["runnable"]
        and worker["auth"] != "needs_login"
        and worker["quota"]["state"] != "cooling"
    )


def _select_worker(workers_list: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
    eligible = [w for w in workers_list if _is_eligible(w)]
    if not eligible:
        return None

    def over(worker: dict[str, Any]) -> bool:
        if "usage" in worker:
            threshold = worker.get("threshold_percent", DEFAULT_THRESHOLD_PERCENT)
            return usage_over_threshold(worker["usage"], threshold, now)
        return bool(worker.get("over_threshold"))

    for worker in eligible:
        if not over(worker):
            return worker
    # Every eligible worker is over its threshold: use the least used one
    # (ties keep the owner's order), the quota-error retry still applies.
    return min(eligible, key=lambda w: usage_load(w.get("usage"), now))


def _switch_reason(prev: dict[str, Any] | None, picked: dict[str, Any], now: float) -> tuple[str, str]:
    if prev is None:
        return "unavailable", "没有可沿用的上一个执行者"
    label = prev.get("label", prev["id"])
    if prev.get("quota", {}).get("state") == "cooling":
        return "quota_error", f"{label} 额度已用完，暂停使用"
    if "usage" in prev and usage_over_threshold(
        prev["usage"], prev.get("threshold_percent", DEFAULT_THRESHOLD_PERCENT), now
    ):
        load = int(round(usage_load(prev["usage"], now)))
        return "threshold", f"{label} 用量 {load}% 已达阈值 {prev.get('threshold_percent', DEFAULT_THRESHOLD_PERCENT)}%"
    return "unavailable", f"{label} 当前不可用"


def record_switch(settings: Any, from_id: str | None, to_id: str, reason: str, detail: str) -> None:
    with workers_state_lock(settings):
        state = load_workers_state(settings)
        log = state.setdefault("switch_log", [])
        log.append({
            "at": int(time.time()),
            "from": from_id,
            "to": to_id,
            "reason": reason if reason in SWITCH_REASONS else "unavailable",
            "detail": detail,
        })
        state["switch_log"] = log[-SWITCH_LOG_LIMIT:]
        state["last_picked"] = to_id
        save_workers_state(settings, state)


def pick_worker(
    settings: Any,
    workers_list: list[dict[str, Any]] | None = None,
    mode: Any = None,
    record: bool = True,
) -> dict[str, Any] | None:
    if workers_list is None:
        workers_list = get_workers_payload(settings)["workers"]

    if mode is not None:
        # Mode first (read-only RUN, sandbox-gated FIX), then usage thresholds.
        workers_list = [w for w in workers_list if mode_eligibility(settings, w["id"], mode)[0]]
    now = time.time()
    picked = _select_worker(workers_list, now)
    if picked is None or not record:
        return picked

    try:
        with workers_state_lock(settings):
            previous_id = load_workers_state(settings).get("last_picked")
            if previous_id != picked["id"]:
                prev = next((w for w in workers_list if w["id"] == previous_id), None)
                reason, detail = _switch_reason(prev, picked, now)
                record_switch(settings, previous_id, picked["id"], reason, detail)
    except Exception as exc:
        logger.warning("Failed recording worker switch: %s", exc)
    return picked


async def async_pick_worker(
    settings: Any,
    workers_list: list[dict[str, Any]] | None = None,
    mode: Any = None,
) -> dict[str, Any] | None:
    if workers_list is None:
        # On-demand usage refresh when the cached value is older than 10 minutes.
        try:
            await asyncio.to_thread(worker_usage.refresh_stale)
        except Exception as exc:
            logger.debug("usage refresh before pick failed: %s", exc)
        payload = await async_get_workers_payload(settings)
        workers_list = payload["workers"]
    return await asyncio.to_thread(pick_worker, settings, workers_list, mode)


def set_worker_threshold(settings: Any, worker_id: str, value: Any) -> dict[str, Any]:
    if worker_id not in _CATALOG_BY_ID:
        raise ValueError(f"unknown worker '{worker_id}'")
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise BadThresholdError("threshold must be an integer between 1 and 100")
    with workers_state_lock(settings):
        state = load_workers_state(settings)
        state.setdefault("thresholds", {})[worker_id] = value
        save_workers_state(settings, state)
    return get_workers_payload(settings)


def refresh_usage_now(settings: Any) -> dict[str, Any]:
    worker_usage.refresh_all()
    return get_workers_payload(settings)


def update_order_and_enabled(
    settings: Any,
    order: list[str],
    enabled: list[str],
) -> dict[str, Any]:
    with workers_state_lock(settings):
        state = load_workers_state(settings)
        state["order"] = list(order)
        state["enabled"] = list(enabled)
        save_workers_state(settings, state)
    return get_workers_payload(settings)


_models_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}


def clear_models_cache() -> None:
    global _models_cache
    _models_cache = {}


def _provider_models(settings: Any) -> list[dict[str, str]]:
    """Model list of the SAVED 模型设置 provider only (never a draft)."""
    if settings is None:
        raise ModelsFetchError("未配置模型服务商")
    from conveyor.core import provider_config
    try:
        fetched = provider_config.fetch_provider_models(settings)
    except provider_config.ProviderModelsError as exc:
        raise ModelsFetchError(str(exc))
    return [{"id": m["id"], "label": m["id"]} for m in fetched]


def get_worker_models(
    worker_id: str, force: bool = False, settings: Any = None
) -> tuple[list[dict[str, str]], int]:
    worker_def = get_catalog_worker(worker_id)
    if worker_def is None:
        raise ValueError(f"unknown worker '{worker_id}'")

    if (
        not worker_def.get("models_command")
        and not worker_def.get("models")
        and not worker_def.get("models_source")
    ):
        raise ModelsUnsupportedError("models unsupported")

    now = time.time()
    if worker_def.get("models_source") == "provider":
        return _provider_models(settings), int(now)

    if not force and worker_id in _models_cache:
        cached_at, models = _models_cache[worker_id]
        if now - cached_at < 600.0:
            return models, int(cached_at)

    if worker_def.get("models"):
        models = [{"id": str(m), "label": str(m)} for m in worker_def["models"]]
        _models_cache[worker_id] = (now, models)
        return models, int(now)

    models_cmd = worker_def["models_command"]
    bin_name = models_cmd[0]
    which_path = shutil.which(bin_name)
    if not which_path:
        raise ModelsFetchError("执行者未安装")

    cmd = [which_path] + models_cmd[1:]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            logger.debug("models command for %s exited %s", worker_id, proc.returncode)
            raise ModelsFetchError("获取模型列表失败，请确认执行者已安装并已登录")
        output = proc.stdout or ""
        if worker_id == "agy":
            models = parse_agy_models(output)
        elif worker_id == "cmd":
            models = parse_cmd_models(output)
        else:
            models = parse_agy_models(output)
        _models_cache[worker_id] = (now, models)
        return models, int(now)
    except subprocess.TimeoutExpired:
        raise ModelsFetchError("获取模型列表超时")
    except Exception as exc:
        if isinstance(exc, (ModelsFetchError, ModelsUnsupportedError)):
            raise
        logger.debug("models command for %s failed: %s", worker_id, exc)
        raise ModelsFetchError("获取模型列表失败")


def set_worker_model(settings: Any, worker_id: str, model_id: str | None) -> dict[str, Any]:
    worker_def = get_catalog_worker(worker_id)
    if worker_def is None:
        raise ValueError(f"unknown worker '{worker_id}'")

    if (
        not worker_def.get("models_command")
        and not worker_def.get("models")
        and not worker_def.get("models_source")
    ):
        raise ModelsUnsupportedError("models unsupported")

    if model_id is not None:
        model_id = str(model_id).strip()
        models, _ = get_worker_models(worker_id, settings=settings)
        valid_ids = {m["id"] for m in models}
        if model_id not in valid_ids:
            raise UnknownModelError(f"unknown model '{model_id}'")

    with workers_state_lock(settings):
        state = load_workers_state(settings)
        models_dict = state.setdefault("models", {})
        if model_id is None:
            models_dict.pop(worker_id, None)
        else:
            models_dict[worker_id] = model_id
        save_workers_state(settings, state)
    return get_workers_payload(settings)


def _decode_output(value: Any) -> str:
    """TimeoutExpired keeps bytes even with text=True, so normalise before joining."""
    if not value:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def install_worker(settings: Any, worker_id: str) -> dict[str, Any]:
    worker_def = get_catalog_worker(worker_id)
    if worker_def is None:
        return {"ok": False, "output": f"unknown worker '{worker_id}'"}

    cmd_str = worker_def.get("install_command")
    if not cmd_str:
        return {"ok": False, "output": "install unsupported"}

    cwd: str | None = None
    if worker_def.get("install_argv"):
        # Fixed argv from the catalog, run from the repo root: never user input.
        cmd = list(worker_def["install_argv"])
        cwd = str(_REPO_ROOT)
    elif "|" in cmd_str:
        # Fixed catalog pipelines only (agy, grok): never user input.
        cmd = ["bash", "-c", cmd_str]
    else:
        cmd = shlex.split(cmd_str)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300,
            cwd=cwd,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        clear_detection_cache()
        return {
            "ok": proc.returncode == 0,
            "output": output[-4000:],
        }
    except subprocess.TimeoutExpired as exc:
        output = _decode_output(exc.stdout) + _decode_output(exc.stderr) + "\nCommand timed out after 300s"
        return {
            "ok": False,
            "output": output[-4000:],
        }
    except Exception as exc:
        logger.warning("install of %s failed: %s", worker_id, type(exc).__name__)
        return {
            "ok": False,
            "output": "安装失败，无法运行安装命令",
        }
