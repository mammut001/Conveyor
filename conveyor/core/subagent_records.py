"""The database of background sub-agent records, and its start-up clean-up.

Running the sub-agents is conveyor.agents.subagents; this part needs nothing
but the settings, so loading the settings can call it.
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

_LOCK = threading.RLock()
_READY: set[str] = set()


def _path(settings: Any) -> Path:
    return Path(settings.codex_memory_root) / "subagents.db"


def _connect(settings: Any) -> sqlite3.Connection:
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=3)
    os.chmod(path, 0o600)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=3000")
    db.execute("""CREATE TABLE IF NOT EXISTS children (
        id TEXT PRIMARY KEY, parent TEXT NOT NULL, operator TEXT NOT NULL,
        channel TEXT NOT NULL, chat_id TEXT NOT NULL, goal TEXT NOT NULL,
        status TEXT NOT NULL, created_at REAL NOT NULL, started_at REAL,
        finished_at REAL, result_summary TEXT NOT NULL DEFAULT '')""")
    return db


def reconcile(settings: Any, *, force: bool = False) -> None:
    """Once per DB in this process, abandon work lost across a restart."""
    path = str(_path(settings).resolve())
    with _LOCK:
        if path in _READY and not force:
            return
        with _connect(settings) as db:
            db.execute("UPDATE children SET status='interrupted', finished_at=? "
                       "WHERE status IN ('queued','running')", (time.time(),))
        _READY.add(path)
