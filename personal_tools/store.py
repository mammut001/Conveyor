"""personal_tools/store.py — SQLite backing store for local personal tools."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from conveyor.core.config import Settings
from personal_tools.store_schema import (
    DB_FILENAME,
    _REMINDER_DELIVERY_COLUMNS,
    _connect,
    _existing_columns,
    _migrate_briefing_runs,
    _migrate_reminders,
    _utc_now,
    db_path,
    init_db,
    logger,
)
from personal_tools.store_rows import (
    BriefingSettingsRow,
    NoteRow,
    PROJECT_TYPES,
    ProjectProfileRow,
    ReminderRow,
    TopicWatchRow,
    _briefing_settings_from_row,
    _note_from_row,
    _project_profile_from_row,
    _reminder_from_row,
    _topic_watch_from_row,
)


class PersonalToolsStore:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        init_db(settings)

    def add_note(self, operator_id: str, text: str) -> NoteRow:
        now = _utc_now()
        with _connect(self._settings) as conn:
            cur = conn.execute(
                "INSERT INTO notes (operator_id, text, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (operator_id, text, now, now),
            )
            conn.commit()
            row_id = int(cur.lastrowid)
        return NoteRow(id=row_id, operator_id=operator_id, text=text, created_at=now, updated_at=now)

    def search_notes(self, operator_id: str, query: str, *, limit: int = 20) -> list[NoteRow]:
        pattern = f"%{query.strip()}%"
        with _connect(self._settings) as conn:
            rows = conn.execute(
                """
                SELECT id, operator_id, text, created_at, updated_at
                FROM notes
                WHERE operator_id = ? AND text LIKE ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (operator_id, pattern, limit),
            ).fetchall()
        return [_note_from_row(r) for r in rows]

    def list_recent_notes(self, operator_id: str, *, limit: int = 10) -> list[NoteRow]:
        with _connect(self._settings) as conn:
            rows = conn.execute(
                """
                SELECT id, operator_id, text, created_at, updated_at
                FROM notes
                WHERE operator_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (operator_id, limit),
            ).fetchall()
        return [_note_from_row(r) for r in rows]

    def delete_note(self, operator_id: str, note_id: int) -> bool:
        with _connect(self._settings) as conn:
            cur = conn.execute(
                "DELETE FROM notes WHERE id = ? AND operator_id = ?",
                (note_id, operator_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def get_note(self, operator_id: str, note_id: int) -> NoteRow | None:
        with _connect(self._settings) as conn:
            row = conn.execute(
                """
                SELECT id, operator_id, text, created_at, updated_at
                FROM notes WHERE id = ? AND operator_id = ?
                """,
                (note_id, operator_id),
            ).fetchone()
        return _note_from_row(row) if row else None

    def create_reminder(
        self,
        operator_id: str,
        text: str,
        due_at: datetime,
        *,
        channel: str = "",
        chat_id: str = "",
    ) -> ReminderRow:
        now = _utc_now()
        due_iso = due_at.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        with _connect(self._settings) as conn:
            cur = conn.execute(
                """
                INSERT INTO reminders
                    (operator_id, text, due_at, status, created_at, channel, chat_id,
                     delivery_status, retry_count)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, 'pending', 0)
                """,
                (operator_id, text, due_iso, now, channel, chat_id),
            )
            conn.commit()
            row_id = int(cur.lastrowid)
        return ReminderRow(
            id=row_id,
            operator_id=operator_id,
            text=text,
            due_at=due_iso,
            status="pending",
            created_at=now,
            channel=channel,
            chat_id=chat_id,
            delivery_status="pending",
            retry_count=0,
        )

    def list_reminders(
        self,
        operator_id: str,
        *,
        limit: int = 20,
        status: str | None = None,
    ) -> list[ReminderRow]:
        select = """
            SELECT id, operator_id, text, due_at, status, created_at,
                   channel, chat_id, delivered_at, delivery_status,
                   delivery_error, retry_count
            FROM reminders
        """
        with _connect(self._settings) as conn:
            if status is not None:
                rows = conn.execute(
                    f"""
                    {select}
                    WHERE operator_id = ? AND status = ?
                    ORDER BY due_at ASC
                    LIMIT ?
                    """,
                    (operator_id, status, limit),
                ).fetchall()
            else:
                # Pending fills the limit first. Leftover slots are the most
                # recently due finished rows, not the oldest ones.
                pending = conn.execute(
                    f"""
                    {select}
                    WHERE operator_id = ? AND status = 'pending'
                    ORDER BY due_at ASC, id ASC
                    LIMIT ?
                    """,
                    (operator_id, limit),
                ).fetchall()
                rows = list(pending)
                remaining = limit - len(rows)
                if remaining > 0:
                    finished = conn.execute(
                        f"""
                        {select}
                        WHERE operator_id = ? AND status != 'pending'
                        ORDER BY due_at DESC, id DESC
                        LIMIT ?
                        """,
                        (operator_id, remaining),
                    ).fetchall()
                    rows.extend(finished)
        return [_reminder_from_row(r) for r in rows]

    def cancel_reminder(self, operator_id: str, reminder_id: int) -> bool:
        with _connect(self._settings) as conn:
            cur = conn.execute(
                """
                UPDATE reminders SET status = 'cancelled'
                WHERE id = ? AND operator_id = ? AND status = 'pending'
                """,
                (reminder_id, operator_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def list_due_reminders(self, operator_id: str, *, now: datetime | None = None) -> list[ReminderRow]:
        ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        with _connect(self._settings) as conn:
            rows = conn.execute(
                """
                SELECT id, operator_id, text, due_at, status, created_at,
                       channel, chat_id, delivered_at, delivery_status,
                       delivery_error, retry_count
                FROM reminders
                WHERE operator_id = ? AND status = 'pending' AND due_at <= ?
                ORDER BY due_at ASC
                """,
                (operator_id, ref),
            ).fetchall()
        return [_reminder_from_row(r) for r in rows]

    def list_due_deliverable_reminders(self, *, now: datetime | None = None) -> list[ReminderRow]:
        """Return all pending reminders that are due and have channel/chat_id set."""
        ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        with _connect(self._settings) as conn:
            rows = conn.execute(
                """
                SELECT id, operator_id, text, due_at, status, created_at,
                       channel, chat_id, delivered_at, delivery_status,
                       delivery_error, retry_count
                FROM reminders
                WHERE status = 'pending'
                  AND delivery_status IN ('pending', 'failed')
                  AND due_at <= ?
                  AND channel != ''
                  AND chat_id != ''
                  AND retry_count < 3
                ORDER BY due_at ASC
                """,
                (ref,),
            ).fetchall()
        return [_reminder_from_row(r) for r in rows]

    def get_reminder(self, reminder_id: int) -> ReminderRow | None:
        """Fetch a single reminder row by id."""
        with _connect(self._settings) as conn:
            row = conn.execute(
                """
                SELECT id, operator_id, text, due_at, status, created_at,
                       channel, chat_id, delivered_at, delivery_status,
                       delivery_error, retry_count
                FROM reminders
                WHERE id = ?
                """,
                (reminder_id,),
            ).fetchone()
        return _reminder_from_row(row) if row else None

    def mark_reminder_done(self, reminder_id: int, delivered_at: str) -> bool:
        with _connect(self._settings) as conn:
            cur = conn.execute(
                """
                UPDATE reminders
                SET delivery_status = 'delivered', delivered_at = ?, status = 'done'
                WHERE id = ? AND status = 'pending'
                """,
                (delivered_at, reminder_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def mark_reminder_failed(self, reminder_id: int, error: str, retry_count: int) -> bool:
        with _connect(self._settings) as conn:
            cur = conn.execute(
                """
                UPDATE reminders
                SET delivery_status = 'failed', delivery_error = ?, retry_count = ?
                WHERE id = ? AND status = 'pending'
                """,
                (error, retry_count, reminder_id),
            )
            conn.commit()
            return cur.rowcount > 0

    # --- P3.5 Daily Briefing methods ---

    def get_briefing_settings(self, operator_id: str) -> BriefingSettingsRow | None:
        with _connect(self._settings) as conn:
            row = conn.execute(
                "SELECT * FROM briefing_settings WHERE operator_id = ?",
                (operator_id,),
            ).fetchone()
        return _briefing_settings_from_row(row) if row else None

    def update_briefing_settings(
        self,
        operator_id: str,
        *,
        enabled: bool,
        local_time: str = "09:00",
        channel: str = "",
        chat_id: str = "",
    ) -> BriefingSettingsRow:
        now = _utc_now()
        with _connect(self._settings) as conn:
            conn.execute(
                """
                INSERT INTO briefing_settings (operator_id, enabled, local_time, channel, chat_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(operator_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    local_time = excluded.local_time,
                    channel = excluded.channel,
                    chat_id = excluded.chat_id,
                    updated_at = excluded.updated_at
                """,
                (operator_id, int(enabled), local_time, channel, chat_id, now, now),
            )
            conn.commit()
        return BriefingSettingsRow(
            operator_id=operator_id,
            enabled=enabled,
            local_time=local_time,
            channel=channel,
            chat_id=chat_id,
            created_at=now,
            updated_at=now,
        )

    def has_briefing_run_for_date(self, operator_id: str, local_date: str) -> bool:
        with _connect(self._settings) as conn:
            row = conn.execute(
                "SELECT 1 FROM briefing_runs WHERE operator_id = ? AND local_date = ?",
                (operator_id, local_date),
            ).fetchone()
        return row is not None

    def briefing_attempts_for_date(self, operator_id: str, local_date: str) -> tuple[bool, int]:
        """Return (sent, failures) for one operator on one local date.

        Only a run with status 'sent' counts as delivered; failures is the number
        of failed attempts recorded for that date.
        """
        with _connect(self._settings) as conn:
            row = conn.execute(
                "SELECT status, failure_count FROM briefing_runs "
                "WHERE operator_id = ? AND local_date = ?",
                (operator_id, local_date),
            ).fetchone()
        if row is None:
            return False, 0
        return row["status"] == "sent", int(row["failure_count"] or 0)

    def record_briefing_run(
        self,
        operator_id: str,
        local_date: str,
        *,
        status: str = "sent",
        error: str | None = None,
    ) -> int:
        sent_at = _utc_now()
        with _connect(self._settings) as conn:
            cur = conn.execute(
                """
                INSERT INTO briefing_runs (operator_id, local_date, status, sent_at, error, failure_count)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(operator_id, local_date) DO UPDATE SET
                    status = excluded.status,
                    sent_at = excluded.sent_at,
                    error = excluded.error,
                    failure_count = CASE
                        WHEN excluded.status = 'sent' THEN 0
                        ELSE failure_count + 1
                    END
                """,
                (operator_id, local_date, status, sent_at, error, 1 if status == "failed" else 0),
            )
            conn.commit()
            return int(cur.lastrowid)

    def list_enabled_briefings(self) -> list[BriefingSettingsRow]:
        with _connect(self._settings) as conn:
            rows = conn.execute(
                "SELECT * FROM briefing_settings WHERE enabled = 1"
            ).fetchall()
        return [_briefing_settings_from_row(r) for r in rows]

    # --- P3.9 Project Profile methods ---

    def create_project_profile(
        self,
        operator_id: str,
        name: str,
        project_type: str = "generic",
        description: str = "",
        github_repo: str = "",
        appstore_url: str = "",
        keywords: tuple[str, ...] = (),
        notes_query: str = "",
        gmail_query: str = "",
        default_branch: str = "",
        enabled: bool = True,
    ) -> ProjectProfileRow:
        now = _utc_now()
        keywords_json = json.dumps(list(keywords), ensure_ascii=False)
        enabled_int = 1 if enabled else 0
        with _connect(self._settings) as conn:
            cur = conn.execute(
                """
                INSERT INTO project_profiles
                    (operator_id, name, type, description, github_repo, appstore_url,
                     keywords, notes_query, gmail_query, default_branch, enabled,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (operator_id, name, project_type, description, github_repo,
                 appstore_url, keywords_json, notes_query, gmail_query,
                 default_branch, enabled_int, now, now),
            )
            conn.commit()
            row_id = int(cur.lastrowid)
        return ProjectProfileRow(
            id=row_id, operator_id=operator_id, name=name, type=project_type,
            description=description, github_repo=github_repo, appstore_url=appstore_url,
            keywords=keywords, notes_query=notes_query, gmail_query=gmail_query,
            default_branch=default_branch, enabled=enabled, created_at=now, updated_at=now,
        )

    def update_project_profile(
        self,
        operator_id: str,
        project_id: int,
        **kwargs,
    ) -> bool:
        allowed = {"name", "type", "description", "github_repo", "appstore_url",
                    "keywords", "notes_query", "gmail_query", "default_branch", "enabled"}
        updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
        if not updates:
            return False
        if "keywords" in updates and isinstance(updates["keywords"], (list, tuple)):
            updates["keywords"] = json.dumps(list(updates["keywords"]), ensure_ascii=False)
        if "enabled" in updates:
            updates["enabled"] = int(bool(updates["enabled"]))
        now = _utc_now()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [now, operator_id, project_id]
        with _connect(self._settings) as conn:
            cur = conn.execute(
                f"UPDATE project_profiles SET {set_clause}, updated_at = ? "
                "WHERE operator_id = ? AND id = ?",
                values,
            )
            conn.commit()
            return cur.rowcount > 0

    def delete_project_profile(self, operator_id: str, project_id: int) -> bool:
        with _connect(self._settings) as conn:
            # Remove from active_projects first
            conn.execute(
                "DELETE FROM active_projects WHERE operator_id = ? AND project_id = ?",
                (operator_id, project_id),
            )
            cur = conn.execute(
                "DELETE FROM project_profiles WHERE operator_id = ? AND id = ?",
                (operator_id, project_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def list_project_profiles(self, operator_id: str) -> list[ProjectProfileRow]:
        with _connect(self._settings) as conn:
            rows = conn.execute(
                "SELECT * FROM project_profiles WHERE operator_id = ? ORDER BY created_at DESC",
                (operator_id,),
            ).fetchall()
        return [_project_profile_from_row(r) for r in rows]

    def get_project_profile(self, operator_id: str, project_id: int) -> ProjectProfileRow | None:
        with _connect(self._settings) as conn:
            row = conn.execute(
                "SELECT * FROM project_profiles WHERE operator_id = ? AND id = ?",
                (operator_id, project_id),
            ).fetchone()
        return _project_profile_from_row(row) if row else None

    def set_active_project(self, operator_id: str, project_id: int) -> bool:
        with _connect(self._settings) as conn:
            # Verify project exists
            row = conn.execute(
                "SELECT 1 FROM project_profiles WHERE operator_id = ? AND id = ?",
                (operator_id, project_id),
            ).fetchone()
            if not row:
                return False
            conn.execute(
                """
                INSERT INTO active_projects (operator_id, project_id)
                VALUES (?, ?)
                ON CONFLICT(operator_id) DO UPDATE SET project_id = excluded.project_id
                """,
                (operator_id, project_id),
            )
            conn.commit()
            return True

    def get_active_project(self, operator_id: str) -> ProjectProfileRow | None:
        with _connect(self._settings) as conn:
            row = conn.execute(
                """
                SELECT p.* FROM project_profiles p
                JOIN active_projects a ON p.id = a.project_id
                WHERE a.operator_id = ?
                """,
                (operator_id,),
            ).fetchone()
        return _project_profile_from_row(row) if row else None

    def get_active_or_first_project(self, operator_id: str) -> ProjectProfileRow | None:
        """Get active project, or first enabled project if no active set."""
        active = self.get_active_project(operator_id)
        if active:
            return active
        with _connect(self._settings) as conn:
            row = conn.execute(
                "SELECT * FROM project_profiles WHERE operator_id = ? AND enabled = 1 "
                "ORDER BY created_at DESC LIMIT 1",
                (operator_id,),
            ).fetchone()
        return _project_profile_from_row(row) if row else None

    # --- Topic Watch methods (Proactive Push) ---

    def create_topic_watch(
        self,
        operator_id: str,
        topic: str,
        channel: str,
        chat_id: str,
        interval_minutes: int = 360,
    ) -> TopicWatchRow:
        now = _utc_now()
        with _connect(self._settings) as conn:
            cur = conn.execute(
                """
                INSERT INTO topic_watches (
                    operator_id, topic, interval_minutes, channel, chat_id,
                    last_checked_at, last_digest, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, 'active', ?, ?)
                """,
                (operator_id, topic, interval_minutes, channel, chat_id, now, now),
            )
            conn.commit()
            watch_id = int(cur.lastrowid)
        return TopicWatchRow(
            id=watch_id,
            operator_id=operator_id,
            topic=topic,
            interval_minutes=interval_minutes,
            channel=channel,
            chat_id=chat_id,
            last_checked_at=None,
            last_digest=None,
            status="active",
            created_at=now,
            updated_at=now,
        )

    def delete_topic_watch(self, operator_id: str, watch_id: int) -> bool:
        now = _utc_now()
        with _connect(self._settings) as conn:
            cur = conn.execute(
                "UPDATE topic_watches SET status = 'deleted', updated_at = ? WHERE id = ? AND operator_id = ? AND status != 'deleted'",
                (now, watch_id, operator_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def list_topic_watches(self, operator_id: str, *, status: str = "active") -> list[TopicWatchRow]:
        with _connect(self._settings) as conn:
            rows = conn.execute(
                "SELECT * FROM topic_watches WHERE operator_id = ? AND status = ? ORDER BY id ASC",
                (operator_id, status),
            ).fetchall()
        return [_topic_watch_from_row(r) for r in rows]

    def list_due_topic_watches(self, *, now: datetime | None = None) -> list[TopicWatchRow]:
        from datetime import timedelta
        ref_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with _connect(self._settings) as conn:
            rows = conn.execute("SELECT * FROM topic_watches WHERE status = 'active'").fetchall()
        due: list[TopicWatchRow] = []
        for r in rows:
            w = _topic_watch_from_row(r)
            if not w.last_checked_at:
                due.append(w)
                continue
            try:
                last_dt = datetime.fromisoformat(w.last_checked_at)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if last_dt + timedelta(minutes=w.interval_minutes) <= ref_dt:
                    due.append(w)
            except Exception:
                due.append(w)
        return due

    def update_topic_watch_check(self, watch_id: int, last_checked_at: str, last_digest: str | None) -> None:
        now = _utc_now()
        with _connect(self._settings) as conn:
            conn.execute(
                """
                UPDATE topic_watches
                SET last_checked_at = ?, last_digest = ?, updated_at = ?
                WHERE id = ?
                """,
                (last_checked_at, last_digest, now, watch_id),
            )
            conn.commit()
