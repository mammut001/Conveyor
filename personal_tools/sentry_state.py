"""personal_tools/sentry_state.py — alert records and persisted patrol state."""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from conveyor.core.config import Settings

logger = logging.getLogger("conveyor.sentry")

STATE_FILE = "state/teammate_sentry_state.json"

# Chinese names shown to the owner; the English keys stay machine-readable
# (``/teammate mute`` takes the source key). Same wording as the web console.
SOURCE_LABELS = {
    "host.disk": "磁盘空间",
    "host.cpu": "CPU 负载",
    "host.service": "系统服务",
    "host.logs": "错误日志",
    "repo.git": "代码改动",
    "repo.ci": "自动构建",
}
SEVERITY_LABELS = {"critical": "严重", "warning": "警告", "info": "提示"}

PAUSE_HOURS_HINT = "请输入大于 0 的小时数，例如 5。"


def resolve_source_names(name: str) -> list[str]:
    """Map a mute name to known source keys.

    A name with no dot matches ``host.<name>`` and any other known source
    whose last segment is the same. A dotted name matches only that full key.
    """
    cleaned = name.strip().lower()
    if not cleaned:
        return []
    if "." in cleaned:
        return [cleaned] if cleaned in SOURCE_LABELS else []
    matched: list[str] = []
    host_key = f"host.{cleaned}"
    if host_key in SOURCE_LABELS:
        matched.append(host_key)
    for key in SOURCE_LABELS:
        if key != host_key and key.rsplit(".", 1)[-1] == cleaned:
            matched.append(key)
    return matched


def unknown_source_text(name: str) -> str:
    shorts: list[str] = []
    for key in SOURCE_LABELS:
        short = key.rsplit(".", 1)[-1]
        if short not in shorts:
            shorts.append(short)
    shown = name.strip() or "（空）"
    brief = "、".join(shorts)
    known = "、".join(SOURCE_LABELS)
    return f"未知告警源 `{shown}`。可用：{brief}，或完整名称 {known}。"


def acceptable_pause_hours(hours: float) -> bool:
    """True when hours is finite and can be added to a timestamp."""
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        return False
    if not math.isfinite(hours) or hours <= 0:
        return False
    try:
        timedelta(hours=float(hours))
    except (OverflowError, ValueError):
        return False
    return True


def parse_pause_hours(value: Any, *, default: float = 24.0) -> float | None:
    """Hours to pause. Blank means the default; anything unusable is None."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return None
    if not acceptable_pause_hours(hours):
        return None
    return hours


@dataclass
class SentryAlert:
    source: str  # e.g. "host.disk", "host.cpu", "host.service", "host.logs", "repo.git", "repo.ci"
    severity: str  # "info", "warning", "critical"
    title: str
    summary: str
    fingerprint: str
    suggested_actions: list[dict[str, str]] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass
class SentryState:
    is_paused: bool = False
    paused_until: str | None = None
    muted_sources: list[str] = field(default_factory=list)
    last_patrol_at: str | None = None
    last_alert_at: dict[str, float] = field(default_factory=dict)
    recent_alerts: list[dict[str, Any]] = field(default_factory=list)
    total_alerts_count: int = 0

    @classmethod
    def load(cls, settings: Settings) -> "SentryState":
        path = settings.codex_memory_root / STATE_FILE
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                is_paused=bool(data.get("is_paused", False)),
                paused_until=data.get("paused_until"),
                muted_sources=list(data.get("muted_sources", [])),
                last_patrol_at=data.get("last_patrol_at"),
                last_alert_at=dict(data.get("last_alert_at", {})),
                recent_alerts=list(data.get("recent_alerts", [])),
                total_alerts_count=int(data.get("total_alerts_count", 0)),
            )
        except Exception as exc:
            logger.warning("Failed to load sentry state from %s: %s", path, exc)
            return cls()

    def save(self, settings: Settings) -> None:
        path = settings.codex_memory_root / STATE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        try:
            data = asdict(self)
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:
            logger.error("Failed to save sentry state to %s: %s", path, exc)
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def is_effective_paused(self) -> bool:
        if not self.is_paused:
            return False
        if not self.paused_until:
            return True
        try:
            until_dt = datetime.fromisoformat(self.paused_until)
            if datetime.now(timezone.utc) >= until_dt:
                self.is_paused = False
                self.paused_until = None
                return False
            return True
        except Exception:
            return self.is_paused

    def pause(self, hours: float = 24.0) -> str:
        if not acceptable_pause_hours(hours):
            raise ValueError("pause hours must be finite and > 0")
        self.is_paused = True
        until_dt = datetime.now(timezone.utc) + timedelta(hours=hours)
        self.paused_until = until_dt.isoformat()
        return self.paused_until

    def resume(self) -> None:
        self.is_paused = False
        self.paused_until = None

    def mute(self, source: str) -> bool | None:
        """Mute a source. None when the name is unknown; False when already muted."""
        cleaned = source.strip().lower()
        keys = resolve_source_names(cleaned)
        if not keys:
            return None
        changed = False
        # A file may still hold the short name from before resolution.
        alias_shorts = {key.rsplit(".", 1)[-1] for key in keys}
        alias_shorts.add(cleaned)
        alias_shorts.difference_update(keys)
        if any(str(item).strip().lower() in alias_shorts for item in self.muted_sources):
            self.muted_sources = [
                item for item in self.muted_sources
                if str(item).strip().lower() not in alias_shorts
            ]
            changed = True
        for key in keys:
            if key not in self.muted_sources:
                self.muted_sources.append(key)
                changed = True
        return changed

    def unmute(self, source: str) -> bool | None:
        """Unmute a source. None when the name is unknown and not stored."""
        cleaned = source.strip().lower()
        keys = resolve_source_names(cleaned)
        if not keys:
            # Older state files stored free text such as "services"; it is still
            # the owner's entry, so it can be removed by the name they typed.
            stored = [item for item in self.muted_sources if str(item).strip().lower() == cleaned]
            if not cleaned or not stored:
                return None
            self.muted_sources = [
                item for item in self.muted_sources if str(item).strip().lower() != cleaned
            ]
            return True
        drop = set(keys)
        drop.add(cleaned)
        drop.update(key.rsplit(".", 1)[-1] for key in keys)
        kept = [item for item in self.muted_sources if str(item).strip().lower() not in drop]
        if len(kept) == len(self.muted_sources):
            return False
        self.muted_sources = kept
        return True

    def source_is_muted(self, source: str) -> bool:
        """True when this alert source is muted, including a stored short name."""
        wanted = source.strip().lower()
        for item in self.muted_sources:
            cleaned = str(item).strip().lower()
            if cleaned == wanted or wanted in resolve_source_names(cleaned):
                return True
        return False

    def can_alert(self, fingerprint: str, cooldown_seconds: float) -> bool:
        last = self.last_alert_at.get(fingerprint, 0.0)
        return (time.time() - last) >= cooldown_seconds

    def record_alert(self, alert: SentryAlert) -> None:
        self.last_alert_at[alert.fingerprint] = time.time()
        self.total_alerts_count += 1
        entry = {
            "source": alert.source,
            "severity": alert.severity,
            "title": alert.title,
            "summary": alert.summary,
            "fingerprint": alert.fingerprint,
            "created_at": alert.created_at,
        }
        self.recent_alerts.insert(0, entry)
        if len(self.recent_alerts) > 20:
            self.recent_alerts = self.recent_alerts[:20]
