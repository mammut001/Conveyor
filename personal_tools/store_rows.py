"""Row types and sqlite row converters for personal tools."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

@dataclass(frozen=True)
class NoteRow:
    id: int
    operator_id: str
    text: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ReminderRow:
    id: int
    operator_id: str
    text: str
    due_at: str
    status: str
    created_at: str
    channel: str = ""
    chat_id: str = ""
    delivered_at: str | None = None
    delivery_status: str = "pending"
    delivery_error: str | None = None
    retry_count: int = 0


@dataclass(frozen=True)
class BriefingSettingsRow:
    operator_id: str
    enabled: bool
    local_time: str
    channel: str
    chat_id: str
    created_at: str
    updated_at: str


# Valid project types
PROJECT_TYPES = ("generic", "mobile_app", "web_app", "bot", "library", "research", "course", "business")


@dataclass(frozen=True)
class ProjectProfileRow:
    id: int
    operator_id: str
    name: str
    type: str
    description: str
    github_repo: str
    appstore_url: str
    keywords: tuple[str, ...]
    notes_query: str
    gmail_query: str
    default_branch: str
    enabled: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TopicWatchRow:
    id: int
    operator_id: str
    topic: str
    interval_minutes: int
    channel: str
    chat_id: str
    last_checked_at: str | None
    last_digest: str | None
    status: str
    created_at: str
    updated_at: str


def _note_from_row(row: sqlite3.Row) -> NoteRow:
    return NoteRow(
        id=int(row["id"]),
        operator_id=str(row["operator_id"]),
        text=str(row["text"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _reminder_from_row(row: sqlite3.Row) -> ReminderRow:
    return ReminderRow(
        id=int(row["id"]),
        operator_id=str(row["operator_id"]),
        text=str(row["text"]),
        due_at=str(row["due_at"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        channel=str(row["channel"]) if "channel" in row.keys() else "",
        chat_id=str(row["chat_id"]) if "chat_id" in row.keys() else "",
        delivered_at=str(row["delivered_at"]) if row["delivered_at"] is not None else None,
        delivery_status=str(row["delivery_status"]) if "delivery_status" in row.keys() else "pending",
        delivery_error=str(row["delivery_error"]) if row["delivery_error"] is not None else None,
        retry_count=int(row["retry_count"]) if "retry_count" in row.keys() else 0,
    )


def _briefing_settings_from_row(row: sqlite3.Row) -> BriefingSettingsRow:
    return BriefingSettingsRow(
        operator_id=str(row["operator_id"]),
        enabled=bool(row["enabled"]),
        local_time=str(row["local_time"]),
        channel=str(row["channel"]),
        chat_id=str(row["chat_id"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _project_profile_from_row(row: sqlite3.Row) -> ProjectProfileRow:
    keywords_raw = str(row["keywords"])
    try:
        keywords = tuple(json.loads(keywords_raw)) if keywords_raw else ()
    except (json.JSONDecodeError, TypeError):
        keywords = ()
    return ProjectProfileRow(
        id=int(row["id"]),
        operator_id=str(row["operator_id"]),
        name=str(row["name"]),
        type=str(row["type"]),
        description=str(row["description"]),
        github_repo=str(row["github_repo"]),
        appstore_url=str(row["appstore_url"]),
        keywords=keywords,
        notes_query=str(row["notes_query"]),
        gmail_query=str(row["gmail_query"]),
        default_branch=str(row["default_branch"]),
        enabled=bool(row["enabled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _topic_watch_from_row(row: sqlite3.Row) -> TopicWatchRow:
    return TopicWatchRow(
        id=int(row["id"]),
        operator_id=str(row["operator_id"]),
        topic=str(row["topic"]),
        interval_minutes=int(row["interval_minutes"]),
        channel=str(row["channel"]),
        chat_id=str(row["chat_id"]),
        last_checked_at=str(row["last_checked_at"]) if row["last_checked_at"] is not None else None,
        last_digest=str(row["last_digest"]) if row["last_digest"] is not None else None,
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )
