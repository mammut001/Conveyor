"""SQLite schema and CRUD helpers for scheduled routines."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

from conveyor.automation.routines_cron import next_fire, validate_cron

logger = logging.getLogger("conveyor.routines")

DB_FILENAME = "routines.db"
MAX_ROUTINES = 50
ALLOWED_DELIVERY = ("web", "telegram", "feishu")


def db_path(settings: Any) -> Path:
    return Path(settings.codex_memory_root) / DB_FILENAME


def _connect(settings: Any) -> sqlite3.Connection:
    path = db_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    if path.is_file():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return conn


def init_db(settings: Any) -> None:
    conn = _connect(settings)
    try:
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS routines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    schedule_cron TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    deliver_json TEXT NOT NULL DEFAULT '["web"]',
                    origin_channel TEXT NOT NULL DEFAULT 'web',
                    origin_chat_id TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_run_at TEXT,
                    next_run_at TEXT,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_routines_next_run
                    ON routines(enabled, next_run_at);

                CREATE TABLE IF NOT EXISTS routine_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    routine_id INTEGER NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output TEXT NOT NULL,
                    approval_id TEXT,
                    delivery_json TEXT NOT NULL DEFAULT '{}',
                    read_at TEXT,
                    approval_status TEXT,
                    trigger TEXT NOT NULL DEFAULT 'schedule',
                    FOREIGN KEY(routine_id) REFERENCES routines(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_routine_runs_routine_started
                    ON routine_runs(routine_id, started_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_routine_runs_inbox
                    ON routine_runs(read_at, started_at DESC, id DESC);

                -- Routine-generated tool approvals, persisted so they survive
                -- a web console restart (the live store is in-memory).
                CREATE TABLE IF NOT EXISTS routine_approvals (
                    token TEXT PRIMARY KEY,
                    routine_id INTEGER NOT NULL,
                    tool_name TEXT NOT NULL,
                    arg TEXT NOT NULL,
                    operator_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE INDEX IF NOT EXISTS idx_routine_approvals_status
                    ON routine_approvals(status, expires_at);

                CREATE TABLE IF NOT EXISTS routine_hooks (
                    routine_id INTEGER PRIMARY KEY REFERENCES routines(id) ON DELETE CASCADE,
                    hook_id TEXT UNIQUE NOT NULL,
                    secret TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_fired_at TEXT,
                    fire_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_routine_hooks_hook_id
                    ON routine_hooks(hook_id);

                CREATE TABLE IF NOT EXISTS routine_hook_deliveries (
                    hook_id TEXT NOT NULL,
                    delivery_id TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY(hook_id, delivery_id)
                );
                CREATE INDEX IF NOT EXISTS idx_routine_hook_deliveries_received_at
                    ON routine_hook_deliveries(received_at);
                """
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(routine_runs)").fetchall()}
            if "trigger" not in cols:
                conn.execute("ALTER TABLE routine_runs ADD COLUMN trigger TEXT NOT NULL DEFAULT 'schedule'")
            routine_cols = {r[1] for r in conn.execute("PRAGMA table_info(routines)").fetchall()}
            if "running_since" not in routine_cols:
                conn.execute("ALTER TABLE routines ADD COLUMN running_since TEXT")

            # Backfill runs decided before run status tracked the decision.
            for decision, run_status in APPROVAL_RUN_STATUS.items():
                conn.execute(
                    "UPDATE routine_runs SET status = ? "
                    "WHERE status = 'approval_pending' AND approval_status = ?",
                    (run_status, decision),
                )
    finally:
        conn.close()


def _row_to_routine(row: sqlite3.Row | dict) -> dict[str, Any]:
    item = dict(row)
    try:
        item["deliver"] = json.loads(item.get("deliver_json") or "[]")
    except Exception:
        item["deliver"] = ["web"]
    item["schedule"] = item.get("schedule_cron", "")
    # Routines created in an agent's conversation carry that agent's id.
    origin = str(item.get("origin_chat_id") or "")
    item["agent_id"] = origin[len("agent-"):] if item.get("origin_channel") == "web" and origin.startswith("agent-") else None
    item["enabled"] = bool(item.get("enabled", 1))
    if item.get("hook_id"):
        item["hook"] = {
            "hook_id": item["hook_id"],
            "created_at": item.get("hook_created_at") or item.get("created_at"),
            "last_fired_at": item.get("hook_last_fired_at"),
            "fire_count": int(item.get("hook_fire_count") or 0),
        }
    elif "hook" in item:
        pass
    else:
        item["hook"] = None
    item.pop("secret", None)
    item.pop("hook_created_at", None)
    item.pop("hook_last_fired_at", None)
    item.pop("hook_fire_count", None)
    return item


def _row_to_run(row: sqlite3.Row | dict) -> dict[str, Any]:
    item = dict(row)
    try:
        item["delivery"] = json.loads(item.get("delivery_json") or "{}")
    except Exception:
        item["delivery"] = {}
    item["trigger"] = item.get("trigger", "schedule")
    return item


def create_routine(
    settings: Any,
    name: str,
    schedule: str,
    prompt: str,
    deliver: list[str] | None = None,
    origin_channel: str = "web",
    origin_chat_id: str = "",
    enabled: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create a new routine. Validates name, cron, prompt, and limits."""
    init_db(settings)
    name = (name or "").strip()
    if not name or len(name) > 80:
        raise ValueError("name must be 1-80 characters")

    prompt = (prompt or "").strip()
    if not prompt or len(prompt) > 2000:
        raise ValueError("prompt must be 1-2000 characters")

    validate_cron(schedule)

    if deliver is not None and not isinstance(deliver, (list, tuple)):
        raise ValueError("deliver must be a list of channels")
    deliver_list: list[str] = []
    for item in deliver or ["web"]:
        channel_name = str(item).strip().lower()
        if channel_name not in ALLOWED_DELIVERY:
            raise ValueError(f"unsupported delivery channel: {channel_name!r} (allowed: web, telegram, feishu)")
        if channel_name not in deliver_list:
            deliver_list.append(channel_name)
    if "web" not in deliver_list:
        deliver_list.insert(0, "web")

    now_dt = now or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    tz_name = getattr(settings, "user_timezone", "America/Toronto")
    next_run_iso = next_fire(schedule, now_dt, tz_name).isoformat() if enabled else None

    conn = _connect(settings)
    try:
        with conn:
            count = conn.execute("SELECT count(*) FROM routines").fetchone()[0]
            if count >= MAX_ROUTINES:
                raise ValueError(f"maximum of {MAX_ROUTINES} routines reached (limit {MAX_ROUTINES})")

            cur = conn.execute(
                """
                INSERT INTO routines (
                    name, schedule_cron, prompt, deliver_json, origin_channel, origin_chat_id,
                    enabled, created_at, updated_at, next_run_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    schedule,
                    prompt,
                    json.dumps(deliver_list),
                    origin_channel or "web",
                    str(origin_chat_id or ""),
                    1 if enabled else 0,
                    now_iso,
                    now_iso,
                    next_run_iso,
                ),
            )
            routine_id = cur.lastrowid
        return get_routine(settings, routine_id)
    finally:
        conn.close()


def list_routines(settings: Any) -> list[dict[str, Any]]:
    """List all routines with latest run status and hook info (no secret)."""
    init_db(settings)
    conn = _connect(settings)
    try:
        rows = conn.execute(
            """
            SELECT r.*,
                (SELECT status FROM routine_runs WHERE routine_id = r.id ORDER BY started_at DESC, id DESC LIMIT 1) as last_run_status,
                rh.hook_id, rh.created_at as hook_created_at, rh.last_fired_at as hook_last_fired_at, rh.fire_count as hook_fire_count
            FROM routines r
            LEFT JOIN routine_hooks rh ON rh.routine_id = r.id
            ORDER BY r.id ASC
            """
        ).fetchall()
        return [_row_to_routine(row) for row in rows]
    finally:
        conn.close()


def get_routine(settings: Any, routine_id: int) -> dict[str, Any] | None:
    init_db(settings)
    conn = _connect(settings)
    try:
        row = conn.execute(
            """
            SELECT r.*,
                (SELECT status FROM routine_runs WHERE routine_id = r.id ORDER BY started_at DESC, id DESC LIMIT 1) as last_run_status,
                rh.hook_id, rh.created_at as hook_created_at, rh.last_fired_at as hook_last_fired_at, rh.fire_count as hook_fire_count
            FROM routines r
            LEFT JOIN routine_hooks rh ON rh.routine_id = r.id
            WHERE r.id = ?
            """,
            (routine_id,),
        ).fetchone()
        return _row_to_routine(row) if row else None
    finally:
        conn.close()


def pause_routine(settings: Any, routine_id: int, now: datetime | None = None) -> dict[str, Any] | None:
    init_db(settings)
    now_iso = (now or datetime.now(timezone.utc)).isoformat()
    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute(
                "UPDATE routines SET enabled = 0, updated_at = ? WHERE id = ?",
                (now_iso, routine_id),
            )
            if cur.rowcount == 0:
                return None
        return get_routine(settings, routine_id)
    finally:
        conn.close()


def resume_routine(settings: Any, routine_id: int, now: datetime | None = None) -> dict[str, Any] | None:
    init_db(settings)
    now_dt = now or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    tz_name = getattr(settings, "user_timezone", "America/Toronto")
    conn = _connect(settings)
    try:
        with conn:
            row = conn.execute("SELECT * FROM routines WHERE id = ?", (routine_id,)).fetchone()
            if not row:
                return None
            next_run_iso = next_fire(row["schedule_cron"], now_dt, tz_name).isoformat()
            conn.execute(
                """
                UPDATE routines
                SET enabled = 1, consecutive_failures = 0, next_run_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_run_iso, now_iso, routine_id),
            )
        return get_routine(settings, routine_id)
    finally:
        conn.close()


def delete_routine(settings: Any, routine_id: int) -> bool:
    init_db(settings)
    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute("DELETE FROM routines WHERE id = ?", (routine_id,))
            if cur.rowcount <= 0:
                return False
            conn.execute("DELETE FROM routine_hooks WHERE routine_id = ?", (routine_id,))
            # Undecided approvals of a deleted routine must not stay executable.
            from conveyor.core.tool_confirm import pop_pending
            for row in conn.execute(
                "SELECT token FROM routine_approvals WHERE routine_id = ? AND status = 'pending'",
                (routine_id,),
            ).fetchall():
                pop_pending(row["token"])
            conn.execute(
                "UPDATE routine_approvals SET status = 'cancelled' WHERE routine_id = ? AND status = 'pending'",
                (routine_id,),
            )
            return True
    finally:
        conn.close()


# Final run status once a routine's pending approval is resolved, so the
# routine card / API no longer show a stale ``approval_pending``.
APPROVAL_RUN_STATUS = {
    "approved": "executed",
    "denied": "denied",
    "expired": "expired",
    "cancelled": "cancelled",
}


def _run_status_for_decision(decision: str) -> str:
    return APPROVAL_RUN_STATUS.get(decision, "approval_pending")


INTERRUPTED_OUTPUT = "服务重启时中断，这次没有完成。可以手动再运行一次。"


def init_routine_schedules(settings: Any, now: datetime | None = None) -> None:
    """Record runs cut short or missed while the service was down, then move next_run_at forward.

    Interrupted runs are recorded, never repeated: the routine may already have sent something.
    """
    init_db(settings)
    now_dt = now or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    cutoff_iso = (now_dt - timedelta(minutes=10)).isoformat()
    tz_name = getattr(settings, "user_timezone", "America/Toronto")

    # (routine_id, started_at, status, output). Recorded after this connection
    # closes: record_run opens its own connection and would wait on our lock.
    records: list[tuple[int, str, str, str]] = []
    conn = _connect(settings)
    try:
        with conn:
            for r in conn.execute(
                "SELECT id, running_since FROM routines WHERE running_since IS NOT NULL"
            ).fetchall():
                records.append((r["id"], r["running_since"], "interrupted", INTERRUPTED_OUTPUT))
            conn.execute("UPDATE routines SET running_since = NULL WHERE running_since IS NOT NULL")

            rows = conn.execute(
                """
                SELECT id, schedule_cron, next_run_at
                FROM routines
                WHERE enabled = 1
                """
            ).fetchall()
            for r in rows:
                r_id = r["id"]
                cron = r["schedule_cron"]
                curr_next = r["next_run_at"]
                if not curr_next or curr_next < cutoff_iso:
                    if curr_next:
                        missed_output = f"服务当时没有运行，错过了 {format_local(settings, curr_next)} 的这次任务。"
                        records.append((r_id, now_iso, "missed", missed_output))
                    new_next = next_fire(cron, now_dt, tz_name).isoformat()
                    conn.execute(
                        "UPDATE routines SET next_run_at = ?, updated_at = ? WHERE id = ?",
                        (new_next, now_iso, r_id),
                    )
    finally:
        conn.close()

    from conveyor.automation.routines_runs import record_run

    for routine_id, started_at, status, output in records:
        try:
            record_run(
                settings,
                routine_id=routine_id,
                started_at=started_at,
                finished_at=now_iso,
                status=status,
                output=output,
            )
        except Exception:
            # The routine was deleted after it was read above.
            logger.exception("Could not record %s run for routine #%s", status, routine_id)


def request_run_now(settings: Any, routine_id: int, now: datetime | None = None) -> dict[str, Any] | None:
    """Queue an immediate run: the web console worker picks it up on its next tick.

    Used by the ``routine.run`` chat tool, which may execute in the Telegram or
    Feishu bot process. Routines must only execute inside the web console,
    because approvals they create are held in that process's memory.
    """
    init_db(settings)
    now_iso = (now or datetime.now(timezone.utc)).isoformat()
    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute(
                "UPDATE routines SET next_run_at = ?, updated_at = ? WHERE id = ? AND enabled = 1",
                (now_iso, now_iso, routine_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM routines WHERE id = ?", (routine_id,)).fetchone()
            return _row_to_routine(row)
    finally:
        conn.close()


def format_local(settings: Any, iso_value: str | None) -> str:
    """Render a stored UTC ISO timestamp in the operator's timezone."""
    if not iso_value:
        return "—"
    try:
        tz = ZoneInfo(getattr(settings, "user_timezone", "America/Toronto") or "America/Toronto")
        return datetime.fromisoformat(iso_value).astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        return str(iso_value)
