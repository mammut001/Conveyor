"""G1 operator grant storage shared by the reader tool and browser modules."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sqlite3

from conveyor.browser.workflow_browser_egress import private_database_path
from conveyor.browser.workflow_browser_external_identity import ExternalPolicyDenied, canonical_url


def _requested_url(arg: str) -> tuple[str, int, str, str]:
    if not isinstance(arg, str) or len(arg) > 2048:
        raise ExternalPolicyDenied("url_denied")
    host, port, path = canonical_url(arg)
    origin = f"https://{host}" + (f":{port}" if port != 443 else "")
    if arg != origin + path:
        raise ExternalPolicyDenied("url_denied")
    return host, port, path, origin


def _operator_key(operator_id: str) -> str:
    if not isinstance(operator_id, str) or not operator_id or len(operator_id) > 256:
        raise ExternalPolicyDenied("operator_denied")
    return hashlib.sha256(operator_id.encode("utf-8")).hexdigest()


def _db(settings) -> Path:
    root = Path(settings.codex_memory_root) / "browser_external"
    return private_database_path(root / "g1-agent.sqlite3")


def _connect(settings) -> sqlite3.Connection:
    connection = sqlite3.connect(_db(settings), timeout=3)
    try:
        connection.execute("""CREATE TABLE IF NOT EXISTS browser_agent_grants (
            operator_key TEXT NOT NULL, url TEXT NOT NULL,
            expires_at REAL NOT NULL, granted_at REAL NOT NULL,
            PRIMARY KEY (operator_key, url)
        )""")
    except BaseException:
        connection.close()
        raise
    return connection


def _tables(conn):
    """The G2 grant tables, in the same database."""
    conn.execute("""CREATE TABLE IF NOT EXISTS browser_g2_action_grants (
        operator_key TEXT NOT NULL, url TEXT NOT NULL, action_types TEXT NOT NULL,
        expires_at REAL NOT NULL, PRIMARY KEY(operator_key,url))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS browser_g2_query_grants (
        operator_key TEXT, url TEXT, field TEXT, expires_at REAL,
        PRIMARY KEY(operator_key,url,field))""")
