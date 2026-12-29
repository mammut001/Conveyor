"""handlers/jobs.py — start a Codex job, route progress + final reply.

Behavior:
- Sends a "⏳ 收到, 处理中..." placeholder via port.reply.
- Calls runner.start(mode, prompt, on_progress).
- For each progress event, port.edit_progress; if the adapter latches
  (returns False), port.send_new takes over with a mode-aware cap so
  Feishu (which cannot edit_progress yet) does not spam a fresh
  bubble per intermediate event.
- On completion, port.send_new with job.summary (or error).

This is the same flow as bot.py::_start_job and feishu_bot.py's
_start_job; both delegate here.

Progress verbosity is controlled by
``Settings.conveyor_progress_mode``:
- ``verbose``: every Codex event reaches the chat (debug-friendly).
- ``compact`` (default): agent prose is suppressed; tool indicators,
  the thinking indicator, and tool pulses still reach the chat.
  When the channel cannot edit_progress, at most one fallback
  "仍在处理..." message is sent per job.
- ``quiet``: no intermediate progress at all; only the initial
  placeholder and the final summary reach the chat.

The mode is also enforced inside ``runner/streaming.py`` so a direct
``runner.start`` call (e.g. from a future tool harness) honors the
same policy. The defense in ``progress()`` here is the second
layer, applied to whatever survives the streaming filter.

P3.8: Adds job queue integration. If a Codex job is running, new
jobs are queued instead of rejected. Actual Codex execution remains
single-concurrency.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from typing import TYPE_CHECKING

from channel.types import InboundMessage, OutboundPort, port_defines
from conveyor.core.redaction import truncate, redact_text
from handlers.job_delivery import deliver_result, record_result
from handlers.job_progress import (
    COMPACT_FALLBACK_TEXT,
    PLACEHOLDER_TEXT,
    JobProgress,
    _is_prose_progress_text,
    _normalize_mode,
)
from runner import CodexRunner, JobMode, JobState

if TYPE_CHECKING:
    from handlers.job_queue import QueuedJob

logger = logging.getLogger(__name__)


# Hourly rate limiting tracking
JOB_SUBMISSION_TIMESTAMPS: dict[str, list[float]] = defaultdict(list)


def check_rate_limit(operator_id: str, max_per_hour: int) -> bool:
    """Return True if rate limit is exceeded, False otherwise."""
    now = time.time()
    one_hour_ago = now - 3600
    timestamps = JOB_SUBMISSION_TIMESTAMPS[operator_id]
    
    # Filter out timestamps older than 1 hour
    active_timestamps = [t for t in timestamps if t > one_hour_ago]
    JOB_SUBMISSION_TIMESTAMPS[operator_id] = active_timestamps
    
    if len(active_timestamps) >= max_per_hour:
        return True
    return False


def record_job_submission(operator_id: str) -> None:
    JOB_SUBMISSION_TIMESTAMPS[operator_id].append(time.time())


async def handle_codex_job(
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    mode: JobMode = JobMode.RUN,
    prompt: str | None = None,
    *,
    wait: bool | None = None,
) -> None:
    if wait is None:
        wait = getattr(port, "wait_for_job", True)
    await submit_codex_job(msg, port, runner, mode=mode, prompt=prompt, wait=wait)


async def submit_codex_job(
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    mode: JobMode = JobMode.RUN,
    prompt: str | None = None,
    *,
    wait: bool = False,
) -> tuple[bool, str, "QueuedJob | None"]:
    """Submit a job through the shared persistent queue.

    Browser requests return immediately after enqueue (``wait=False``), while
    existing chat adapters retain their wait-for-final-response behavior.
    """
    from conveyor.agents import agent_context
    if agent_context.enabled(runner.settings):
        try:
            agent_context.for_request(runner.settings, msg.channel, msg.chat_id,
                                      msg.operator_id)
        except agent_context.AgentContextDenied:
            await port.reply(msg, "agent identity denied")
            return False, "agent identity denied", None
    body = (prompt if prompt is not None else msg.text).strip()
    if not body:
        await port.reply(msg, "Usage: /run <prompt>")
        return False, "empty prompt", None

    operator_id = msg.operator_id or "unknown"
    if check_rate_limit(operator_id, runner.settings.conveyor_max_jobs_per_hour):
        await port.reply(msg, "提交失败：已达到每小时最大任务数限制")
        return False, "rate limit", None

    # P3.8: Check if a job is already running and queue if needed
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()

    # Check queue limit before attempting to enqueue
    if queue.queue_length >= runner.settings.conveyor_max_pending_jobs:
        await port.reply(msg, f"无法排队：队列已满（最多 {runner.settings.conveyor_max_pending_jobs} 个任务）")
        return False, "queue full", None

    record_job_submission(operator_id)
    success, queue_msg, queued_job = await queue.enqueue(
        mode=mode.value,
        prompt=body,
        msg=msg,
        port=port,
        runner=runner,
        original_text=msg.text,
    )
    if not success:
        await port.reply(msg, f"无法排队：{queue_msg}")
        return False, queue_msg, None

    if hasattr(port, "on_job_submitted"):
        port.on_job_submitted(queued_job)

    # SQLite is authoritative because Telegram, Feishu and Web can be
    # separate processes sharing one queue.
    if queue.has_running_job and not queue.can_start(queued_job.id):
        # Its lane is busy (or the parallel limit is reached): it stays queued.
        await _note_queued(port, msg, queue_msg)
        return True, queue_msg, queued_job

    # No job running, execute immediately
    dequeued_job = await queue.dequeue(require_idle=True)
    if dequeued_job and dequeued_job.id != queued_job.id:
        # An older job was first in line (enqueued by another process, or left
        # queued across a restart). Start it with its own chat and port, never
        # this submitter's; the new job waits its turn.
        await _start_queued_job_callback(dequeued_job)
        await _note_queued(port, msg, queue_msg)
        return True, queue_msg, queued_job
    if dequeued_job:
        execute_msg = dequeued_job._msg or msg
        execute_port = dequeued_job._port or port
        execute_mode = JobMode.FIX if dequeued_job.mode == "fix" else JobMode.RUN
        execution = _execute_codex_job(
            execute_msg, execute_port, runner, execute_mode,
            dequeued_job.prompt, queue_job_id=dequeued_job.id,
            **({"conversation_id": dequeued_job.conversation_id,
                "conversation_context": dequeued_job.conversation_context}
               if getattr(dequeued_job, "conversation_id", "") else {}),
        )
        task = _run_in_background(execution)
        if wait:
            # A cancelled waiter (web turn timeout, client gone) must not cancel
            # the job's own result delivery: the runner job keeps going either
            # way, and its answer still has to reach the chat history.
            await asyncio.shield(task)
    return True, queue_msg, queued_job


async def _note_queued(port: OutboundPort, msg: InboundMessage, text: str) -> None:
    """Tell the user the job is queued without treating that as the final reply."""
    if port_defines(port, "note_queued"):
        await port.note_queued(msg, text)
    else:
        await port.reply(msg, text)


# The event loop only keeps weak references to tasks; a job started in the
# background must be held until it finishes or it can be collected mid-run.
_BACKGROUND_JOBS: set = set()


def _run_in_background(coro) -> "asyncio.Task":
    task = asyncio.create_task(coro)
    _BACKGROUND_JOBS.add(task)
    task.add_done_callback(_BACKGROUND_JOBS.discard)
    return task


from conveyor.agents.agent_conversations import scoped_job


def _bind_job(queue_job_id: str | None, job, runner: CodexRunner) -> None:
    if not queue_job_id:
        return
    job.external_id = queue_job_id
    from handlers.job_queue import get_job_queue
    get_job_queue().bind_runtime_job(queue_job_id, job)
    # After bind_runtime_job: it rewrites the whole metadata_json, which
    # would drop the owner written before it.
    try:
        from conveyor.core.runtime_control import bind_live_job
        bind_live_job(runner.settings, queue_job_id, runner)
    except Exception:
        logger.debug("Could not bind execution owner for %s", queue_job_id, exc_info=True)


async def _wait_with_quota_retry(
    job,
    runner: CodexRunner,
    mode: JobMode,
    effective_body: str,
    progress: JobProgress,
    start_options: dict,
    msg: InboundMessage,
    port: OutboundPort,
    queue_job_id: str | None,
):
    """Wait for ``job`` to leave RUNNING; retry once on the next worker on quota failure."""
    retried_quota = False
    while True:
        while job.state == JobState.RUNNING:
            await _sleep(0.3)

        from runner.pooled import PooledRunner
        if not (
            isinstance(runner, PooledRunner)
            and getattr(runner.settings, "workers_enabled", False)
            and getattr(job, "state", None) in (JobState.FAILED, "failed")
        ):
            break
        quota_failure = await runner.handle_job_failure(job)
        if not quota_failure or retried_quota:
            break
        if await runner.has_job_changes(job):
            break
        next_worker = await runner.peek_next_worker()
        if not next_worker:
            break

        retried_quota = True
        next_label = next_worker.get("label") or next_worker.get("id") or "执行者"
        retry_notice = f"当前执行者额度用完，已换用 {next_label} 重试"
        if port_defines(port, "note_queued"):
            # A notice, not the reply: the retried job's answer still lands.
            await port.note_queued(msg, retry_notice)
        elif hasattr(port, "send_new"):
            await port.send_new(msg, retry_notice)
        elif hasattr(port, "reply"):
            await port.reply(msg, retry_notice)

        try:
            job = await runner.start(mode, effective_body, progress, **start_options)
            _bind_job(queue_job_id, job, runner)
        except Exception as retry_start_exc:
            logger.warning("Retry start failed: %s", retry_start_exc)
            break
    return job


def _record_job_error(
    port: OutboundPort,
    msg: InboundMessage,
    queue_job_id: str | None,
    body: str,
    text: str,
) -> None:
    record_task_turn = getattr(port, "record_task_turn", None)
    if record_task_turn is not None and queue_job_id:
        try:
            record_task_turn(msg, queue_job_id, body, text)
        except Exception:
            logger.exception("Could not persist task error to transcript store")


@scoped_job
async def _execute_codex_job(
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    mode: JobMode,
    body: str,
    *,
    queue_job_id: str | None = None,
) -> None:
    """Execute a Codex job directly (not through queue)."""
    if queue_job_id and getattr(port, "record_task_turn", None) is not None:
        defer = getattr(port, "defer_to_task_turn", None)
        if defer is not None:
            defer()
    from conveyor.agents import agent_context
    if agent_context.enabled(runner.settings):
        try:
            agent_context.for_request(runner.settings, msg.channel, msg.chat_id,
                                      msg.operator_id)
        except agent_context.AgentContextDenied:
            # A queued Agent may have been archived since submission.
            # Stop before context injection, tools or workspace access.
            if queue_job_id:
                from handlers.job_queue import get_job_queue
                await get_job_queue().mark_running_failed(
                    "agent identity denied", queue_job_id)
            await port.reply(msg, "agent identity denied")
            _record_job_error(port, msg, queue_job_id, body, "agent identity denied")
            return
    # Each lane has its own runner, so jobs of different agents can overlap
    # and "the current job" means this conversation's.
    from conveyor.agents.agent_lanes import runner_for_chat
    runner = runner_for_chat(runner, getattr(runner, "settings", None), msg.channel, msg.chat_id)
    from conveyor.agents.chat_session import build_context_prompt
    from conveyor.agents.agents import instructions_for_chat, profile_block, workspace_for_chat
    ctx_prompt = (
        profile_block(*instructions_for_chat(runner.settings, msg.channel, msg.chat_id))
        + build_context_prompt(runner.settings, msg)
    )
    progress_mode = _normalize_mode(getattr(runner.settings, "conveyor_progress_mode", "compact"))

    if queue_job_id:
        try:
            from conveyor.core.agent_events import emit_event
            emit_event(
                runner.settings, "assistant.started", queue_job_id, {},
                session_id=msg.chat_id,
            )
        except Exception:
            logger.exception("Could not persist assistant.started")

    placeholder_id = await port.reply(msg, PLACEHOLDER_TEXT)
    progress = JobProgress(msg, port, runner.settings, progress_mode, queue_job_id, placeholder_id)
    effective_body = (ctx_prompt + body) if ctx_prompt else body
    agent_workspace = workspace_for_chat(runner.settings, msg.channel, msg.chat_id)
    start_options = {"workspace_root": agent_workspace} if agent_workspace is not None else {}
    try:
        job = await runner.start(mode, effective_body, progress, **start_options)
    except Exception as exc:
        from handlers.job_queue import get_job_queue
        await get_job_queue().mark_running_failed(str(exc), queue_job_id)
        redacted_exc = redact_text(str(exc))
        err_text = f"现在不能开始：{truncate(redacted_exc, 1200)}"
        if msg.channel == "feishu" and hasattr(port, "send_card"):
            try:
                from channel.feishu_cards import job_failed_card
                await port.send_card(msg, job_failed_card(
                    job_id="(start-failed)",
                    error=err_text,
                ))
                return
            except Exception:
                pass
        await port.reply(msg, err_text)
        _record_job_error(port, msg, queue_job_id, body, err_text)
        return

    _bind_job(queue_job_id, job, runner)

    if msg.channel == "feishu" and hasattr(port, "send_card"):
        try:
            from channel.feishu_cards import job_started_card
            worktree = getattr(getattr(job, "worktree", None), "path", None) \
                or getattr(job, "worktree_path", None)
            await port.send_card(msg, job_started_card(
                job_id=str(getattr(job, "id", "")),
                prompt=body,
                worktree=str(worktree) if worktree else None,
            ))
        except Exception:
            logger.debug("Feishu job_started_card failed", exc_info=True)

    job = await _wait_with_quota_retry(
        job, runner, mode, effective_body, progress, start_options,
        msg, port, queue_job_id,
    )
    final_answer = await deliver_result(
        job, msg, port, placeholder_id, progress.shown, progress.last_seen,
    )
    record_result(runner.settings, msg, port, job, body, final_answer, queue_job_id)

    from handlers.job_queue import get_job_queue
    await get_job_queue().on_job_completed(
        job.id,
        queue_job_id=queue_job_id,
        final_state=getattr(job.state, "value", str(job.state)),
        error=job.error or None,
    )


async def _sleep(seconds: float) -> None:
    import asyncio
    await asyncio.sleep(seconds)


class RecoveredOutboundPort:
    """OutboundPort that sends messages back to the operator for recovered jobs after a process restart."""
    def __init__(self, channel: str, chat_id: str, settings: "Settings") -> None:
        self.channel = channel
        self.chat_id = chat_id
        self.settings = settings

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        return await self.send_new(msg, text)

    async def _send_feishu_http(self, text: str | None = None, card: dict | None = None) -> str | None:
        """Send without the live channel: the Feishu bot runs in another process."""
        app_id = getattr(self.settings, "lark_app_id", "")
        app_secret = getattr(self.settings, "lark_app_secret", "")
        from conveyor.core import feishu_text_api
        loop = asyncio.get_running_loop()
        if card is not None:
            return await loop.run_in_executor(
                None, feishu_text_api.send_card, app_id, app_secret, self.chat_id, card,
            )
        sent = await loop.run_in_executor(
            None, feishu_text_api.send_text, app_id, app_secret, self.chat_id, text or "",
        )
        return "recovered-msg-id" if sent else None

    def _feishu_http_configured(self) -> bool:
        return bool(getattr(self.settings, "lark_app_id", "") and getattr(self.settings, "lark_app_secret", ""))

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        if self.channel == "telegram":
            from scripts.telegram_api import send_message
            import asyncio
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, send_message, self.settings, text, int(self.chat_id))
                return "recovered-msg-id"
            except Exception:
                logger.exception("Failed to send recovered telegram message")
                return None
        elif self.channel == "feishu":
            try:
                from channel.feishu_live import get_channel
                feishu_channel = get_channel()
                if feishu_channel:
                    from channel.feishu import FeishuOutbound
                    port = FeishuOutbound(feishu_channel)
                    return await port.send_new(msg, text)
                if self._feishu_http_configured():
                    return await self._send_feishu_http(text=text)
                logger.warning("Feishu channel not initialized, cannot send recovered feishu message")
            except Exception:
                logger.exception("Failed to send recovered feishu message")
        return None

    async def edit_progress(self, msg: InboundMessage, placeholder_id: Any, text: str) -> bool:
        return False

    async def send_card(self, msg: InboundMessage, card: dict, *, reply_to: str | None = None) -> str | None:
        if self.channel == "feishu":
            try:
                from channel.feishu_live import get_channel
                feishu_channel = get_channel()
                if feishu_channel:
                    from channel.feishu import FeishuOutbound
                    port = FeishuOutbound(feishu_channel)
                    return await port.send_card(msg, card, reply_to=reply_to)
                if self._feishu_http_configured():
                    message_id = await self._send_feishu_http(card=card)
                    if message_id:
                        return message_id
            except Exception:
                logger.exception("Failed to send recovered feishu card")
        from channel.feishu_cards import flatten_card_to_text
        text = flatten_card_to_text(card)
        return await self.send_new(msg, text)


async def _start_queued_job_callback(queued_job: QueuedJob) -> None:
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    runner = queued_job._runner or queue._runner
    settings = runner.settings if runner else queue._settings
    
    if runner is None or settings is None:
        logger.error("Runner or settings not configured in queue, cannot start queued job %s", queued_job.id)
        return
        
    msg = queued_job._msg
    if msg is None:
        from channel.types import InboundMessage
        msg = InboundMessage(
            channel=queued_job.channel,
            operator_id=queued_job.operator_id,
            chat_id=queued_job.chat_id,
            message_id=None,
            text=queued_job.prompt,
        )
        
    port = queued_job._port
    if port is None:
        port = RecoveredOutboundPort(queued_job.channel, queued_job.chat_id, settings)
        
    mode = JobMode.FIX if queued_job.mode == "fix" else JobMode.RUN
    
    _run_in_background(_execute_codex_job(
        msg, port, runner, mode, queued_job.prompt, queue_job_id=queued_job.id,
        **({"conversation_id": queued_job.conversation_id,
            "conversation_context": queued_job.conversation_context}
           if getattr(queued_job, "conversation_id", "") else {}),
    ))

from handlers.job_queue import get_job_queue
get_job_queue().set_start_callback(_start_queued_job_callback)
