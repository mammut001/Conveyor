"""Reads of one task that the runtime's lower pieces need too."""
from __future__ import annotations

from typing import Any

from .store import (
    _connect_ro,
    _row_to_dict,
)
from .usage import (
    _usage_for_tasks,
    empty_usage,
)


def get_task(settings: Any, task_id: str) -> dict[str, Any] | None:
    conn = _connect_ro(settings)
    try:
        row = conn.execute("SELECT * FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
        task = _row_to_dict(row)
        if task is None:
            return None
        task["usage"] = _usage_for_tasks(conn, [task_id]).get(str(task_id), empty_usage())
        return task
    finally:
        conn.close()


def task_cancelled(settings: Any, task_id: str) -> bool:
    if not task_id:
        return False
    task = get_task(settings, task_id)
    return bool(task) and task["state"] in ("cancelled", "interrupted")
