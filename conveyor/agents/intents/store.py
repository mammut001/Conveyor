"""SQLite store for chat intent sessions, pending state, and action cards."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from conveyor.agents import agent_supervisor as ags

PENDING_TTL_SECONDS = 10 * 60

_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int, int]] = set()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_intent_sessions (
    session_id TEXT PRIMARY KEY,
    recent_repo_id TEXT NOT NULL DEFAULT '',
    pending_kind TEXT NOT NULL DEFAULT '',
    pending_payload_json TEXT NOT NULL DEFAULT '{}',
    pending_expires_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chat_action_cards (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '',
    deadline_at TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_action_buttons (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    sort_index INTEGER NOT NULL,
    label TEXT NOT NULL,
    action TEXT NOT NULL,
    style TEXT NOT NULL DEFAULT 'secondary',
    client_payload_json TEXT NOT NULL DEFAULT '{}',
    server_payload_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY(card_id) REFERENCES chat_action_cards(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chat_action_buttons_card ON chat_action_buttons(card_id, sort_index);

CREATE TABLE IF NOT EXISTS chat_decider_notices (
    session_id TEXT PRIMARY KEY,
    last_kind TEXT NOT NULL DEFAULT '',
    last_notice_at REAL NOT NULL DEFAULT 0
);
"""

# ---------------------------------------------------------------------------
# SQLite storage: per-session pending state & server-authoritative action cards
# ---------------------------------------------------------------------------

def _db_path(settings: Any) -> Path:
    return ags._root(settings) / "state" / "chat_intents.sqlite3"


def _connect(settings: Any) -> sqlite3.Connection:
    path = _db_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = str(path.resolve())
    st_before = path.stat() if path.exists() else None
    key_before = (key, st_before.st_dev, st_before.st_ino) if st_before is not None else None
    with _DB_INIT_LOCK:
        need_init = key_before is None or key_before not in _INITIALIZED_DBS
    conn = sqlite3.connect(str(path), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    if need_init:
        with _DB_INIT_LOCK:
            st = path.stat()
            cur_key = (key, st.st_dev, st.st_ino)
            if cur_key not in _INITIALIZED_DBS:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(_SCHEMA_SQL)
                cols = {
                    str(row["name"])
                    for row in conn.execute("PRAGMA table_info(chat_action_cards)").fetchall()
                }
                if "deadline_at" not in cols:
                    conn.execute("ALTER TABLE chat_action_cards ADD COLUMN deadline_at TEXT NOT NULL DEFAULT ''")
                conn.commit()
                _INITIALIZED_DBS.add(cur_key)
    return conn


def _get_session_state(settings: Any, session_id: str) -> dict[str, Any]:
    if not session_id:
        return {"recent_repo_id": "", "pending_kind": "", "pending_payload": {}, "pending_expires_at": 0.0}
    conn = _connect(settings)
    try:
        row = conn.execute(
            "SELECT recent_repo_id, pending_kind, pending_payload_json, pending_expires_at "
            "FROM chat_intent_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"recent_repo_id": "", "pending_kind": "", "pending_payload": {}, "pending_expires_at": 0.0}
    try:
        payload = json.loads(row["pending_payload_json"] or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    return {
        "recent_repo_id": str(row["recent_repo_id"] or ""),
        "pending_kind": str(row["pending_kind"] or ""),
        "pending_payload": payload,
        "pending_expires_at": float(row["pending_expires_at"] or 0.0),
    }


def _set_recent_repo(settings: Any, session_id: str, repo_id: str) -> None:
    if not session_id or not repo_id:
        return
    now = time.time()
    conn = _connect(settings)
    try:
        conn.execute(
            """INSERT INTO chat_intent_sessions (session_id, recent_repo_id, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                   recent_repo_id = excluded.recent_repo_id,
                   updated_at = excluded.updated_at""",
            (session_id, repo_id, now),
        )
        conn.commit()
    finally:
        conn.close()


def _set_pending_state(
    settings: Any,
    session_id: str,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    ttl_seconds: int = PENDING_TTL_SECONDS,
) -> None:
    if not session_id:
        return
    now = time.time()
    expires = now + ttl_seconds if kind else 0.0
    payload_json = json.dumps(payload or {}, ensure_ascii=False)
    conn = _connect(settings)
    try:
        conn.execute(
            """INSERT INTO chat_intent_sessions
                   (session_id, pending_kind, pending_payload_json, pending_expires_at, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                   pending_kind = excluded.pending_kind,
                   pending_payload_json = excluded.pending_payload_json,
                   pending_expires_at = excluded.pending_expires_at,
                   updated_at = excluded.updated_at""",
            (session_id, kind, payload_json, expires, now),
        )
        conn.commit()
    finally:
        conn.close()


def _clear_pending_state(settings: Any, session_id: str) -> None:
    _set_pending_state(settings, session_id, "", {}, ttl_seconds=0)


def _has_active_pending(settings: Any, session_id: str, *, now: float | None = None) -> dict[str, Any] | None:
    state = _get_session_state(settings, session_id)
    if not state["pending_kind"]:
        return None
    ts = time.time() if now is None else now
    if state["pending_expires_at"] and ts > state["pending_expires_at"]:
        _clear_pending_state(settings, session_id)
        return None
    return state


def create_action_card(
    settings: Any,
    *,
    session_id: str,
    title: str,
    text: str,
    buttons: list[dict[str, Any]],
    deadline_at: str | None = None,
) -> dict[str, Any]:
    """Persist an interactive action card and return its client-safe representation."""
    card_id = f"card_{os.urandom(8).hex()}"
    now = time.time()
    clean_deadline = str(deadline_at or "").strip()
    client_buttons: list[dict[str, Any]] = []

    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO chat_action_cards (id, session_id, title, text, used, outcome, deadline_at, created_at)
               VALUES (?, ?, ?, ?, 0, '', ?, ?)""",
            (card_id, session_id, title, text, clean_deadline, now),
        )
        for idx, spec in enumerate(buttons):
            btn_id = f"act_{os.urandom(8).hex()}"
            label = str(spec["label"])
            action = str(spec["action"])
            style = str(spec.get("style") or "secondary")
            client_payload = dict(spec.get("client_payload") or {})
            server_payload = dict(spec.get("server_payload") or {})
            conn.execute(
                """INSERT INTO chat_action_buttons
                       (id, card_id, sort_index, label, action, style, client_payload_json, server_payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    btn_id,
                    card_id,
                    idx,
                    label,
                    action,
                    style,
                    json.dumps(client_payload, ensure_ascii=False),
                    json.dumps(server_payload, ensure_ascii=False),
                ),
            )
            client_buttons.append({
                "id": btn_id,
                "label": label,
                "action": action,
                "style": style,
                "payload": client_payload,
            })
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    card: dict[str, Any] = {
        "id": card_id,
        "title": title,
        "text": text,
        "buttons": client_buttons,
        "used": False,
        "outcome": "",
    }
    if clean_deadline:
        card["deadline_at"] = clean_deadline
    return card


def _row_to_card(conn: sqlite3.Connection, card_id: str) -> dict[str, Any] | None:
    card_row = conn.execute(
        "SELECT id, title, text, used, outcome, deadline_at FROM chat_action_cards WHERE id = ?",
        (card_id,),
    ).fetchone()
    if card_row is None:
        return None
    btn_rows = conn.execute(
        "SELECT id, label, action, style, client_payload_json FROM chat_action_buttons "
        "WHERE card_id = ? ORDER BY sort_index ASC",
        (card_id,),
    ).fetchall()
    buttons: list[dict[str, Any]] = []
    for b in btn_rows:
        try:
            payload = json.loads(b["client_payload_json"] or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}
        buttons.append({
            "id": str(b["id"]),
            "label": str(b["label"]),
            "action": str(b["action"]),
            "style": str(b["style"] or "secondary"),
            "payload": payload,
        })
    card: dict[str, Any] = {
        "id": str(card_row["id"]),
        "title": str(card_row["title"]),
        "text": str(card_row["text"]),
        "buttons": buttons,
        "used": bool(card_row["used"]),
        "outcome": str(card_row["outcome"] or ""),
    }
    deadline_val = str(card_row["deadline_at"] or "").strip()
    if deadline_val:
        card["deadline_at"] = deadline_val
    return card


def get_action_card(settings: Any, card_id: str) -> dict[str, Any] | None:
    if not settings or not card_id:
        return None
    conn = _connect(settings)
    try:
        return _row_to_card(conn, card_id)
    finally:
        conn.close()


def get_action_card_session(settings: Any, action_id: str) -> str | None:
    """Return the session a stored action button belongs to, or ``None``.

    Phone channels use this to refuse a button that was issued to a different
    chat *before* the one-use claim in :func:`execute_action` runs, so a
    forwarded or replayed callback cannot act on someone else's card.
    """
    if not settings or not action_id:
        return None
    conn = _connect(settings)
    try:
        row = conn.execute(
            "SELECT c.session_id FROM chat_action_buttons b "
            "JOIN chat_action_cards c ON c.id = b.card_id WHERE b.id = ?",
            (str(action_id),),
        ).fetchone()
    finally:
        conn.close()
    return str(row["session_id"]) if row is not None else None


def store_pending_choice(
    settings: Any,
    session_id: str,
    action_ids: list[str],
    *,
    ttl_seconds: int = PENDING_TTL_SECONDS,
) -> None:
    """Remember a numbered choice for a phone channel without live buttons.

    Feishu renders action cards as numbered text; the owner's next message
    (「1」/「2」…) is resolved against these ids within the TTL — the same
    mechanism as the web pending-name flow.
    """
    _set_pending_state(
        settings,
        session_id,
        "awaiting_choice",
        {"action_ids": [str(a) for a in action_ids]},
        ttl_seconds=ttl_seconds,
    )


def pop_pending_choice(settings: Any, session_id: str) -> list[str] | None:
    """Return and clear an active numbered-choice pending, or ``None`` if none."""
    pending = _has_active_pending(settings, session_id)
    if pending is None or pending.get("pending_kind") != "awaiting_choice":
        return None
    payload = pending.get("pending_payload") or {}
    action_ids = payload.get("action_ids")
    _clear_pending_state(settings, session_id)
    if isinstance(action_ids, list):
        return [str(a) for a in action_ids]
    return []


def _decode_json_dict(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}
