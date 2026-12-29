"""The project folders agents own, read straight from their table.

The runner asks this before it touches a repository. It must not depend on the
agent features above it, so it only reads: conveyor.agents.agents owns the
table and creates it.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def workspace_roots(settings: Any) -> set[Path]:
    """Every agent's project folder (resolved). The runner only ever applies
    changes into the configured workspace or one of these.

    Anything that cannot be read counts as "no folder": an unknown repository
    is refused, never accepted.
    """
    # `is True`: a mocked or partial settings object must not switch this on.
    if getattr(settings, "agents_enabled", False) is not True:
        return set()
    database = Path(settings.codex_memory_root) / "state" / "job_queue.sqlite3"
    if not database.is_file():
        return set()
    try:
        with closing(sqlite3.connect(str(database), timeout=10.0)) as conn:
            conn.execute("PRAGMA busy_timeout = 10000")
            rows = conn.execute(
                "SELECT workspace_path FROM agents WHERE archived = 0 AND workspace_path != ''"
            ).fetchall()
    except (OSError, sqlite3.Error):
        return set()
    roots: set[Path] = set()
    for (path,) in rows:
        try:
            roots.add(Path(path).resolve())
        except OSError:
            continue
    return roots
