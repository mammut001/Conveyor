"""Read-view mixin for JobQueue."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from handlers.queueing.models import QueuedJob
from handlers.queueing.preview import _prompt_preview


class QueueViewsMixin:
    """Read-only queue views mixed into JobQueue."""

    def list_jobs(
        self, limit: int = 100, *, session_id: str | None = None,
        channel: str | None = None, operator_id: str | None = None,
        brief: bool = False,
    ) -> list[dict[str, Any]]:
        """List runs within the requested identity before applying LIMIT.

        session_id is the legacy source chat ID. Scope filters ensure another
        channel with the same upstream ID cannot crowd out this session.
        brief returns only the columns the agent list reads, without parsing
        metadata or building a prompt preview.
        """
        conn = self._get_conn()
        try:
            columns = (
                "id, state, channel, operator_id, chat_id, created_at, updated_at"
                if brief else "*"
            )
            sql = f"SELECT {columns} FROM queued_jobs"
            where: list[str] = []
            params: list[Any] = []
            for column, value in (
                ("chat_id", session_id), ("channel", channel), ("operator_id", operator_id),
            ):
                if value is not None:
                    where.append(f"{column} = ?")
                    params.append(value)
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(min(max(1, int(limit)), 500))
            rows = conn.execute(sql, params).fetchall()
            if brief:
                return [{key: row[key] for key in row.keys()} for row in rows]
            return [self._job_view(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def _job_view(row: sqlite3.Row) -> dict[str, Any]:
        item = {key: row[key] for key in row.keys() if key != "prompt"}
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except Exception:
            metadata = {}
        item["metadata"] = metadata
        item.pop("metadata_json", None)
        item["refinement_intent"] = bool(item.get("refinement_intent"))
        item["prompt_preview"] = _prompt_preview(row["prompt"])
        return item

    def job_snapshot(self, job_id: str) -> dict[str, Any] | None:
        conn = self._get_conn()
        try:
            row = conn.execute(
                """SELECT * FROM queued_jobs WHERE id = ? AND id IN (
                       SELECT id FROM queued_jobs ORDER BY created_at DESC LIMIT 500
                   )""",
                (job_id,),
            ).fetchone()
            return self._job_view(row) if row is not None else None
        finally:
            conn.close()

    async def get_queue_status(self) -> str:
        async with self._lock:
            conn = self._get_conn()
            try:
                rows = conn.execute("SELECT state, COUNT(*) FROM queued_jobs GROUP BY state").fetchall()
                counts = {state: 0 for state in (
                    "queued", "running", "interrupted", "completed", "failed", "cancelled"
                )}
                for row in rows:
                    if row[0] in counts:
                        counts[row[0]] = row[1]
                queued_rows = conn.execute(
                    "SELECT * FROM queued_jobs WHERE state = 'queued' "
                    "ORDER BY position ASC, created_at ASC"
                ).fetchall()
                paused = self._read_paused(conn)
            finally:
                conn.close()

            lines = [
                "📋 任务队列状态",
                f"运行状态: {'已暂停' if paused else '运行中'}",
                f"排队中 (queued): {counts['queued']}/{self._max_length}",
                f"正在运行 (running): {counts['running']}",
                f"已中断 (interrupted): {counts['interrupted']}",
                f"已完成 (completed): {counts['completed']}",
                f"已失败 (failed): {counts['failed']}",
                f"已取消 (cancelled): {counts['cancelled']}",
            ]
            if queued_rows:
                lines.extend(["", "排队中的任务:"])
                for row in queued_rows:
                    job = self._row_to_job(row)
                    lines.append(
                        f"  #{job.position} [{job.id}] {job.mode}\n"
                        f"    提示: {job.prompt_preview}\n"
                        f"    来源: {job.channel}/{job.chat_id[:8]}...\n"
                        f"    创建: {job.created_at.strftime('%H:%M:%S')}"
                    )
            else:
                lines.extend(["", "📋 任务队列为空"])
            return "\n".join(lines)

    async def get_job(self, job_id: str) -> QueuedJob | None:
        async with self._lock:
            conn = self._get_conn()
            try:
                row = conn.execute("SELECT * FROM queued_jobs WHERE id = ?", (job_id,)).fetchone()
                if row is None:
                    return None
            finally:
                conn.close()
            refs = self._memory_references.get(job_id, {})
            return self._row_to_job(
                row,
                msg=refs.get("msg"),
                port=refs.get("port"),
                runner=refs.get("runner") or self._runner,
            )
