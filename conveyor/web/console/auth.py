"""Bearer-token failure limiting for the Web Console."""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger("conveyor.web")


def _int_env_or(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Ignoring non-numeric %s=%r", name, raw)
        return default


class AuthFailureLimiter:
    """Per-address limiter for failed bearer-token attempts.

    The console has one shared token and no per-user identity, so a wrong
    token is rejected immediately and repeated failures from one address are
    answered with 429 instead. Every failure is logged, which the previous
    gate did not do at all.
    """

    def __init__(self, *, max_failures: int = 20, window_seconds: float = 300.0) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_seconds = max(1.0, float(window_seconds))
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        kept = [t for t in self._failures.get(key, ()) if now - t < self.window_seconds]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)
        return kept

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return len(self._recent(key, now)) >= self.max_failures

    def record_failure(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            recent = self._recent(key, now)
            recent.append(now)
            self._failures[key] = recent
            return len(recent)

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
