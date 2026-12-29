"""SQLite store for the cross-channel approval relay."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

logger = logging.getLogger("conveyor.approval_relay")

_HOUSEKEEPING_INTERVAL_SECONDS = 3600.0
_last_housekeeping: float = 0.0
_housekeeping_lock = threading.Lock()
_schema_ready: set[str] = set()
_schema_lock = threading.Lock()

def is_relay_enabled(settings: Any) -> bool:
    """Return True only if both approval_relay and approval_inbox are enabled."""
    if settings is None:
        return False
    return bool(
        getattr(settings, "approval_relay_enabled", False)
        and getattr(settings, "approval_inbox_enabled", False)
    )


def db_path(settings: Any) -> Path:
    """Return the Path to the shared relay database."""
    configured = getattr(settings, "approval_relay_db", None)
    if configured:
        return Path(configured)
    memory_root = getattr(settings, "codex_memory_root", Path("~/.codex"))
    return Path(memory_root) / "approval_relay.db"


def _connect(settings: Any) -> sqlite3.Connection:
    """Connect to SQLite database with WAL and 0600 permissions."""
    path = db_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()

    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    # journal_mode does not wait on the busy handler. Another connection
    # (the fake-bot presser, or the other bot process) makes this fail
    # immediately with "database is locked" unless we retry.
    deadline = time.monotonic() + 10.0
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)

    key = str(path)
    if key in _schema_ready and not is_new:
        return conn
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass

    with _schema_lock, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS relay_approvals (
                token TEXT PRIMARY KEY,
                origin_channel TEXT NOT NULL,
                origin_pid INTEGER NOT NULL,
                origin_instance TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                summary TEXT NOT NULL,
                arg_preview TEXT NOT NULL,
                danger TEXT NOT NULL,
                source TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL,
                decided_via TEXT,
                decided_by TEXT,
                decided_at REAL,
                claimed_at REAL,
                result_preview TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS relay_notifications (
                token TEXT NOT NULL,
                channel TEXT NOT NULL,
                target TEXT NOT NULL,
                external_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (token, channel, external_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_relay_approvals_status_expires ON relay_approvals(status, expires_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_relay_approvals_claimed ON relay_approvals(claimed_at, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_relay_notifications_token ON relay_notifications(token)"
        )

    # Throttled housekeeping (prune > 7 days)
    global _last_housekeeping
    now = time.time()
    if now - _last_housekeeping > _HOUSEKEEPING_INTERVAL_SECONDS:
        with _housekeeping_lock:
            if now - _last_housekeeping > _HOUSEKEEPING_INTERVAL_SECONDS:
                _last_housekeeping = now
                try:
                    cutoff = now - 7 * 86_400
                    with conn:
                        conn.execute("DELETE FROM relay_approvals WHERE created_at < ?", (cutoff,))
                        conn.execute("DELETE FROM relay_notifications WHERE created_at < ?", (cutoff,))
                except Exception:
                    logger.debug("Housekeeping pruning failed", exc_info=True)

    _schema_ready.add(key)
    return conn


def _record_notification(
    settings: Any,
    token: str,
    channel: str,
    target: str,
    external_id: str,
) -> None:
    try:
        conn = _connect(settings)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO relay_notifications (
                        token, channel, target, external_id, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (token, channel, target, external_id, time.time()),
                )
        finally:
            conn.close()
    except Exception:
        logger.debug("Failed to record notification for token %s", token, exc_info=True)
