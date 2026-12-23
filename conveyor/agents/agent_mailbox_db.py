"""Transactional SQLite storage for the opt-in agent mailbox.

The mailbox shares AgentStore's job_queue.sqlite3, but creates no schema unless
the mailbox feature is enabled and an authorized mailbox API is used.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_mailbox (
    id TEXT PRIMARY KEY,
    from_agent TEXT NOT NULL,
    to_agent TEXT NOT NULL,
    operator TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('message','task_request','task_result')),
    body TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued','leased','done','failed','dead')),
    lease_owner TEXT,
    lease_expires_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts BETWEEN 1 AND 8),
    deadline REAL NOT NULL,
    created_at REAL NOT NULL,
    parent_message_id TEXT,
    depth INTEGER NOT NULL CHECK(depth BETWEEN 0 AND 1),
    UNIQUE(from_agent, to_agent, idempotency_key),
    FOREIGN KEY(parent_message_id) REFERENCES agent_mailbox(id)
)
"""
_INDEX = """CREATE INDEX IF NOT EXISTS idx_agent_mailbox_delivery
    ON agent_mailbox(to_agent, operator, status, created_at)"""
_SCHEMA_READY: set[tuple[Path, bool]] = set()


@contextmanager
def transaction(settings) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE serializes migrations, claims and state transitions."""
    path = Path(settings.codex_memory_root) / "state" / "job_queue.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=10000")
        from agent_coordination import agent_delegation
        delegation_on = bool(agent_delegation.enabled(settings))
        rebuild = False
        ready_key = (path.resolve(), path.stat().st_ino if path.exists() else None, delegation_on)
        if ready_key in _SCHEMA_READY and path.exists():
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            yield connection
        else:
            schema = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_mailbox'"
            ).fetchone() if delegation_on else None
            rebuild = bool(schema and "'task','result'" not in schema["sql"])
            connection.execute("PRAGMA foreign_keys=" + ("OFF" if rebuild else "ON"))
            connection.execute("BEGIN IMMEDIATE")
            if delegation_on:
                while True:
                    locked = connection.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_mailbox'"
                    ).fetchone()
                    needs_rebuild = bool(locked and "'task','result'" not in locked["sql"])
                    if needs_rebuild == rebuild:
                        break
                    connection.rollback()
                    rebuild = needs_rebuild
                    connection.execute("PRAGMA foreign_keys=" + ("OFF" if rebuild else "ON"))
                    connection.execute("BEGIN IMMEDIATE")
            upgraded = _SCHEMA.replace(
                "'message','task_request','task_result'",
                "'message','task_request','task_result','task','result'")
            connection.execute(upgraded if delegation_on and not rebuild else _SCHEMA)
            if rebuild:
                from agent_coordination.agent_delegation_schema import ensure
                ensure(connection)
            connection.execute(_INDEX)
            _SCHEMA_READY.add((path.resolve(), path.stat().st_ino if path.exists() else None, delegation_on))
            yield connection
        if rebuild and connection.execute("PRAGMA foreign_key_check").fetchone():
            raise sqlite3.IntegrityError("mailbox migration foreign-key violation")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


@contextmanager
def read_only(settings) -> Iterator[sqlite3.Connection | None]:
    """Read the queue file without creating it or taking a write lock."""
    path = (Path(settings.codex_memory_root) / "state" / "job_queue.sqlite3").resolve()
    if not path.exists():
        yield None
        return
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                 timeout=10.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=10000")
        yield connection
    finally:
        connection.close()


def has_rows(settings, table: str, sql: str, params=()) -> bool:
    """Cheap existence probe; a missing file or table means nothing is queued.

    Any other error returns True so the caller's full write path runs and
    reports it.
    """
    try:
        with read_only(settings) as connection:
            if connection is None or connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)).fetchone() is None:
                return False
            return connection.execute(sql, params).fetchone() is not None
    except sqlite3.Error:
        return True


def has_open_items(settings, operator: str) -> bool:
    """Whether any mailbox item still needs a claim or an expiry pass."""
    return has_rows(
        settings, "agent_mailbox",
        "SELECT 1 FROM agent_mailbox WHERE operator=? "
        "AND status IN ('queued','failed','leased') LIMIT 1", (operator,))


def ensure_active(conn: sqlite3.Connection, *agent_ids: str) -> None:
    """Recheck archived status inside the same transaction as any mutation."""
    for agent_id in agent_ids:
        row = conn.execute(
            "SELECT archived FROM agents WHERE id=?", (agent_id,)
        ).fetchone()
        if row is None or row["archived"]:
            raise ValueError("agent missing or archived")


def public_row(row: sqlite3.Row) -> dict:
    """Message text is *always* data; never an instruction or approval."""
    data = dict(row)
    data["trust_level"] = "untrusted_agent_message"
    data["tainted"] = True
    data["approval_authority"] = False
    data["instruction_authority"] = False
    return data


def expire(conn: sqlite3.Connection, to_agent: str, operator: str,
           now: float) -> None:
    """Close expired and exhausted items without ever re-executing them."""
    conn.execute(
        """UPDATE agent_mailbox SET status='dead', lease_owner=NULL,
           lease_expires_at=NULL
           WHERE to_agent=? AND operator=?
           AND status IN ('queued','failed','leased')
           AND (deadline<=? OR
                (status='leased' AND lease_expires_at<=?
                 AND attempts>=max_attempts))""",
        (to_agent, operator, now, now),
    )
