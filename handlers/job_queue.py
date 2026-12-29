"""handlers/job_queue.py — persistent FIFO queue for Codex jobs.

P4.4: Makes the Codex job queue survive bot restarts, deploy restarts, and VPS reboots
by storing queue items in SQLite under codex_memory_root/state/job_queue.sqlite3.

Multi-turn refinement adds only persistent execution intent here. Queue jobs
remain independent; a session-scoped refinement chain is resolved when the
runtime job actually starts, so a queued follow-up can wait for the previous
turn to create its worktree.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Awaitable, Callable, Any

from conveyor.core.redaction import redact_text
from handlers.queueing import ownership
from handlers.queueing.models import (
    DEFAULT_MAX_QUEUE_LENGTH,
    QueueJobState,
    QueuedJob,
)
from handlers.queueing.ownership import (
    _job_worktree,
    _orphaned,
    _owner_alive,
    _process_identity,
    _worktree_dir_exists,
    _worktree_in_use,
)
from handlers.queueing.preview import (
    _PREVIEW_CACHE,
    _PREVIEW_CACHE_LOCK,
    _PREVIEW_CACHE_MAX,
    _prompt_preview,
)
from handlers.queueing.recovery import QueueRecoveryMixin
from handlers.queueing.refinement import QueueRefinementMixin
from handlers.queueing.store import QueueStoreMixin
from handlers.queueing.views import QueueViewsMixin

if TYPE_CHECKING:
    from channel.types import InboundMessage, OutboundPort
    from runner import CodexRunner
    from conveyor.core.config import Settings

logger = logging.getLogger(__name__)


class JobQueue(QueueStoreMixin, QueueRecoveryMixin, QueueRefinementMixin, QueueViewsMixin):
    """Persistent FIFO queue for Codex jobs using SQLite."""

    def __init__(self, max_length: int = DEFAULT_MAX_QUEUE_LENGTH) -> None:
        self._max_length = max_length
        self._lock_obj: asyncio.Lock | None = None
        self._paused: bool = False
        self._counter: int = 0
        self._start_callback: Callable[[QueuedJob], Awaitable[None]] | None = None
        self._settings: "Settings | None" = None
        self._runner: "CodexRunner | None" = None
        self._memory_references: dict[str, dict[str, Any]] = {}

    @property
    def _lock(self) -> asyncio.Lock:
        if self._lock_obj is None:
            self._lock_obj = asyncio.Lock()
        return self._lock_obj

    def _read_paused(self, conn: sqlite3.Connection | None = None) -> bool:
        """Refresh the pause flag from queue_metadata.

        One indexed read, on the caller's connection when one is already open.
        A failed read keeps the last known value.
        """
        opened: sqlite3.Connection | None = None
        try:
            if conn is None:
                opened = self._get_conn()
                conn = opened
            row = conn.execute(
                "SELECT value FROM queue_metadata WHERE key = 'paused'"
            ).fetchone()
            self._paused = bool(row and row[0] == "true")
        except Exception:
            # A failed read must not resume a paused queue or pause a live one.
            logger.debug("queue pause flag unreadable; keeping last known value", exc_info=True)
        finally:
            if opened is not None:
                opened.close()
        return self._paused

    @property
    def is_paused(self) -> bool:
        return self._read_paused()

    @property
    def queue_length(self) -> int:
        conn = self._get_conn()
        try:
            return int(conn.execute(
                "SELECT COUNT(*) FROM queued_jobs WHERE state = 'queued'"
            ).fetchone()[0])
        finally:
            conn.close()

    def _parallel_limit(self) -> int:
        from conveyor.core.job_lanes import parallel_limit
        return parallel_limit(self._settings) if self._settings is not None else 1

    @staticmethod
    def _startable_row(conn: sqlite3.Connection, limit: int) -> sqlite3.Row | None:
        """Oldest queued job that may start now: its lane is free and the
        number of running jobs is below the limit. With a limit of 1 this is
        "the oldest queued job, if nothing is running"."""
        running = [str(row[0] or "default") for row in conn.execute(
            "SELECT lane FROM queued_jobs WHERE state = 'running'"
        )]
        if len(running) >= limit:
            return None
        busy = set(running)
        for row in conn.execute(
            "SELECT * FROM queued_jobs WHERE state = 'queued' ORDER BY position ASC, created_at ASC"
        ):
            if str(row["lane"] or "default") not in busy:
                return row
        return None

    def can_start(self, queue_job_id: str) -> bool:
        """Whether this queued job is the one that would start right now."""
        conn = self._get_conn()
        try:
            if self._read_paused(conn):
                return False
            if conn.execute(
                "SELECT 1 FROM queue_metadata WHERE key = 'deploy_fence' LIMIT 1"
            ).fetchone():
                return False
            row = self._startable_row(conn, self._parallel_limit())
            return row is not None and str(row["id"]) == str(queue_job_id)
        finally:
            conn.close()

    def would_wait(self, msg: Any, runner: Any) -> bool:
        """Whether a new job for msg would wait behind another conversation's job."""
        lane = self._lane_for(msg, runner)
        conn = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT state, lane, channel, chat_id FROM queued_jobs "
                "WHERE state IN ('queued', 'running')"
            ).fetchall()
        finally:
            conn.close()
        if any(row["channel"] == msg.channel and row["chat_id"] == msg.chat_id for row in rows):
            return False
        running = [row for row in rows if row["state"] == "running"]
        if not running:
            return False
        busy_lanes = {str(row["lane"] or "default") for row in rows}
        return len(running) >= self._parallel_limit() or lane in busy_lanes

    @property
    def has_running_job(self) -> bool:
        conn = self._get_conn()
        try:
            return bool(conn.execute(
                "SELECT 1 FROM queued_jobs WHERE state = 'running' LIMIT 1"
            ).fetchone())
        finally:
            conn.close()

    def _emit(
        self,
        kind: str,
        job_id: str,
        payload: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        if self._settings is None:
            return
        try:
            from conveyor.core.agent_events import emit_event
            emit_event(self._settings, kind, job_id, payload or {}, session_id=session_id)
        except Exception:
            logger.exception("Could not persist agent event %s for %s", kind, job_id)

    def set_start_callback(self, callback: Callable[[QueuedJob], Awaitable[None]]) -> None:
        self._start_callback = callback

    def configure(self, settings: "Settings", runner: "CodexRunner", *, recover: bool = True) -> None:
        self._settings = settings
        self._runner = runner
        if hasattr(settings, "conveyor_max_pending_jobs"):
            self._max_length = settings.conveyor_max_pending_jobs
        self.recover_and_load(mark_interrupted=recover)

    def _lane_for(self, msg: Any, runner: Any) -> str:
        """Lane of a new job. A conversation only gets its own lane when a
        separate runner can actually be created for it."""
        from conveyor.agents.agent_lanes import lane_for_chat, runner_for_lane
        from conveyor.core.job_lanes import DEFAULT_LANE

        settings = getattr(runner, "settings", None) or self._settings
        lane = lane_for_chat(settings, msg.channel, msg.chat_id)
        if lane != DEFAULT_LANE and getattr(runner_for_lane(runner, lane), "lane", DEFAULT_LANE) != lane:
            return DEFAULT_LANE
        return lane

    async def enqueue(
        self,
        mode: str,
        prompt: str,
        msg: "InboundMessage",
        port: "OutboundPort",
        runner: "CodexRunner",
        original_text: str | None = None,
    ) -> tuple[bool, str, QueuedJob | None]:
        """Add a queue job and persist whether it expects chain continuation."""
        from conveyor.agents import agent_conversations
        from conveyor.agents import agents
        settings = self._settings or getattr(runner, "settings", None)
        session_id = agent_conversations.refinement_id(settings, msg)
        agent = agents.agent_for_chat(settings, msg.channel, msg.chat_id) if agent_conversations.enabled(settings) else None
        conversation = agent_conversations.current(settings, msg.channel, msg.chat_id,
            msg.operator_id, agent["id"]) if agent else None
        conversation_context = {}
        if conversation:
            from conveyor.agents import agent_context
            ctx = agent_context.for_request(settings, msg.channel, msg.chat_id, msg.operator_id)
            conversation_context = dict(vars(ctx), tool_capabilities=sorted(ctx.tool_capabilities))
        # Resolved before the write transaction below: looking up the agent
        # opens the same database and would wait on our own lock.
        lane = self._lane_for(msg, runner)

        async with self._lock:
            conn = self._get_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                # A deployment may be holding the dequeue fence after an idle
                # snapshot. Refuse new work rather than queueing it indefinitely:
                # the startup callbacks do not automatically drain those rows
                # when the fence is released.
                if conn.execute(
                    "SELECT 1 FROM queue_metadata WHERE key = 'deploy_fence' LIMIT 1"
                ).fetchone():
                    conn.rollback()
                    return False, "服务正在升级，暂不接收新任务，请稍后重试。", None
                count = int(conn.execute(
                    "SELECT COUNT(*) FROM queued_jobs WHERE state = 'queued'"
                ).fetchone()[0])
                if count >= self._max_length:
                    conn.rollback()
                    return False, f"队列已满（最多 {self._max_length} 个任务）", None

                active = conn.execute(
                    "SELECT 1 FROM session_worktrees WHERE session_id = ? AND state = 'active' LIMIT 1",
                    (session_id,),
                ).fetchone()
                earlier = conn.execute(
                    "SELECT 1 FROM queued_jobs WHERE session_id = ? AND state IN ('queued','running') LIMIT 1",
                    (session_id,),
                ).fetchone()
                refinement_intent = bool(active or earlier)

                job_id = self._next_id(conn)
                now_str = datetime.now(timezone.utc).isoformat()
                metadata_json = json.dumps({
                    "original_text": original_text or msg.text,
                    "session_id": session_id,
                    "refinement_intent": refinement_intent,
                    "conversation_id": conversation["id"] if conversation else "",
                    "conversation_context": conversation_context,
                })
                conn.execute(
                    """INSERT INTO queued_jobs (
                           id, operator_id, channel, chat_id, mode, prompt, state,
                           created_at, updated_at, position, metadata_json,
                           session_id, refinement_intent, lane
                       ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        job_id, msg.operator_id, msg.channel, msg.chat_id, mode, prompt,
                        now_str, now_str, count + 1, metadata_json,
                        session_id, 1 if refinement_intent else 0, lane,
                    ),
                )
                self._recalculate_positions(conn)
                row = conn.execute("SELECT * FROM queued_jobs WHERE id = ?", (job_id,)).fetchone()
                conn.commit()
                assert row is not None
                queued_job = self._row_to_job(row, msg, port, runner)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

            if hasattr(port, "is_codex"):
                try:
                    port.is_codex = True
                except Exception:
                    pass
            self._memory_references[job_id] = {"msg": msg, "port": port, "runner": runner}
            self._prune_memory_references()
            logger.info(
                "Job %s queued at position %d (channel=%s, operator=%s, refinement=%s)",
                job_id, queued_job.position, msg.channel, msg.operator_id, refinement_intent,
            )
            self._emit("task.created", job_id, {
                "mode": mode,
                "channel": msg.channel,
                "text": original_text or msg.text,
                "refinement_intent": refinement_intent,
            }, session_id=msg.chat_id)
            self._emit("task.queued", job_id, {
                "position": queued_job.position,
                "refinement_intent": refinement_intent,
            }, session_id=msg.chat_id)
            return True, (
                f"⏳ 任务已排队\n"
                f"队列位置: {queued_job.position}/{count + 1}\n"
                f"队列 ID: {job_id}\n"
                f"提示: {queued_job.prompt_preview}"
            ), queued_job

    async def dequeue(self, *, require_idle: bool = False) -> QueuedJob | None:
        try:
            self._reclaim_orphans()
        except Exception:
            logger.warning("Orphaned job check failed", exc_info=True)
        async with self._lock:
            conn = self._get_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    paused = conn.execute(
                        "SELECT value FROM queue_metadata WHERE key = 'paused'"
                    ).fetchone()
                    self._paused = bool(paused and paused[0] == "true")
                    if self._paused or conn.execute(
                        "SELECT 1 FROM queue_metadata WHERE key = 'deploy_fence' LIMIT 1"
                    ).fetchone():
                        conn.rollback()
                        return None
                    if require_idle:
                        row = self._startable_row(conn, self._parallel_limit())
                    else:
                        row = conn.execute(
                            "SELECT * FROM queued_jobs WHERE state = 'queued' "
                            "ORDER BY position ASC, created_at ASC LIMIT 1"
                        ).fetchone()
                    if row is None:
                        conn.rollback()
                        return None
                    job_id = row["id"]
                    now_str = datetime.now(timezone.utc).isoformat()
                    # Record the *claimer* process, not the Codex child PID.
                    # Startup recovery compares this identity to /proc.
                    conn.execute(
                        "UPDATE queued_jobs SET state = 'running', started_at = ?, updated_at = ?, "
                        "position = 0, owner_pid = ?, owner_identity = ? WHERE id = ?",
                        (now_str, now_str, os.getpid(), ownership._process_identity(os.getpid()), job_id),
                    )
                    self._recalculate_positions(conn)
                    updated_row = conn.execute(
                        "SELECT * FROM queued_jobs WHERE id = ?", (job_id,)
                    ).fetchone()
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()

            refs = self._memory_references.get(job_id, {})
            job = self._row_to_job(
                updated_row,
                msg=refs.get("msg"),
                port=refs.get("port"),
                runner=refs.get("runner") or self._runner,
            )
            logger.info("Job %s dequeued (remaining queued count: %d)", job.id, self._get_queued_count())
            self._emit("task.started", job.id, {
                "mode": job.mode,
                "refinement_intent": job.refinement_intent,
            }, session_id=job.chat_id)
            return job

    async def cancel(self, job_id: str) -> tuple[bool, str]:
        async with self._lock:
            conn = self._get_conn()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT * FROM queued_jobs WHERE id = ? AND state = 'queued'", (job_id,)
                    ).fetchone()
                    if row is None:
                        return False, f"未找到队列任务 {job_id}"
                    now_str = datetime.now(timezone.utc).isoformat()
                    # Re-check the state in the UPDATE: the SELECT ran before any
                    # write lock, so another process may have dequeued the job in
                    # between, and a running job must not be marked cancelled.
                    cursor = conn.execute(
                        "UPDATE queued_jobs SET state = 'cancelled', finished_at = ?, updated_at = ?, "
                        "position = 0 WHERE id = ? AND state = 'queued'",
                        (now_str, now_str, job_id),
                    )
                    if cursor.rowcount == 0:
                        return False, f"队列任务 {job_id} 已开始执行，请用 /cancel 停止"
                    self._recalculate_positions(conn)
            finally:
                conn.close()
            self._memory_references.pop(job_id, None)
            logger.info("Job %s cancelled from queue", job_id)
            self._emit("task.cancelled", job_id, {})
            return True, f"已取消队列任务 {job_id}"

    async def clear(self) -> int:
        async with self._lock:
            conn = self._get_conn()
            now_str = datetime.now(timezone.utc).isoformat()
            cancelled_ids: list[str] = []
            try:
                # sqlite3 opens the write transaction at the first UPDATE, so a
                # plain SELECT and the UPDATE can see different rows. Take the
                # write lock first, the same way enqueue and dequeue do.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    queued_ids = [r[0] for r in conn.execute(
                        "SELECT id FROM queued_jobs WHERE state = 'queued'"
                    ).fetchall()]
                    if not queued_ids:
                        conn.rollback()
                        return 0
                    # RETURNING is the rows this statement changed. A job that
                    # left 'queued' is not cancelled and must not get an event.
                    cancelled_ids = [r[0] for r in conn.execute(
                        "UPDATE queued_jobs SET state = 'cancelled', finished_at = ?, updated_at = ?, "
                        "position = 0 WHERE state = 'queued' RETURNING id",
                        (now_str, now_str),
                    ).fetchall()]
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()
            for job_id in cancelled_ids:
                self._memory_references.pop(job_id, None)
                self._emit("task.cancelled", job_id, {})
            logger.info("Queue cleared (%d jobs removed)", len(cancelled_ids))
            return len(cancelled_ids)

    async def pause(self) -> None:
        async with self._lock:
            self._paused = True
            conn = self._get_conn()
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO queue_metadata (key, value) VALUES ('paused', 'true')"
                    )
            finally:
                conn.close()
            logger.info("Queue paused")

    async def resume(self) -> None:
        async with self._lock:
            self._paused = False
            conn = self._get_conn()
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO queue_metadata (key, value) VALUES ('paused', 'false')"
                    )
            finally:
                conn.close()
            logger.info("Queue resumed")

    async def mark_running_failed(self, error_message: str, queue_job_id: str | None = None) -> None:
        conn = self._get_conn()
        now_str = datetime.now(timezone.utc).isoformat()
        redacted_err = redact_text(error_message)
        running_id: str | None = None
        try:
            async with self._lock:
                with conn:
                    if queue_job_id:
                        # With several lanes "the running job" is ambiguous.
                        row = conn.execute(
                            "SELECT id FROM queued_jobs WHERE id = ? AND state = 'running'", (queue_job_id,),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT id FROM queued_jobs WHERE state = 'running' LIMIT 1"
                        ).fetchone()
                    if row:
                        running_id = str(row[0])
                        conn.execute(
                            "UPDATE queued_jobs SET state = ?, finished_at = ?, updated_at = ?, error = ? "
                            "WHERE id = ?",
                            (QueueJobState.FAILED.value, now_str, now_str, redacted_err, running_id),
                        )
                        self._memory_references.pop(running_id, None)
                        logger.info("Marked running job %s as failed (start-failed)", running_id)
        finally:
            conn.close()
        if running_id:
            self._emit("task.failed", running_id, {"error": redacted_err})
        await self._start_next_if_owned()

    async def on_job_completed(
        self,
        job_id: str | None = None,
        *,
        queue_job_id: str | None = None,
        final_state: str | None = None,
        error: str | None = None,
    ) -> None:
        conn = self._get_conn()
        now_str = datetime.now(timezone.utc).isoformat()
        error_msg = error
        state = QueueJobState.FAILED if final_state == "failed" else (
            QueueJobState.CANCELLED if final_state == "cancelled" else QueueJobState.COMPLETED
        )
        current_job = getattr(self._runner, "current_job", None) if self._runner else None
        if queue_job_id and self._runner is not None:
            # The job may have run on another lane's runner.
            from conveyor.core.job_lanes import runner_of_job
            lane_runner = runner_of_job(self._runner, queue_job_id)
            if lane_runner is not None:
                current_job = lane_runner.current_job
        if current_job and (job_id is None or str(getattr(current_job, "id", "")) == job_id):
            current_state = getattr(getattr(current_job, "state", None), "value", "")
            if getattr(current_job, "error", ""):
                error_msg = current_job.error
                state = (
                    QueueJobState.CANCELLED
                    if current_state == "cancelled" or final_state == "cancelled"
                    else QueueJobState.FAILED
                )
            elif current_state == "failed":
                state = QueueJobState.FAILED

        running_id: str | None = None
        if isinstance(error_msg, str):
            error_msg = redact_text(error_msg)
        try:
            with conn:
                # Only the job that actually finished may be closed. Without an
                # id, "any running row" closed another lane's (or another
                # process's) live job and let a second job start beside it.
                row = conn.execute(
                    "SELECT id FROM queued_jobs WHERE id = ? AND state = 'running'",
                    (queue_job_id,),
                ).fetchone() if queue_job_id else None
                if queue_job_id:
                    # Release the handles even when another process already
                    # closed the row.
                    self._memory_references.pop(queue_job_id, None)
                if row:
                    running_id = str(row[0])
                    conn.execute(
                        "UPDATE queued_jobs SET state = ?, finished_at = ?, updated_at = ?, error = ? "
                        "WHERE id = ?",
                        (state.value, now_str, now_str, error_msg, running_id),
                    )
                    self._memory_references.pop(running_id, None)
        finally:
            conn.close()
        if running_id:
            terminal_kind = {
                QueueJobState.FAILED: "task.failed",
                QueueJobState.CANCELLED: "task.cancelled",
            }.get(state, "task.completed")
            self._emit(
                terminal_kind,
                running_id,
                {"error": redact_text(error_msg or "")} if error_msg else {},
            )
        await self._start_next_if_owned()

    async def start_next(self) -> None:
        """Start queued work if a lane is free (e.g. after /queue resume)."""
        await self._start_next_if_owned()

    async def _start_next_if_owned(self) -> None:
        if self._read_paused():
            logger.debug("Queue paused, not starting next job")
            return
        if self._start_callback is None:
            logger.debug("No start callback set; leaving queued jobs unclaimed")
            return
        # One job when the limit is 1; otherwise every lane that just became free.
        for _ in range(self._parallel_limit()):
            next_job = await self.dequeue(require_idle=True)
            if next_job is None:
                return
            logger.info("Starting queued job %s", next_job.id)
            try:
                await self._start_callback(next_job)
            except Exception as exc:
                logger.exception("Failed to start queued job %s", next_job.id)
                self._memory_references.pop(next_job.id, None)
                failed_at = datetime.now(timezone.utc).isoformat()
                conn = self._get_conn()
                try:
                    with conn:
                        conn.execute(
                            "UPDATE queued_jobs SET state = 'failed', finished_at = ?, updated_at = ?, error = ? "
                            "WHERE id = ?",
                            (failed_at, failed_at, redact_text(str(exc)), next_job.id),
                        )
                finally:
                    conn.close()


_job_queue: JobQueue | None = None


def get_job_queue() -> JobQueue:
    global _job_queue
    if _job_queue is None:
        _job_queue = JobQueue()
    return _job_queue


def reset_job_queue() -> None:
    global _job_queue
    _job_queue = None
