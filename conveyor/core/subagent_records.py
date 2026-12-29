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

# No child runs longer: the configurable timeout ends at ten minutes.
MAX_CHILD_AGE_SECONDS = 15 * 60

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
        finished_at REAL, result_summary TEXT NOT NULL DEFAULT '', owner_pid INTEGER)""")
    if "owner_pid" not in {row["name"] for row in db.execute("PRAGMA table_info(children)")}:
        try:
            db.execute("ALTER TABLE children ADD COLUMN owner_pid INTEGER")
        except sqlite3.OperationalError as exc:  # another process was faster
            if "duplicate column" not in str(exc):
                raise
    return db


def _runs_in_another_process(row: sqlite3.Row, now: float) -> bool:
    """A child that a live process other than this one still works on."""
    pid = row["owner_pid"]
    # This process has just started, so a row with its own PID is a leftover.
    if not pid or pid == os.getpid() or now - row["created_at"] > MAX_CHILD_AGE_SECONDS:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # alive, as another user
    return True


def reconcile(settings: Any, *, force: bool = False) -> None:
    """Once per DB in this process, abandon work lost across a restart.

    The web console, the bots and the timers share the database, so a child of
    another live process is left alone.
    """
    path = str(_path(settings).resolve())
    with _LOCK:
        if path in _READY and not force:
            return
        with _connect(settings) as db:
            now = time.time()
            rows = db.execute("SELECT id, owner_pid, created_at FROM children "
                              "WHERE status IN ('queued','running')").fetchall()
            db.executemany(
                "UPDATE children SET status='interrupted', finished_at=? "
                "WHERE id=? AND status IN ('queued','running')",
                [(now, row["id"]) for row in rows if not _runs_in_another_process(row, now)])
        _READY.add(path)
