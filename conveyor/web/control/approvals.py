"""Approval inbox mixin for WebControl."""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any

from conveyor.core.agent_events import emit_event
from conveyor.core.action_result import action_ok
from conveyor.core.redaction import redact_text, truncate


class ApprovalsMixin:
    """Approval request and decision methods mixed into WebControl."""

    def _init_approvals(self) -> None:
        connection = self._connect()
        try:
            with connection:
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS web_approvals (
                        id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        decided_at TEXT,
                        result TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_web_approvals_status
                        ON web_approvals(status, expires_at);
                    """
                )
        finally:
            connection.close()

    def request_approval(self, job_id: str, action: str) -> dict[str, Any]:
        if action not in ("apply", "discard"):
            raise ValueError("unsupported approval action")
        if self.get_job(job_id) is None:
            raise KeyError(job_id)
        approval_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc).isoformat()
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    """INSERT INTO web_approvals
                       (id, job_id, action, status, created_at, expires_at)
                       VALUES (?, ?, ?, 'pending', ?, ?)""",
                    (approval_id, job_id, action, now, time.time() + 300),
                )
        finally:
            connection.close()
        event = emit_event(
            self.settings, "approval.required", job_id,
            {"approval_id": approval_id, "action": action, "expires_in_seconds": 300},
        )
        from conveyor.web.web_push import queue_notification
        queue_notification(self.settings, approval_id)
        return {"id": approval_id, "job_id": job_id, "action": action, "status": "pending", "event_id": event.event_id}

    def list_approvals(self) -> list[dict[str, Any]]:
        approvals: list[dict[str, Any]] = []
        connection = self._connect()
        try:
            now = time.time()
            with connection:
                connection.execute(
                    "UPDATE web_approvals SET status = 'expired' WHERE status = 'pending' AND expires_at < ?",
                    (now,),
                )
            rows = connection.execute(
                "SELECT * FROM web_approvals WHERE status = 'pending' ORDER BY created_at DESC"
            ).fetchall()
            for row in rows:
                item = {key: row[key] for key in row.keys() if key != "result"}
                item["kind"] = "job"
                approvals.append(item)
        finally:
            connection.close()

        from conveyor.core.tool_confirm import list_pending, _CONFIRM_TTL_SECONDS
        from conveyor.core.tool_registry import get_tool
        from personal_tools.registry import get_personal_tool
        from conveyor.core.transcript_store import session_identity

        try:
            import handlers.tools.executors  # register builtin tools
            from personal_tools.registry import register_personal_tools
            register_personal_tools()
        except Exception:
            pass

        for action in list_pending(channel="web"):
            spec = get_tool(action.tool_name)
            if spec is not None:
                summary = spec.summary
            else:
                pspec = get_personal_tool(action.tool_name)
                summary = pspec.summary if pspec else action.tool_name

            approvals.append({
                "id": action.token,
                "kind": "tool",
                "tool_name": action.tool_name,
                "arg": action.arg,
                "summary": summary,
                "session_id": session_identity(action.channel, action.chat_id, action.operator_id),
                "status": "pending",
                "expires_at": action.expires_at,
            })
        return approvals

    async def decide_approval(self, approval_id: str, approve: bool) -> dict[str, Any] | None:
        # Apply/Discard changes a worktree: drop cached file lists before and after,
        # so a poll that lands mid-decision cannot keep the old list for the TTL.
        self.__dict__.get("_changed_files_cache", {}).clear()
        try:
            return await self._decide_approval(approval_id, approve)
        finally:
            self.__dict__.get("_changed_files_cache", {}).clear()

    async def _decide_approval(self, approval_id: str, approve: bool) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM web_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] != "pending" or float(row["expires_at"]) < time.time():
                connection.rollback()
                return {"id": approval_id, "status": "expired", "executed": False}
            job_id = str(row["job_id"])
            action = str(row["action"])
            status = "accepted" if approve else "rejected"
            connection.execute(
                "UPDATE web_approvals SET status = ?, decided_at = ? WHERE id = ?",
                (status, datetime.now(timezone.utc).isoformat(), approval_id),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        emit_event(self.settings, f"approval.{status}", job_id, {
            "approval_id": approval_id, "action": action,
        })
        result = "Rejected by operator."
        executed = not approve
        if approve:
            job = self.get_job(job_id)
            if job is None:
                result = "Job no longer exists."
                executed = False
            else:
                worktree = self._worktree(job)
                emit_event(self.settings, f"{action}.started", job_id, {})
                if action == "apply":
                    raw_result = await self.runner.apply_job(job_id, worktree)
                    kind = "apply.completed"
                else:
                    raw_result = await self.runner.discard_job(job_id, worktree)
                    kind = "discard.completed"
                executed = action_ok(raw_result)
                result = str(raw_result)
                emit_event(self.settings, kind, job_id, {"result": result})
        safe_result = truncate(redact_text(result), 4_000)
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "UPDATE web_approvals SET result = ? WHERE id = ?",
                    (safe_result, approval_id),
                )
        finally:
            connection.close()
        return {
            "id": approval_id,
            "job_id": job_id,
            "action": action,
            "status": status,
            "result": safe_result,
            "executed": executed,
        }
