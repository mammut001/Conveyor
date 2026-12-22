"""Provider health records and notices for the intent decider."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Mapping

from .decider_config import (
    _parse_config_sections,
    _safe_config_path,
    _write_config_section,
)

logger = logging.getLogger("conveyor.agents.intent_decider")

MAX_HEALTH_MESSAGE_CHARS = 80

# 理解指令 has to tell the owner when the provider stopped working: a rejected
# Gemini key used to fall back to normal chat without a word. One small record
# per provider lives beside the decider config (never the key itself), so the
# 设置 section can show it and the chat can mention it once.
HEALTH_SECTION_PREFIX = "intent_decider_health"
HEALTH_KINDS = ("auth", "quota", "rate_limit", "timeout", "network", "bad_request", "other")
HEALTH_FIELDS = (
    "last_ok_at",
    "last_error_at",
    "last_error_kind",
    "last_error_message",
    "consecutive_failures",
)
UNHEALTHY_CONSECUTIVE_FAILURES = 3
# Repeated identical errors only refresh the record once a minute: the decider
# runs on every ambiguous chat message and has to stay cheap.
HEALTH_WRITE_INTERVAL_SECONDS = 60.0

_HEALTH_WRITE_LOCK = threading.Lock()
_HEALTH_LAST_WRITE: dict[str, float] = {}

# Google's error vocabulary -> one short Chinese sentence each. Only this
# derived description is stored; the provider's own text never is.
_REASON_ZH: dict[str, str] = {
    "ACCOUNT_STATE_INVALID": "谷歌说绑定的账号已删除或停用",
    "ACCOUNT_DISABLED": "谷歌说绑定的账号已删除或停用",
    "API_KEY_INVALID": "谷歌说这个密钥无效",
    "API_KEY_NOT_FOUND": "谷歌说找不到这个密钥",
    "API_KEY_SERVICE_BLOCKED": "谷歌说这个项目没有开通这个服务",
    "SERVICE_DISABLED": "谷歌说这个服务没有开通",
    "PERMISSION_DENIED": "谷歌说没有权限",
    "UNAUTHENTICATED": "谷歌说没有通过身份验证",
    "RESOURCE_EXHAUSTED": "谷歌说额度用完了",
    "QUOTA_EXCEEDED": "谷歌说额度用完了",
    "RATE_LIMIT_EXCEEDED": "谷歌说请求太频繁",
    "INVALID_ARGUMENT": "谷歌说请求内容不对",
    "FAILED_PRECONDITION": "谷歌说前置条件不满足",
    "NOT_FOUND": "谷歌说找不到这个接口或模型",
    "UNAVAILABLE": "谷歌说服务暂时不可用",
    "INTERNAL": "谷歌说服务内部出错",
    "DEADLINE_EXCEEDED": "谷歌说等回复超时",
}
_KIND_MESSAGE_ZH: dict[str, str] = {
    "auth": "密钥被拒绝了",
    "quota": "服务商的额度用完了",
    "rate_limit": "请求太频繁，被限流了",
    "timeout": "等回复超时",
    "network": "连不上服务商",
    "bad_request": "服务商认为请求格式不对",
    "other": "服务商返回了错误",
}
_NOTICE_REASON_ZH: dict[str, str] = {
    "auth": "密钥被拒绝",
    "quota": "额度用完",
    "rate_limit": "请求太频繁",
    "timeout": "连接超时",
    "network": "连不上服务商",
    "bad_request": "服务商报错",
    "other": "服务商报错",
}

VALID_PROVIDERS = ("off", "gemini", "jev", "custom")

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def _health_section(provider: str) -> str:
    return f"{HEALTH_SECTION_PREFIX}.{provider}"

def _config_fingerprint(cfg: Mapping[str, Any]) -> str:
    """Non-secret fingerprint of the provider that is actually called."""
    payload = "|".join([
        str(cfg.get("provider") or ""),
        str(cfg.get("request_endpoint") or ""),
        str(cfg.get("model") or ""),
        str(cfg.get("secret_name") or ""),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]

def _empty_health() -> dict[str, Any]:
    return {
        "last_ok_at": "",
        "last_error_at": "",
        "last_error_kind": "",
        "last_error_message": "",
        "consecutive_failures": 0,
    }

def _short_health_message(kind: str, message: str) -> str:
    clean = " ".join(str(message or "").split())
    if len(clean) > MAX_HEALTH_MESSAGE_CHARS:
        clean = clean[: MAX_HEALTH_MESSAGE_CHARS - 1].rstrip() + "…"
    return clean or _KIND_MESSAGE_ZH.get(kind, _KIND_MESSAGE_ZH["other"])

def _read_health_record(settings: Any, provider: str, fingerprint: str) -> dict[str, Any]:
    """Stored health of one provider, or an empty record when none applies."""
    record = _empty_health()
    path = _safe_config_path(settings)
    if path is None or not path.exists():
        return record
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return record
    stored = _parse_config_sections(text).get(_health_section(provider), {})
    for field in HEALTH_FIELDS:
        if field in stored:
            record[field] = stored[field]
    try:
        record["consecutive_failures"] = max(0, int(float(record["consecutive_failures"])))
    except (TypeError, ValueError):
        record["consecutive_failures"] = 0
    kind = str(record["last_error_kind"] or "")
    record["last_error_kind"] = kind if kind in HEALTH_KINDS else ""
    # Another endpoint / model / key: the old record does not describe this call.
    if str(stored.get("fingerprint") or "") != fingerprint:
        return _empty_health()
    return record

def _record_health(
    settings: Any,
    cfg: Mapping[str, Any],
    *,
    ok: bool,
    kind: str = "",
    message: str = "",
) -> None:
    """Persist one small health record per provider (never the key itself)."""
    provider = str(cfg.get("provider") or "")
    if provider not in VALID_PROVIDERS or provider == "off":
        return
    fingerprint = _config_fingerprint(cfg)
    try:
        previous = _read_health_record(settings, provider, fingerprint)
    except Exception:
        logger.debug("intent_decider health read failed", exc_info=True)
        return

    now_iso = _utc_now_iso()
    if ok:
        kind = ""
        message = ""
        record = {
            "last_ok_at": now_iso,
            "last_error_at": str(previous.get("last_error_at") or ""),
            "last_error_kind": "",
            "last_error_message": "",
            "consecutive_failures": 0,
        }
    else:
        kind = kind if kind in HEALTH_KINDS else "other"
        record = {
            "last_ok_at": str(previous.get("last_ok_at") or ""),
            "last_error_at": now_iso,
            "last_error_kind": kind,
            "last_error_message": _short_health_message(kind, message),
            "consecutive_failures": int(previous.get("consecutive_failures") or 0) + 1,
        }

    previous_failures = int(previous.get("consecutive_failures") or 0)
    same_outcome = (
        record["last_error_kind"] == str(previous.get("last_error_kind") or "")
        and record["last_error_message"] == str(previous.get("last_error_message") or "")
    )
    failures = int(record["consecutive_failures"])
    if ok:
        # A healthy call matters when it clears a failure; repeats only refresh 上次成功.
        state_changed = not same_outcome
    else:
        # A different failure, or a count still climbing to the unhealthy line, is a
        # real state change; identical errors past that wait for the next minute.
        state_changed = not same_outcome or (
            failures != previous_failures and failures <= UNHEALTHY_CONSECUTIVE_FAILURES
        )
    key = f"{provider}:{fingerprint}"
    now = time.time()
    with _HEALTH_WRITE_LOCK:
        due = (now - _HEALTH_LAST_WRITE.get(key, 0.0)) >= HEALTH_WRITE_INTERVAL_SECONDS
    if not state_changed and not due:
        return

    path = _safe_config_path(settings)
    if path is None:
        return
    values: dict[str, str] = {
        "last_ok_at": str(record["last_ok_at"]),
        "last_error_at": str(record["last_error_at"]),
        "last_error_kind": str(record["last_error_kind"]),
        "last_error_message": str(record["last_error_message"]),
        "consecutive_failures": str(int(record["consecutive_failures"])),
        "fingerprint": fingerprint,
    }
    with _HEALTH_WRITE_LOCK:
        if not _write_config_section(path, _health_section(provider), values):
            return
        _HEALTH_LAST_WRITE[key] = time.time()

def _health_payload(settings: Any, resolved: Mapping[str, Any]) -> dict[str, Any]:
    provider = str(resolved.get("provider") or "off")
    if provider == "off":
        return _public_health("off", _empty_health())
    try:
        record = _read_health_record(settings, provider, _config_fingerprint(resolved))
    except Exception:
        logger.debug("intent_decider health read failed", exc_info=True)
        record = _empty_health()
    return _public_health(provider, record)

def _public_health(provider: str, record: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(record.get("last_error_kind") or "") or None
    failures = int(record.get("consecutive_failures") or 0)
    return {
        "provider": provider,
        "consecutive_failures": failures,
        "last_error_kind": kind,
        "last_error_at": str(record.get("last_error_at") or "") or None,
        "last_ok_at": str(record.get("last_ok_at") or "") or None,
        "last_error_message": str(record.get("last_error_message") or ""),
        "unhealthy": bool(kind == "auth" or failures >= UNHEALTHY_CONSECUTIVE_FAILURES),
    }

def decider_fallback_notice(health: Mapping[str, Any] | None) -> str:
    """One short Chinese sentence for the chat when the decider fell back."""
    if not health or not health.get("unhealthy"):
        return ""
    reason = _NOTICE_REASON_ZH.get(str(health.get("last_error_kind") or ""), "服务商报错")
    return f"理解指令暂时用不了（{reason}），这次按普通聊天回答。可以到 设置 › 理解指令 看看。"
