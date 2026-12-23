"""SQLite schema, migrations, and connections for personal tools."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from conveyor.core.config import Settings

logger = logging.getLogger("personal_tools.store")

DB_FILENAME = "personal_tools.db"

# Columns added by P3.2 delivery migration.
_REMINDER_DELIVERY_COLUMNS = {
    "channel", "chat_id", "delivered_at", "delivery_status",
    "delivery_error", "retry_count",
}


def db_path(settings: Settings) -> Path:
    return settings.codex_memory_root / DB_FILENAME


def _connect(settings: Settings) -> sqlite3.Connection:
    path = db_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _existing_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_reminders(conn: sqlite3.Connection) -> None:
    """Add delivery columns to existing reminders table if missing."""
    existing = _existing_columns(conn, "reminders")
    needed = _REMINDER_DELIVERY_COLUMNS - existing
    if not needed:
        return
    for col in sorted(needed):
        if col in ("channel", "chat_id"):
            conn.execute(f"ALTER TABLE reminders ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        elif col == "delivered_at":
            conn.execute(f"ALTER TABLE reminders ADD COLUMN delivered_at TEXT")
        elif col == "delivery_status":
            conn.execute(f"ALTER TABLE reminders ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'pending'")
        elif col == "delivery_error":
            conn.execute(f"ALTER TABLE reminders ADD COLUMN delivery_error TEXT")
        elif col == "retry_count":
            conn.execute(f"ALTER TABLE reminders ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    logger.info("Migrated reminders table: added %s", sorted(needed))


def _migrate_briefing_runs(conn: sqlite3.Connection) -> None:
    """Add failure_count to an existing briefing_runs table if missing."""
    existing = _existing_columns(conn, "briefing_runs")
    if not existing or "failure_count" in existing:
        return
    conn.execute(
        "ALTER TABLE briefing_runs ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0"
    )
    conn.commit()
    logger.info("Migrated briefing_runs table: added failure_count")


def init_db(settings: Settings) -> None:
    with _connect(settings) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operator_id TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_notes_operator_created
                ON notes(operator_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operator_id TEXT NOT NULL,
                text TEXT NOT NULL,
                due_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT '',
                chat_id TEXT NOT NULL DEFAULT '',
                delivered_at TEXT,
                delivery_status TEXT NOT NULL DEFAULT 'pending',
                delivery_error TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_reminders_operator_due
                ON reminders(operator_id, due_at);
            CREATE INDEX IF NOT EXISTS idx_reminders_status
                ON reminders(operator_id, status, due_at);

            -- P3.5 Daily Briefing tables
            CREATE TABLE IF NOT EXISTS briefing_settings (
                operator_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                local_time TEXT NOT NULL DEFAULT '09:00',
                channel TEXT NOT NULL DEFAULT '',
                chat_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS briefing_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operator_id TEXT NOT NULL,
                local_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'sent',
                sent_at TEXT NOT NULL,
                error TEXT,
                failure_count INTEGER NOT NULL DEFAULT 0,
                UNIQUE(operator_id, local_date)
            );
            CREATE INDEX IF NOT EXISTS idx_briefing_runs_operator_date
                ON briefing_runs(operator_id, local_date);

            -- P3.9 Project Profiles tables
            CREATE TABLE IF NOT EXISTS project_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operator_id TEXT NOT NULL,
                name TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'generic',
                description TEXT NOT NULL DEFAULT '',
                github_repo TEXT NOT NULL DEFAULT '',
                appstore_url TEXT NOT NULL DEFAULT '',
                keywords TEXT NOT NULL DEFAULT '[]',
                notes_query TEXT NOT NULL DEFAULT '',
                gmail_query TEXT NOT NULL DEFAULT '',
                default_branch TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_project_profiles_operator
                ON project_profiles(operator_id, enabled);

            CREATE TABLE IF NOT EXISTS active_projects (
                operator_id TEXT PRIMARY KEY,
                project_id INTEGER NOT NULL,
                FOREIGN KEY (project_id) REFERENCES project_profiles(id)
            );

            -- Topic Watches (proactive search & push)
            CREATE TABLE IF NOT EXISTS topic_watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operator_id TEXT NOT NULL,
                topic TEXT NOT NULL,
                interval_minutes INTEGER NOT NULL DEFAULT 360,
                channel TEXT NOT NULL DEFAULT 'telegram',
                chat_id TEXT NOT NULL DEFAULT '',
                last_checked_at TEXT,
                last_digest TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_topic_watches_operator
                ON topic_watches(operator_id, status);
            CREATE INDEX IF NOT EXISTS idx_topic_watches_due
                ON topic_watches(status, last_checked_at);
            """
        )
        conn.commit()
        _migrate_reminders(conn)
        _migrate_briefing_runs(conn)
        # Delivery index must exist after migration adds the column.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reminders_delivery "
            "ON reminders(delivery_status, status, due_at)"
        )
        conn.commit()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
