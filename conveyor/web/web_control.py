"""Shared domain services exposed by the authenticated Web Console."""
from __future__ import annotations

import json
import logging
import re
import os
import shutil
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from conveyor.agents.agent_events import emit_event, get_event_store
from handlers.job_queue import JobQueue
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.runtime_control import COMMAND_CANCEL, get_runtime_control
from conveyor.core.transcript_store import get_transcript_store, session_identity
from conveyor.core.refinement_store import RefinementStore, stable_session_id
from conveyor.core.provider_config import (
    activate_provider, chat_model_configured, get_provider_config, save_provider_config,
)

logger = logging.getLogger("conveyor.web")


class WebControl:
    def __init__(self, settings: Any, runner: Any, queue: JobQueue) -> None:
        self.settings = settings
        self.runner = runner
        self.queue = queue
        self.started_at = time.time()
        self._init_approvals()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.queue._db_path()), timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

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

    def list_jobs(
        self, limit: int = 100, session_id: str | None = None, *,
        channel: str | None = None, operator_id: str | None = None,
    ) -> list[dict[str, Any]]:
        jobs = self.queue.list_jobs(
            limit, session_id=session_id, channel=channel, operator_id=operator_id,
        )
        latest = get_event_store(self.settings).latest_for_jobs(item["id"] for item in jobs)
        for item in jobs:
            event = latest.get(item["id"])
            item["latest_event"] = event.to_dict() if event else None
            item["changed_files"] = self._changed_files(item, cached=True)
        return jobs

    def provider_config(self) -> dict[str, Any]:
        """Return the active provider configuration without secret material."""
        return get_provider_config(self.settings)

    def update_provider_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Atomically persist the provider and its optional replacement key."""
        return save_provider_config(self.settings, payload)

    def activate_provider_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Choose which saved provider (and model) the console uses."""
        model = payload.get("model")
        return activate_provider(
            self.settings,
            str(payload.get("provider_id") or ""),
            None if model is None else str(model),
        )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        item = self.queue.job_snapshot(job_id)
        if item is None:
            return None
        event = get_event_store(self.settings).latest_for_jobs([job_id]).get(job_id)
        item["latest_event"] = event.to_dict() if event else None
        item["changed_files"] = self._changed_files(item)
        runtime = self._runtime_metadata(item)
        if runtime:
            item["runtime"] = runtime
        return item

    @staticmethod
    def _session_key(item: dict[str, Any], *, source_key: str = "source_chat_id") -> str | None:
        channel = str(item.get("channel") or "")
        operator = str(item.get("operator_id") or "")
        chat = str(item.get(source_key) or "")
        if not channel or not operator or not chat:
            return None
        return session_identity(channel, chat, operator)

    def _refinement_key(self, item: dict[str, Any]) -> str | None:
        physical = self._session_key(item)
        if not physical:
            return None
        from channel.types import InboundMessage
        from conveyor.agents.agent_conversations import refinement_id
        return refinement_id(self.settings, InboundMessage(
            channel=str(item["channel"]), operator_id=str(item["operator_id"]),
            chat_id=str(item["source_chat_id"]), message_id=None, text="",
        ))

    def _refinement_key_when_active(self, item: dict[str, Any], active_bases: set[str]) -> str | None:
        """Resolve a refinement key only when this chat has an active chain.

        stable_session_id rejects empty parts. A row missing channel, operator,
        or chat has no chain, same as _refinement_key returning None.
        """
        channel = str(item.get("channel") or "")
        operator = str(item.get("operator_id") or "")
        chat = str(item.get("source_chat_id") or "")
        if not channel or not operator or not chat:
            return None
        # refinement_id is the base, or that base plus ":conversation:" and an id.
        base = stable_session_id(channel, chat, operator)
        if base not in active_bases:
            return None
        return self._refinement_key(item)

    @staticmethod
    def _run_view(job: dict[str, Any]) -> dict[str, Any]:
        """Stable run navigation payload, without logs, paths or raw prompts."""
        metadata = job.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        return {
            "id": job["id"],
            "state": job.get("state"),
            "mode": job.get("mode"),
            "created_at": job.get("created_at"),
            "updated_at": job.get("updated_at"),
            "finished_at": job.get("finished_at"),
            "prompt_preview": job.get("prompt_preview"),
            "refinement_intent": bool(job.get("refinement_intent")),
            "refinement_turn": metadata.get("refinement_turn"),
        }

    def _attach_session_workbench(self, session: dict[str, Any], jobs: list[dict[str, Any]]) -> dict[str, Any]:
        """Session-native state remains correct while older runs are selected."""
        key = self._refinement_key(session)
        session["active_refinement"] = RefinementStore(self.settings).session_summary(key) if key else None
        session["runs"] = [self._run_view(item) for item in jobs]
        session["latest_job"] = jobs[0] if jobs else None
        return session

    @staticmethod
    def _identity_of(session: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(session.get("channel") or ""),
            str(session.get("operator_id") or ""),
            str(session.get("source_chat_id") or ""),
        )

    @staticmethod
    def _activity_key(session: dict[str, Any]) -> float:
        raw = str(session.get("last_activity") or "")
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0

    def _grouped_job_sessions(self, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Sessions reconstructed from queue jobs (task runs, legacy chats)."""
        grouped: dict[str, dict[str, Any]] = {}
        for job in jobs:
            chat_id = str(job.get("chat_id") or "")
            session_id = self._session_key(job, source_key="chat_id")
            if not session_id:
                continue
            session = grouped.setdefault(session_id, {
                "id": session_id,
                "channel": job.get("channel"),
                "operator_id": job.get("operator_id"),
                "source_chat_id": chat_id,
                "created_at": job.get("created_at"),
                "last_activity": job.get("updated_at") or job.get("created_at"),
                "job_count": 0,
                "message_count": 0,
                "latest_job": None,
                "title": job.get("prompt_preview") or "Session",
            })
            session["job_count"] += 1
            if session["latest_job"] is None:
                session["latest_job"] = job
        return list(grouped.values())

    def list_sessions(self, limit: int = 50, *, with_refinements: bool = True) -> list[dict[str, Any]]:
        transcript_sessions = get_transcript_store(self.settings).list_sessions(limit)
        # Callers that skip refinements read state, counts, and activity only.
        jobs = self.queue.list_jobs(500, brief=not with_refinements)
        if transcript_sessions:
            latest_by_session: dict[tuple[str, str, str], dict[str, Any]] = {}
            for job in jobs:
                key = (
                    str(job.get("channel") or ""),
                    str(job.get("operator_id") or ""),
                    str(job.get("chat_id") or ""),
                )
                if all(key) and key not in latest_by_session:
                    latest_by_session[key] = job
            for session in transcript_sessions:
                session["last_activity"] = session.get("updated_at") or session.get("created_at")
                key = (
                    str(session.get("channel") or ""),
                    str(session.get("operator_id") or ""),
                    str(session.get("source_chat_id") or ""),
                )
                session["latest_job"] = latest_by_session.get(key)

        # Job-only sessions (task runs whose transcript was never written, or
        # installs without a transcript yet) are listed too. A session that has
        # both a transcript row and jobs is already in the list, once.
        known_ids = {str(session.get("id") or "") for session in transcript_sessions}
        known_identities = {self._identity_of(session) for session in transcript_sessions}
        job_only = [
            session for session in self._grouped_job_sessions(jobs)
            if session["id"] not in known_ids
            and self._identity_of(session) not in known_identities
        ]
        # Callers that never read active_refinement (list_agents) skip this.
        # Only chats with an active chain need a key: resolving every row
        # queries agent conversations and can insert a conversation root.
        if with_refinements and (transcript_sessions or job_only):
            from conveyor.agents.agents import lookup_cache
            store = RefinementStore(self.settings)
            active_bases: set[str] = set()
            for session_id in store.active_session_ids():
                active_bases.add(session_id)
                active_bases.add(session_id.rsplit(":conversation:", 1)[0])
            with lookup_cache():
                ref_keys = {
                    id(session): self._refinement_key_when_active(session, active_bases)
                    for session in transcript_sessions
                }
                job_keys = {
                    id(session): self._refinement_key_when_active(session, active_bases)
                    for session in job_only
                }
            summaries = store.active_summaries([
                key for key in (*ref_keys.values(), *job_keys.values()) if key
            ])
            for session in transcript_sessions:
                session["active_refinement"] = summaries.get(ref_keys.get(id(session)) or "")
            for session in job_only:
                session["active_refinement"] = summaries.get(job_keys.get(id(session)) or "")
        rows = [*transcript_sessions, *job_only]
        rows.sort(key=self._activity_key, reverse=True)
        return rows[:limit]

    def get_session(self, session_id: str, *, message_limit: int | None = None) -> dict[str, Any] | None:
        transcript = get_transcript_store(self.settings).get_session(session_id, message_limit=message_limit)
        if transcript is not None:
            source_chat_id = str(transcript.get("source_chat_id") or "")
            jobs = self.list_jobs(
                200, session_id=source_chat_id,
                channel=str(transcript.get("channel") or ""),
                operator_id=str(transcript.get("operator_id") or ""),
            )
            transcript["last_activity"] = transcript.get("updated_at") or transcript.get("created_at")
            transcript["jobs"] = jobs
            transcript["job_count"] = len(jobs)
            return self._attach_session_workbench(transcript, jobs)
        # Legacy transcript-less sessions are only safe to reconstruct when
        # their chat ID belongs to a single channel/operator scope. A raw chat
        # ID can collide across Telegram, Feishu and Web.
        # The stable ID is the only cross-channel-safe lookup. A legacy raw
        # chat ID is accepted only when the queue has one unambiguous identity.
        recent = self.list_jobs(500)
        jobs = [
            job for job in recent
            if self._session_key(job, source_key="chat_id") == session_id
        ][:200]
        if not jobs:
            legacy = [job for job in recent if job.get("chat_id") == session_id]
            identities = {self._session_key(item, source_key="chat_id") for item in legacy}
            if len(identities) != 1 or None in identities:
                empty = self._empty_agent_session(session_id) if not legacy else None
                return self._attach_session_workbench(empty, []) if empty else None
            jobs = legacy[:200]
        session = {
            "id": session_id,
            "channel": jobs[0].get("channel"),
            "operator_id": jobs[0].get("operator_id"),
            "source_chat_id": jobs[0].get("chat_id"),
            "created_at": jobs[-1].get("created_at"),
            "last_activity": jobs[0].get("updated_at") or jobs[0].get("created_at"),
            "jobs": jobs,
            "messages": [],
            "job_count": len(jobs),
        }
        return self._attach_session_workbench(session, jobs)

    def _empty_agent_session(self, session_id: str) -> dict[str, Any] | None:
        """An agent's conversation exists from the moment the agent does."""
        from conveyor.agents import agents

        if not agents.enabled(self.settings):
            return None
        for agent in agents.AgentStore(self.settings).list():
            if agent["session_id"] == session_id:
                return {
                    "id": session_id, "channel": agents.WEB_CHANNEL, "operator_id": agents.WEB_OPERATOR,
                    "source_chat_id": agents.chat_id_for(agent["id"]), "title": agent["name"],
                    "created_at": None, "last_activity": None,
                    "jobs": [], "messages": [], "job_count": 0, "message_count": 0,
                }
        return None

    def resolve_session_identity(self, session_id: str) -> tuple[str, str, str] | None:
        transcript = get_transcript_store(self.settings).get_session(session_id)
        if transcript is None:
            return None
        channel = str(transcript.get("channel") or "")
        operator_id = str(transcript.get("operator_id") or "")
        source_chat_id = str(transcript.get("source_chat_id") or "")
        if channel not in ("telegram", "feishu", "web") or not operator_id or not source_chat_id:
            return None
        return channel, operator_id, source_chat_id

    def archive_session(self, session_id: str) -> bool:
        return get_transcript_store(self.settings).archive_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        return get_transcript_store(self.settings).delete_session(session_id)

    def events(self, job_id: str, after: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        return [item.to_dict() for item in get_event_store(self.settings).list(job_id, after, limit)]

    def _runtime_metadata(self, job: dict[str, Any]) -> dict[str, Any] | None:
        runtime_id = str((job.get("metadata") or {}).get("runtime_job_id") or "")
        if not runtime_id or not all(c.isalnum() or c in "-_" for c in runtime_id):
            return None
        path = Path(self.settings.codex_task_root) / "logs" / runtime_id / "job.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(value, dict):
            return None
        allowed = {
            "id", "mode", "state", "started_at", "finished_at", "return_code",
            "worktree_path", "last_event", "attempt", "max_attempts", "usage",
        }
        return {key: value.get(key) for key in allowed if key in value}

    def _worktree(self, job: dict[str, Any]) -> Path | None:
        runtime = self._runtime_metadata(job) or {}
        raw = runtime.get("worktree_path") or (job.get("metadata") or {}).get("worktree_path")
        if not raw:
            return None
        path = Path(str(raw)).resolve()
        root = (Path(self.settings.codex_task_root) / "worktrees").resolve()
        if root not in path.parents:
            return None
        return path

    # The job list is polled every few seconds and runs `git status` per job with
    # a worktree. A finished job's worktree only changes through Apply/Discard
    # (decide_approval clears this) or a manual edit, so its list entry may be up
    # to _CHANGED_FILES_TTL seconds old. Running jobs and get_job stay live.
    _CHANGED_FILES_TTL = 20.0
    _FINISHED_STATES = frozenset({"completed", "failed", "cancelled", "interrupted"})

    def _changed_files(self, job: dict[str, Any], *, cached: bool = False) -> list[dict[str, Any]]:
        worktree = self._worktree(job)
        if not worktree or not worktree.exists():
            return []
        use_cache = cached and str(job.get("state") or "") in self._FINISHED_STATES
        cache: dict[str, tuple[float, list[dict[str, Any]]]] = self.__dict__.setdefault("_changed_files_cache", {})
        key = str(worktree)
        now = time.monotonic()
        if use_cache:
            hit = cache.get(key)
            if hit and hit[0] > now:
                return [dict(entry) for entry in hit[1]]
        import subprocess
        result = subprocess.run(
            ["git", "status", "--short"], cwd=worktree,
            capture_output=True, text=True, timeout=5, check=False,
            env=__import__("conveyor.core.subprocess_env", fromlist=["*"]).utility_env(self.settings),
        )
        files = []
        for line in result.stdout.splitlines()[:200]:
            if len(line) >= 4:
                files.append({"status": line[:2].strip(), "path": line[3:]})
        if result.returncode == 0:
            if len(cache) > 256:
                cache.clear()
            cache[key] = (now + self._CHANGED_FILES_TTL, [dict(entry) for entry in files])
        return files

    async def diff(self, job_id: str) -> dict[str, Any] | None:
        job = self.get_job(job_id)
        if job is None:
            return None
        worktree = self._worktree(job)
        text = await self.runner.diff_job(job_id, worktree)
        additions = deletions = 0
        files: list[dict[str, Any]] = []
        if worktree and worktree.exists():
            import subprocess
            result = subprocess.run(
                ["git", "diff", "--numstat", "HEAD", "--", "."], cwd=worktree,
                capture_output=True, text=True, timeout=10, check=False,
                env=__import__("conveyor.core.subprocess_env", fromlist=["*"]).utility_env(self.settings),
            )
            for line in result.stdout.splitlines()[:500]:
                parts = line.split("\t", 2)
                if len(parts) != 3:
                    continue
                added, removed, path = parts
                add_n = int(added) if added.isdigit() else 0
                del_n = int(removed) if removed.isdigit() else 0
                additions += add_n; deletions += del_n
                files.append({"path": path, "additions": add_n, "deletions": del_n})
        return {
            "job_id": job_id, "worktree": str(worktree) if worktree else None,
            "diff": text, "stats": {"files": len(files), "additions": additions, "deletions": deletions},
            "files": files,
        }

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

        from handlers.tools.confirm import list_pending, _CONFIRM_TTL_SECONDS
        from handlers.tools.registry import get_tool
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
                return {"id": approval_id, "status": "expired"}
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
        if approve:
            job = self.get_job(job_id)
            if job is None:
                result = "Job no longer exists."
            else:
                worktree = self._worktree(job)
                emit_event(self.settings, f"{action}.started", job_id, {})
                if action == "apply":
                    result = await self.runner.apply_job(job_id, worktree)
                    kind = "apply.completed"
                else:
                    result = await self.runner.discard_job(job_id, worktree)
                    kind = "discard.completed"
                emit_event(self.settings, kind, job_id, {"result": result})
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "UPDATE web_approvals SET result = ? WHERE id = ?",
                    (truncate(redact_text(result), 4_000), approval_id),
                )
        finally:
            connection.close()
        return {"id": approval_id, "job_id": job_id, "action": action, "status": status, "result": result}

    async def cancel_job(self, job_id: str) -> tuple[bool, str]:
        job = self.get_job(job_id)
        if job is None:
            return False, "Job not found."
        if job.get("state") == "queued":
            return await self.queue.cancel(job_id)
        # The job may be running on another lane's runner in this process.
        from conveyor.core.job_lanes import runner_of_job
        lane_runner = runner_of_job(self.runner, job_id)
        if lane_runner is not None:
            result = await lane_runner.cancel()
            return True, result
        if job.get("state") != "running":
            return False, f"Job is {job.get('state') or 'not running'}."
        control = get_runtime_control(self.settings)
        owner_id = str((job.get("metadata") or {}).get("execution_owner_id") or "").strip()
        if not owner_id:
            owner_id = control.owner_for_job(job_id) or ""
        if not owner_id:
            # A restart can leave a job RUNNING with nothing behind it; the
            # owner pressing 停止 must be able to clear it.
            reclaim = getattr(self.queue, "reclaim_orphaned", None)
            if reclaim is not None and reclaim(job_id):
                # The lane is free now; start whatever was waiting behind it.
                start_next = getattr(self.queue, "start_next", None)
                if start_next is not None:
                    try:
                        await start_next()
                    except Exception:
                        logger.warning("Could not start the next job after clearing %s", job_id, exc_info=True)
                return True, f"任务 {job_id} 已经没有在运行（服务重启过），已标记为中断。"
            return False, "Running job has no live execution owner yet; retry after the runner starts streaming."
        command = control.submit(job_id, owner_id, COMMAND_CANCEL)
        emit_event(self.settings, "task.cancel_requested", job_id, {"command_id": command.id})
        return True, f"Cancellation requested for {job_id}."

    async def emergency_stop(self) -> str:
        from handlers.tools.executors import exec_computer_stop
        from agent_coordination import agent_delegation_worker
        agent_delegation_worker.cancel_operator(self.settings, "web-console")
        return await exec_computer_stop(self.settings, "")

    def request_host_screen(self) -> dict[str, Any]:
        """Request one explicit, read-only host screenshot for the Web Console."""
        if not getattr(self.settings, "conveyor_desktop_upload_enabled", False):
            return {
                "ok": False,
                "error": "thumbnail_preview_disabled",
                "message": "Host-screen thumbnail sharing is disabled; screenshots remain on the Mac.",
            }

        from channel.types import InboundMessage
        from conveyor.desktop.desktop_observe_requests import create_observe_request, list_recent_observe_requests
        from conveyor.desktop.desktop_upload_requests import list_recent_upload_requests

        marker = "web-console-host-screen-preview"
        uploads = list_recent_upload_requests(self.settings, limit=10)
        for record in list_recent_observe_requests(self.settings, limit=10):
            if record.get("created_by_channel") != "web" or record.get("user_request") != marker:
                continue
            upload = next(
                (item for item in uploads if item.get("observe_request_id") == record.get("request_id")),
                None,
            )
            pending_observe = record.get("status") in ("pending", "claimed")
            pending_upload = isinstance(upload, dict) and upload.get("status") in ("pending", "claimed")
            if pending_observe or pending_upload:
                return {
                    "ok": True,
                    "request": {
                        "request_id": record.get("request_id"),
                        "status": record.get("status"),
                        "created_at": record.get("created_at"),
                    },
                    "already_pending": True,
                }

        msg = InboundMessage(
            channel="web",
            operator_id="web-console",
            chat_id="web-console",
            message_id=f"web-screen-{uuid.uuid4().hex}",
            text="Capture host screen for Web Console preview",
            chat_type="p2p",
        )
        result = create_observe_request(
            self.settings,
            msg,
            marker,
            auto_upload_thumbnail=True,
            auto_delivery=False,
        )
        if not result.get("ok"):
            return result
        record = result.get("request") or {}
        return {
            "ok": True,
            "request": {
                "request_id": record.get("request_id"),
                "status": record.get("status"),
                "created_at": record.get("created_at"),
            },
        }

    def computer_status(self) -> dict[str, Any]:
        from conveyor.desktop.desktop_computer_requests import get_active_task, arm_remaining_seconds, is_direct_mode_active
        from conveyor.desktop.desktop_observe_requests import list_recent_observe_requests
        from conveyor.desktop.desktop_upload_requests import (
            ensure_upload_request_for_observe,
            list_recent_upload_requests,
        )
        upload_records = list_recent_upload_requests(self.settings, limit=10)
        screen_request = None
        marker = "web-console-host-screen-preview"
        observe_records = list_recent_observe_requests(self.settings, limit=10)
        host_screen_records = [
            record for record in observe_records
            if record.get("created_by_channel") == "web" and record.get("user_request") == marker
        ]
        for record in host_screen_records:
            if (
                getattr(self.settings, "conveyor_desktop_upload_enabled", False)
                and record.get("status") == "completed"
                and record.get("auto_upload_thumbnail")
            ):
                ensure_upload_request_for_observe(
                    self.settings,
                    record,
                    created_by_channel="web",
                    created_by_chat_id="web-console",
                    created_by_operator_id="web-console",
                )
                upload_records = list_recent_upload_requests(self.settings, limit=10)
            upload = next(
                (item for item in upload_records if item.get("observe_request_id") == record.get("request_id")),
                None,
            )
            screen_request = {
                "request_id": record.get("request_id"),
                "status": record.get("status"),
                "created_at": record.get("created_at"),
                "error": record.get("error") if record.get("status") == "failed" else None,
                "upload_status": upload.get("status") if isinstance(upload, dict) else None,
            }
            break

        host_request_ids = {record.get("request_id") for record in host_screen_records}
        screenshots: list[dict[str, Any]] = []
        for record in upload_records:
            result = record.get("result") if isinstance(record.get("result"), dict) else {}
            if (
                record.get("observe_request_id") not in host_request_ids
                or record.get("status") != "completed"
                or not result.get("thumbnail_path")
            ):
                continue
            screenshots.append({
                "artifact_id": record.get("upload_id"),
                "created_at": result.get("created_at") or record.get("updated_at"),
                "width": result.get("width"), "height": result.get("height"),
                "bytes": result.get("bytes"), "node_id": result.get("node_id"),
            })
            if len(screenshots) == 5:
                break

        active = get_active_task(self.settings)
        return {
            "armed": is_direct_mode_active(self.settings),
            "arm_remaining_seconds": arm_remaining_seconds(self.settings),
            "active_task": active if isinstance(active, dict) else None,
            "screenshots": screenshots,
            "screen_preview_enabled": bool(
                getattr(self.settings, "conveyor_desktop_upload_enabled", False)
            ),
            "screen_request": screen_request,
        }

    def artifact_path(self, artifact_id: str) -> Path | None:
        if not artifact_id or not all(ch.isalnum() or ch in "-_" for ch in artifact_id):
            return None
        from conveyor.desktop.desktop_upload_requests import get_upload_request
        from handlers.tools.observe_tools import resolve_upload_temp_dir
        record = get_upload_request(self.settings, artifact_id)
        result = record.get("result") if isinstance(record, dict) and isinstance(record.get("result"), dict) else {}
        raw = result.get("thumbnail_path")
        if not raw:
            return None
        path = Path(str(raw)).resolve()
        root = resolve_upload_temp_dir(self.settings).resolve()
        if root not in path.parents or path.suffix.lower() != ".png" or not path.is_file():
            return None
        return path

    def nodes(self) -> list[dict[str, Any]]:
        from nodes.registry import list_nodes
        result = []
        for node in list_nodes(self.settings):
            result.append({
                "id": node.node_id,
                "name": node.display_name,
                "type": node.node_type.value,
                "status": node.status.value,
                "last_seen_at": node.last_seen_at,
                "capabilities": list(node.capabilities),
                "trust_level": node.trust_level.value,
                "metadata": node.metadata,
            })
        return result

    def system_status(self) -> dict[str, Any]:
        disk_path = Path(self.settings.codex_task_root)
        if not disk_path.exists():
            disk_path = Path(self.settings.codex_workspace_root)
        if not disk_path.exists():
            disk_path = Path.cwd()
        usage = shutil.disk_usage(disk_path)
        memory: dict[str, int | None] = {"total": None, "available": None}
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            values: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                key, _, raw = line.partition(":")
                try:
                    values[key] = int(raw.strip().split()[0]) * 1024
                except (ValueError, IndexError):
                    continue
            memory = {"total": values.get("MemTotal"), "available": values.get("MemAvailable")}
        jobs = self.queue.list_jobs(500)
        counts: dict[str, int] = {}
        for job in jobs:
            state = str(job.get("state") or "unknown")
            counts[state] = counts.get(state, 0) + 1
        return {
            "uptime_seconds": int(time.time() - self.started_at),
            "load_average": list(os.getloadavg()),
            "cpu_count": os.cpu_count(),
            "memory": memory,
            "disk": {"total": usage.total, "used": usage.used, "free": usage.free},
            "queue": {"depth": self.queue.queue_length, "paused": self.queue.is_paused, "states": counts},
            "channels": {
                "telegram": {"configured": bool(self.settings.telegram_bot_token)},
                "feishu": {"configured": bool(self.settings.lark_app_id and self.settings.lark_app_secret)},
            },
            "nodes": self.nodes(),
            "features": {
                "long_term_memory": bool(getattr(self.settings, "long_term_memory_enabled", False) or getattr(self.settings, "memory_v2_enabled", False)),
                "memory_v2": bool(getattr(self.settings, "memory_v2_enabled", False)),
                "routines": bool(getattr(self.settings, "routines_enabled", False)),
                "webhooks": bool(getattr(self.settings, "webhooks_enabled", False) or getattr(self.settings, "hooks_enabled", False))
                and bool(getattr(self.settings, "routines_enabled", False)),
                "approval_inbox": bool(getattr(self.settings, "approval_inbox_enabled", False)),
                "skills": bool(getattr(self.settings, "skills_enabled", False)),
                "workflows": bool(getattr(self.settings, "workflows_enabled", False)),
                "provider_key_scoping": bool(getattr(self.settings, "child_env_scope_provider_keys", False)),
                # A chat model the server already has (saved or from .env), so the console
                # does not keep asking for 模型设置 when one is configured by env vars.
                "chat_model_configured": chat_model_configured(self.settings),
                "mobile_ui": bool(getattr(self.settings, "web_mobile_ui", False)),
                "pwa": bool(getattr(self.settings, "pwa_enabled", False)),
                "mcp": bool(getattr(self.settings, "mcp_enabled", False)),
                "approval_relay": bool(getattr(self.settings, "approval_relay_enabled", False)),
                "subagents": bool(getattr(self.settings, "subagents_enabled", False))
                and bool(getattr(self.settings, "chat_tools_enabled", False)),
                "teammate": bool(getattr(self.settings, "teammate_enabled", True)),
                "live_screen": bool(getattr(self.settings, "live_screen_enabled", False)),
                "agents": getattr(self.settings, "agents_enabled", False) is True,
                "workers": bool(getattr(self.settings, "workers_enabled", False)),
                "agent_supervisor": bool(__import__("conveyor.agents.supervisor_service", fromlist=["*"]).is_enabled(self.settings)),
            },
        }

    def workers_payload(self, force_detect: bool = False) -> dict[str, Any]:
        from conveyor.agents import workers
        return workers.get_workers_payload(self.settings, force_detect=force_detect)

    # ---- agents -----------------------------------------------------------

    def _agent_last_message(self, agent: dict[str, Any]) -> dict[str, Any] | None:
        """Newest stored turn across this agent's main session and web topic sessions."""
        from conveyor.agents import agent_conversations as conversations
        from conveyor.agents import agents

        store = get_transcript_store(self.settings)
        session_ids = [agent["session_id"]]
        if conversations.enabled(self.settings):
            from channel.types import InboundMessage

            msg = InboundMessage(
                channel=agents.WEB_CHANNEL,
                operator_id=agents.WEB_OPERATOR,
                chat_id=agents.chat_id_for(agent["id"]),
                message_id=None,
                text="",
                chat_type="p2p",
            )
            try:
                for row in conversations.list_for_entry(self.settings, msg):
                    session_ids.append(conversations.transcript_id(row))
            except (PermissionError, ValueError):
                pass
        best: dict[str, Any] | None = None
        best_at = ""
        # dict.fromkeys keeps the first-seen order. An equal timestamp keeps the
        # later id, so the comparison stays >=.
        ordered_ids = list(dict.fromkeys(session_ids))
        found = store.last_messages(ordered_ids)
        for session_id in ordered_ids:
            last = found.get(session_id)
            if not last:
                continue
            at = str(last.get("created_at") or "")
            if at >= best_at:
                best_at = at
                best = {**last, "session_id": session_id}
        return best

    def _readable_message(self, session_id: str) -> dict[str, Any] | None:
        """Newest message worth a preview line: not a failure, notice or status line."""
        try:
            recent = get_transcript_store(self.settings).recent_messages(session_id, limit=30)
        except Exception:
            return None
        for row in reversed(recent):
            if not _hidden_from_preview(row):
                return row
        return None

    def _agent_view(self, agent: dict[str, Any], sessions: dict[str, dict[str, Any]], waiting: set[str]) -> dict[str, Any]:
        """An agent plus what its row in the list shows: preview and status."""
        from conveyor.core.redaction import redact_text

        session_id = agent["session_id"]
        session = sessions.get(session_id) or {}
        last = self._agent_last_message(agent) or get_transcript_store(self.settings).last_message(session_id)
        # A failed run or a notice is not a preview line: the row shows a red dot for a failure
        # and keeps the newest real exchange as its text.
        last_failed = bool(last) and _is_failure_row(last)
        newest = last
        if last and _hidden_from_preview(last):
            last = self._readable_message(str(last.get("session_id") or session_id))
        latest_job = session.get("latest_job") or {}
        if session_id in waiting:
            status = "waiting"
        elif latest_job.get("state") in ("running", "queued"):
            status = "working"
        else:
            status = "idle"
        preview = " ".join(redact_text(str((last or {}).get("content") or "")).split())[:160]
        # Jobs only run in a project folder that is the root of a git repository.
        workspace_status = ""
        if agent.get("workspace_path"):
            folder = Path(agent["workspace_path"])
            workspace_status = "ok" if (folder / ".git").exists() else ("not_git" if folder.is_dir() else "missing")
        return {
            **agent,
            "workspace_status": workspace_status,
            "status": status,
            "last_message": preview,
            "last_message_role": (last or {}).get("role"),
            "last_failed": last_failed,
            "last_activity": (newest or {}).get("created_at") or session.get("last_activity"),
            "message_count": session.get("message_count") or 0,
        }

    def list_agents(self) -> dict[str, Any]:
        from conveyor.agents import agents

        with agents.lookup_cache():
            if not agents.enabled(self.settings):
                return {"enabled": False, "agents": []}
            # Agent rows read latest_job, message_count and last_activity only.
            sessions = {str(item.get("id")): item for item in self.list_sessions(200, with_refinements=False)}
            waiting = {str(item.get("session_id") or "") for item in self.list_approvals()}
            return {
                "enabled": True,
                "agents": [
                    self._agent_view(agent, sessions, waiting)
                    for agent in agents.AgentStore(self.settings).list()
                ],
            }

    def save_agent(self, agent_id: str | None, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Create (agent_id None) or update an agent; None when it does not exist."""
        from conveyor.agents import agents

        store = agents.AgentStore(self.settings)
        agent = store.create(payload) if agent_id is None else store.update(agent_id, payload)
        return self._agent_view(agent, {}, set()) if agent else None

    def archive_agent(self, agent_id: str) -> bool:
        from conveyor.agents import agents

        return agents.AgentStore(self.settings).archive(agent_id)

    def _agent_screenshot_node(self, agent: dict[str, Any]) -> str:
        """Node name recorded on screenshots taken on this agent's desktop."""
        from conveyor.agents import agents
        from conveyor.desktop.desktop_computer_requests import x11_node_id

        if agent.get("display") is not None and agents.desktops_enabled(self.settings):
            return x11_node_id(agents.takeover_scope(agent["id"]))
        return str(getattr(self.settings, "conveyor_desktop_node_id", "") or "")

    def _agent_screenshots(self, agent: dict[str, Any], limit: int = 12) -> list[dict[str, Any]]:
        from conveyor.desktop.desktop_screenshot import resolve_screenshot_dir

        node = self._agent_screenshot_node(agent)
        root = resolve_screenshot_dir(self.settings)
        if not node or not root.is_dir():
            return []
        found: list[dict[str, Any]] = []
        metas = sorted(root.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)[:400]
        for meta in metas:
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("node_id") != node or not meta.with_suffix(".png").is_file():
                continue
            found.append({
                "id": meta.stem, "created_at": data.get("created_at"),
                "width": data.get("width"), "height": data.get("height"),
            })
            if len(found) >= limit:
                break
        return found

    def agent_screenshot_path(self, agent_id: str, screenshot_id: str) -> Path | None:
        """PNG of one screenshot, only if it was taken on that agent's desktop."""
        from conveyor.agents import agents
        from conveyor.desktop.desktop_screenshot import resolve_screenshot_dir

        if not agents.enabled(self.settings) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}", screenshot_id or ""):
            return None
        agent = agents.AgentStore(self.settings).get(agent_id)
        if agent is None or agent["archived"]:
            return None
        root = resolve_screenshot_dir(self.settings).resolve()
        png = (root / f"{screenshot_id}.png").resolve()
        meta = png.with_suffix(".json")
        if root not in png.parents or not png.is_file() or not meta.is_file():
            return None
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        node = self._agent_screenshot_node(agent)
        return png if node and isinstance(data, dict) and data.get("node_id") == node else None

    def agent_library(self, agent_id: str) -> dict[str, Any] | None:
        """What an agent has accumulated: files it changed, its checks, memory, screenshots."""
        from conveyor.agents import agents

        if not agents.enabled(self.settings):
            return None
        agent = agents.AgentStore(self.settings).get(agent_id)
        if agent is None or agent["archived"]:
            return None
        session = self.get_session(agent["session_id"]) or {}
        jobs = [
            {
                "id": job.get("id"), "state": job.get("state"),
                "prompt_preview": job.get("prompt_preview"), "updated_at": job.get("updated_at"),
                "changed_files": job.get("changed_files"),
            }
            for job in (session.get("jobs") or [])[:30] if job.get("changed_files")
        ]
        routine_items: list[dict[str, Any]] = []
        if getattr(self.settings, "routines_enabled", False):
            from conveyor.automation import routines
            routine_items = [
                {key: item.get(key) for key in ("id", "name", "schedule", "enabled", "next_run_at", "last_run_at")}
                for item in routines.list_routines(self.settings)
                if item.get("agent_id") == agent_id
            ]
        memory = None
        if getattr(self.settings, "long_term_memory_enabled", False) or getattr(self.settings, "memory_v2_enabled", False):
            from personal_tools import long_term_memory as ltm
            if getattr(self.settings, "memory_v2_enabled", False):
                from personal_tools import memory_v2 as ltm
            owner = ltm.WEB_OPERATOR if agent["is_default"] else ltm.agent_owner(agent_id)
            rows = ltm.list_facts(self.settings, owner)
            memory = {
                "profile": sum(1 for row in rows if row["kind"] == "profile"),
                "log": sum(1 for row in rows if row["kind"] == "log"),
            }
        return {
            "agent_id": agent_id, "jobs": jobs, "routines": routine_items, "memory": memory,
            "screenshots": self._agent_screenshots(agent),
        }

    def teammate_status(self) -> dict[str, Any]:
        """Return structured Always-On Teammate sentry telemetry."""
        from personal_tools.sentry import SentryState, teammate_status_text
        state = SentryState.load(self.settings)
        return {
            "enabled": bool(getattr(self.settings, "teammate_enabled", True)),
            "is_paused": state.is_effective_paused(),
            "paused_until": state.paused_until,
            "muted_sources": state.muted_sources,
            "interval_seconds": getattr(self.settings, "sentry_interval_seconds", 300),
            "cooldown_seconds": getattr(self.settings, "sentry_cooldown_seconds", 7200),
            "last_patrol_at": state.last_patrol_at,
            "total_alerts_count": state.total_alerts_count,
            "recent_alerts": state.recent_alerts,
            "monitored_services": list(getattr(self.settings, "sentry_monitored_services", ())),
            "thresholds": {
                "disk_pct": getattr(self.settings, "sentry_disk_threshold_pct", 90.0),
                "disk_gb": getattr(self.settings, "sentry_disk_threshold_gb", 3.0),
                "load_ratio": getattr(self.settings, "sentry_load_threshold_ratio", 2.0),
                "error_burst": getattr(self.settings, "sentry_error_burst_threshold", 5),
            },
            "status_text": teammate_status_text(self.settings),
        }

    def teammate_run_patrol(self, force: bool = True) -> dict[str, Any]:
        """Trigger an immediate live sentry health inspection."""
        from personal_tools.sentry import run_sentry_patrol
        from dataclasses import asdict
        to_deliver, suppressed = run_sentry_patrol(self.settings, force=force, dry_run=True)
        return {
            "ok": True,
            "is_healthy": len(to_deliver) == 0,
            "alerts": [asdict(a) for a in to_deliver],
            "suppressed": [asdict(a) for a in suppressed],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def teammate_action(self, action: str, value: Any = None) -> dict[str, Any]:
        """Execute a state mutation action on the sentry (pause, resume, mute, unmute)."""
        from personal_tools.sentry import SentryState
        state = SentryState.load(self.settings)
        if action == "pause":
            try:
                hours = float(value) if value else 24.0
            except (ValueError, TypeError):
                hours = 24.0
            until = state.pause(hours)
            state.save(self.settings)
            return {"ok": True, "action": "pause", "paused_until": until}
        elif action == "resume":
            state.resume()
            state.save(self.settings)
            return {"ok": True, "action": "resume"}
        elif action == "mute":
            source = str(value or "").strip().lower()
            changed = state.mute(source)
            if changed:
                state.save(self.settings)
            return {"ok": True, "action": "mute", "muted_sources": state.muted_sources}
        elif action == "unmute":
            source = str(value or "").strip().lower()
            changed = state.unmute(source)
            if changed:
                state.save(self.settings)
            return {"ok": True, "action": "unmute", "muted_sources": state.muted_sources}
        return {"ok": False, "error": f"Unknown action '{action}'"}


def _is_failure_row(row: dict[str, Any]) -> bool:
    from conveyor.web.web_chat import is_failure_text

    if row.get("role") != "assistant":
        return False
    return row.get("kind") == "error" or is_failure_text(str(row.get("content") or ""))


def _hidden_from_preview(row: dict[str, Any]) -> bool:
    return row.get("kind") in ("notice", "status", "change_card", "delegation_card") or _is_failure_row(row)
