"""personal_tools/sentry_state.py — alert records and persisted patrol state."""
from __future__ import annotations

import json
import logging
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
        self.is_paused = True
        until_dt = datetime.now(timezone.utc) + timedelta(hours=hours)
        self.paused_until = until_dt.isoformat()
        return self.paused_until

    def resume(self) -> None:
        self.is_paused = False
        self.paused_until = None

    def mute(self, source: str) -> bool:
        source = source.strip().lower()
        if source not in self.muted_sources:
            self.muted_sources.append(source)
            return True
        return False

    def unmute(self, source: str) -> bool:
        source = source.strip().lower()
        if source in self.muted_sources:
            self.muted_sources.remove(source)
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
