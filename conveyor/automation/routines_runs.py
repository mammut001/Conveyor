"""Routine run history recording and inbox queries."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from conveyor.automation.routines_store import _connect, _row_to_run, init_db
from conveyor.core.redaction import redact_text, truncate

MAX_RUNS_PER_ROUTINE = 20
MAX_CONSECUTIVE_FAILURES = 3
# Inbox-only records: they are not runs, so last_run_at and failures stay as they were.
INBOX_ONLY_STATUSES = ("interrupted", "missed")


def record_run(
    settings: Any,
    routine_id: int,
    started_at: str,
    finished_at: str,
    status: str,
    output: str,
    approval_id: str | None = None,
    delivery: dict | None = None,
    approval_status: str | None = None,
    trigger: str = "schedule",
) -> dict[str, Any]:
    """Record a routine run, auto-pause on 3 consecutive errors, and prune runs beyond 20."""
    init_db(settings)
    safe_output = truncate(redact_text(output or ""), 4_000)
    del_json = json.dumps(delivery or {})

    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute(
                """
                INSERT INTO routine_runs (
                    routine_id, started_at, finished_at, status, output,
                    approval_id, delivery_json, approval_status, trigger
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    routine_id,
                    started_at,
                    finished_at,
                    status,
                    safe_output,
                    approval_id,
                    del_json,
                    approval_status,
                    trigger,
                ),
            )
            run_id = cur.lastrowid

            # Update failure counts and auto-pause
            row = conn.execute(
                "SELECT consecutive_failures, enabled FROM routines WHERE id = ?",
                (routine_id,),
            ).fetchone()
            if row and status not in INBOX_ONLY_STATUSES:
                failures = row["consecutive_failures"]
                enabled = row["enabled"]
                if status == "error":
                    failures += 1
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        enabled = 0
                else:
                    failures = 0
                conn.execute(
                    """
                    UPDATE routines
                    SET last_run_at = ?, consecutive_failures = ?, enabled = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (finished_at, failures, enabled, finished_at, routine_id),
                )

            # Prune runs beyond MAX_RUNS_PER_ROUTINE
            conn.execute(
                """
                DELETE FROM routine_runs
                WHERE routine_id = ?
                  AND id NOT IN (
                    SELECT id FROM routine_runs
                    WHERE routine_id = ?
                    ORDER BY started_at DESC, id DESC
                    LIMIT ?
                  )
                """,
                (routine_id, routine_id, MAX_RUNS_PER_ROUTINE),
            )

            run_row = conn.execute("SELECT * FROM routine_runs WHERE id = ?", (run_id,)).fetchone()
            return _row_to_run(run_row)
    finally:
        conn.close()


def list_inbox(settings: Any, limit: int = 50) -> tuple[list[dict[str, Any]], int]:
    """Return inbox items across routines with resolved approval status and unread count."""
    init_db(settings)
    from conveyor.core.tool_confirm import get_pending

    conn = _connect(settings)
    try:
        rows = conn.execute(
            """
            SELECT rr.*, r.name as routine_name
            FROM routine_runs rr
            JOIN routines r ON rr.routine_id = r.id
            ORDER BY rr.started_at DESC, rr.id DESC
            LIMIT ?
            """,
            (max(1, min(200, limit)),),
        ).fetchall()

        unread = conn.execute(
            "SELECT count(*) FROM routine_runs WHERE read_at IS NULL"
        ).fetchone()[0]

        items: list[dict[str, Any]] = []
        for r in rows:
            item = _row_to_run(r)
            item["routine_name"] = r["routine_name"]
            approval_id = item.get("approval_id")
            if approval_id:
                recorded_status = item.get("approval_status")
                if recorded_status and recorded_status != "pending":
                    item["approval"] = {"id": approval_id, "status": recorded_status}
                else:
                    # Only decidable while it is live in this process's store.
                    pending = get_pending(approval_id)
                    if pending is not None:
                        item["approval"] = {
                            "id": approval_id,
                            "status": "pending",
                            "expires_at": datetime.fromtimestamp(pending.expires_at, timezone.utc).isoformat(),
                        }
                    else:
                        item["approval"] = {"id": approval_id, "status": "expired"}
                        item["approval_status"] = "expired"
            else:
                item["approval"] = None
            items.append(item)

        return items, int(unread)
    finally:
        conn.close()


def mark_inbox_read(settings: Any, run_id: int, now: datetime | None = None) -> bool:
    init_db(settings)
    now_iso = (now or datetime.now(timezone.utc)).isoformat()
    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute(
                "UPDATE routine_runs SET read_at = ? WHERE id = ? AND read_at IS NULL",
                (now_iso, run_id),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def mark_inbox_read_all(settings: Any, now: datetime | None = None) -> int:
    init_db(settings)
    now_iso = (now or datetime.now(timezone.utc)).isoformat()
    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute(
                "UPDATE routine_runs SET read_at = ? WHERE read_at IS NULL",
                (now_iso,),
            )
            return cur.rowcount
    finally:
        conn.close()


def unread_inbox_count(settings: Any) -> int:
    init_db(settings)
    conn = _connect(settings)
    try:
        row = conn.execute("SELECT count(*) FROM routine_runs WHERE read_at IS NULL").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()
