"""handlers/job_delivery.py — final result delivery and session recording for Codex jobs."""
from __future__ import annotations

import logging

from channel.types import InboundMessage, OutboundPort, port_defines
from conveyor.core.redaction import redact_text, truncate
from handlers.job_progress import PLACEHOLDER_TEXT

logger = logging.getLogger(__name__)


def _is_cancelled(job) -> bool:
    state = getattr(job, "state", None)
    value = getattr(state, "value", state)
    return (
        str(value or "").lower() == "cancelled"
        or str(getattr(job, "error", "") or "").strip().lower() == "cancelled"
    )


async def deliver_result(
    job,
    msg: InboundMessage,
    port: OutboundPort,
    placeholder_id,
    shown: str,
    last_seen: str,
) -> str:
    """Deliver a finished job's summary, error, or last seen progress; return final_answer."""
    final_answer = ""
    job_id = str(getattr(job, "id", ""))
    is_feishu = msg.channel == "feishu" and hasattr(port, "send_card")
    if _is_cancelled(job):
        final_answer = "已停止。"
        if port_defines(port, "send_notice"):
            await port.send_notice(msg, final_answer)
        else:
            await port.send_new(msg, final_answer)
        return final_answer
    if job.summary:
        summary = job.summary
        final_answer = summary
        # Compare truncated summary against what the port actually accepted (`shown`),
        # so quiet mode and latched compact drops do not suppress the final answer.
        summary_truncated = truncate(summary)
        if port_defines(port, "deliver_final"):
            # Progress lines are status only there, so the answer needs its
            # own delivery even when it matches shown; deliver_final drops a
            # repeat of a final it already stored.
            await port.deliver_final(msg, placeholder_id, summary)
        elif summary_truncated.strip() != shown.strip():
            if is_feishu:
                try:
                    from channel.feishu_cards import job_finished_card
                    await port.send_card(msg, job_finished_card(
                        job_id=job_id,
                        summary=summary,
                    ))
                except Exception:
                    logger.debug("Feishu job_finished_card failed", exc_info=True)
                    await port.send_new(msg, summary)
            else:
                await port.send_new(msg, summary)
    elif job.error:
        err_truncated = truncate(redact_text(job.error), 3500)
        final_answer = f"[error] {err_truncated}"
        if port_defines(port, "deliver_final") or err_truncated.strip() != shown.strip():
            if is_feishu:
                try:
                    from channel.feishu_cards import job_failed_card
                    await port.send_card(msg, job_failed_card(
                        job_id=job_id,
                        error=err_truncated,
                    ))
                except Exception:
                    logger.debug("Feishu job_failed_card failed", exc_info=True)
                    await port.send_new(msg, err_truncated)
            elif port_defines(port, "send_failure"):
                # Ports that can mark a failure (the web console) get it as one, so the
                # page shows an error card from the run's state instead of guessing.
                await port.send_failure(msg, err_truncated)
            else:
                await port.send_new(msg, err_truncated)
    elif last_seen and last_seen != PLACEHOLDER_TEXT:
        final_answer = last_seen
        await port.send_new(msg, last_seen)
    return final_answer


def record_result(
    settings,
    msg: InboundMessage,
    port: OutboundPort,
    job,
    user_text: str,
    final_answer: str,
    queue_job_id: str | None,
) -> None:
    """Persist session turn, optional task turn, chat memory bridge, and terminal event."""
    from handlers.session import append_turn

    skip_transcript = getattr(port, "handles_transcript_directly", False)
    append_turn(
        settings,
        msg,
        user_text,
        final_answer,
        mirror_transcript=not skip_transcript,
    )
    # Task runs (e.g. web 改代码) never stream through the chat transcript path.
    # Let the port record the request and the final answer against this run,
    # so the session shows them after completion and after a reload.
    record_task_turn = getattr(port, "record_task_turn", None)
    if record_task_turn is not None and queue_job_id:
        try:
            record_task_turn(msg, queue_job_id, user_text, final_answer)
        except Exception:
            logger.exception("Could not persist task turn to transcript store")

    cancelled = _is_cancelled(job)
    # Bridge job summary to Flash chat memory so follow-up conversations have full context.
    try:
        from handlers.chat import chat_key, remember
        key = chat_key(msg, settings)
        status_label = "已停止" if cancelled else ("完成" if not job.error else "失败")
        user_turn_text = f"[任务指令] {truncate(user_text, 200)}"
        assistant_turn_text = f"[Codex 任务 {job.id} {status_label}]\n{truncate(final_answer, 800)}"
        remember(
            key,
            user_turn_text,
            assistant_turn_text,
            getattr(settings, "chat_history_turns", 6),
            settings=settings,
        )
    except Exception:
        logger.debug("Failed to bridge job summary to chat memory", exc_info=True)

    if queue_job_id:
        try:
            from conveyor.agents.agent_events import emit_event
            emit_event(
                settings,
                "assistant.completed" if (cancelled or not job.error) else "assistant.failed",
                queue_job_id,
                {"text": final_answer, "runtime_job_id": job.id},
                session_id=msg.chat_id,
            )
        except Exception:
            logger.exception("Could not persist assistant terminal event")
