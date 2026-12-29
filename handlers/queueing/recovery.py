"""Recovery, orphan reclamation, and handle pruning mixin for JobQueue."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from handlers.queueing import ownership

logger = logging.getLogger(__name__)


class QueueRecoveryMixin:
    """Recovery and orphan-reclamation methods mixed into JobQueue."""

    def recover_and_load(self, *, mark_interrupted: bool = True) -> None:
        conn = self._get_conn()
        now_str = datetime.now(timezone.utc).isoformat()
        try:
            with conn:
                if mark_interrupted:
                    # A Telegram/Feishu/Web process shares the same DB. Only
                    # reclaim jobs whose recorded OS owner is verifiably dead.
                    # Legacy/unknown owners remain running (manual recovery),
                    # rather than killing another live process's queue lease.
                    for row in conn.execute(
                        "SELECT id, owner_pid, owner_identity, metadata_json "
                        "FROM queued_jobs WHERE state = 'running'"
                    ).fetchall():
                        if ownership._orphaned(row):
                            conn.execute(
                                "UPDATE queued_jobs SET state = 'interrupted', "
                                "finished_at = ?, updated_at = ?, position = 0 "
                                "WHERE id = ? AND state = 'running'",
                                (now_str, now_str, row["id"]),
                            )
                            self._close_runtime_record(row["metadata_json"], now_str)
                row = conn.execute(
                    "SELECT value FROM queue_metadata WHERE key = 'paused'"
                ).fetchone()
                self._paused = bool(row and row[0] == "true")
                row = conn.execute(
                    "SELECT value FROM queue_metadata WHERE key = 'counter'"
                ).fetchone()
                self._counter = int(row[0]) if row else 0
        finally:
            conn.close()
        logger.info("JobQueue recovered and loaded (paused=%s, counter=%d)", self._paused, self._counter)

    def _reclaim_orphans(self) -> None:
        """Interrupt RUNNING jobs that nothing runs any more.

        Startup recovery can run while the killed process's children are
        still exiting, so it may leave such a job RUNNING. Checking again
        whenever the next job is picked keeps it from blocking its lane.
        """
        conn = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT id, owner_pid, owner_identity FROM queued_jobs WHERE state = 'running'"
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            # Cheap test first: a live owner (this or another process) is skipped
            # before any /proc scan.
            if ownership._owner_alive(row["owner_pid"], row["owner_identity"]) is True:
                continue
            self.reclaim_orphaned(row["id"])

    def _close_runtime_record(self, metadata_json: str | None, now_str: str) -> None:
        """Close the runner's own record of an interrupted job.

        The runner refuses to start a job while any record in its lane says
        ``running``, so a record left behind by a killed process would block
        that agent's lane for good. Marked failed with a plain reason.
        """
        try:
            runtime_id = str(json.loads(metadata_json or "{}").get("runtime_job_id") or "")
        except (TypeError, ValueError, AttributeError):
            return
        root = getattr(self._settings, "codex_task_root", None)
        if not runtime_id or root is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", runtime_id):
            return
        path = Path(root) / "logs" / runtime_id / "job.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("state") != "running":
                return
            data.update(
                state="failed",
                finished_at=now_str,
                last_event="interrupted",
                error="服务重启时中断，任务没有完成。",
            )
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except (OSError, ValueError):
            logger.warning("Could not close runtime record %s", runtime_id, exc_info=True)

    def reclaim_orphaned(self, job_id: str) -> bool:
        """Mark a RUNNING job interrupted if nothing is running it any more."""
        conn = self._get_conn()
        try:
            with conn:
                row = conn.execute(
                    "SELECT owner_pid, owner_identity, metadata_json FROM queued_jobs "
                    "WHERE id = ? AND state = 'running'",
                    (job_id,),
                ).fetchone()
                if row is None or not ownership._orphaned(row):
                    return False
                now_str = datetime.now(timezone.utc).isoformat()
                cursor = conn.execute(
                    "UPDATE queued_jobs SET state = 'interrupted', finished_at = ?, updated_at = ?, "
                    "position = 0 WHERE id = ? AND state = 'running'",
                    (now_str, now_str, job_id),
                )
                if cursor.rowcount == 0:
                    return False
        finally:
            conn.close()
        self._close_runtime_record(row["metadata_json"], now_str)
        logger.info("Job %s had no live process left; marked interrupted", job_id)
        self._emit("task.interrupted", job_id, {"reason": "orphaned"})
        return True

    _MEMORY_REFERENCE_PRUNE_AT = 64

    def _prune_memory_references(self) -> None:
        """Drop in-memory msg/port/runner handles of jobs that already ended.

        Only the process that closes a job removes its entry, so jobs finished
        by another process (or recovered after a restart) leaked them.
        """
        if len(self._memory_references) < self._MEMORY_REFERENCE_PRUNE_AT:
            return
        ids = list(self._memory_references)
        conn = self._get_conn()
        try:
            live = {
                str(row[0]) for row in conn.execute(
                    f"SELECT id FROM queued_jobs WHERE state IN ('queued', 'running') "
                    f"AND id IN ({','.join('?' * len(ids))})", ids,
                ).fetchall()
            }
        except sqlite3.Error:
            return
        finally:
            conn.close()
        for job_id in ids:
            if job_id not in live:
                self._memory_references.pop(job_id, None)
