"""Runner, queue, memory and session command handlers."""
from __future__ import annotations

import re
from datetime import datetime

from .base import _int_arg

# Mirrors runner-side constants; keep near command logic that needs them.
DATE_ARG_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---- Built-in commands ----------------------------------------------------

async def _status(msg, port, runner, _settings, _arg):
    await port.reply(msg, runner.status_text())


async def _last(msg, port, runner, _settings, _arg):
    await port.reply(msg, runner.last_text())


async def _cancel(msg, port, runner, _settings, _arg):
    await port.reply(msg, await runner.cancel())


async def _diff(msg, port, runner, _settings, _arg):
    full_diff = await runner.diff_text()
    # On Feishu, send a structured card (Apply / Discard / Status)
    # as a fresh message, then send the full diff as a follow-up
    # text reply. Telegram still gets the original text-only path.
    if msg.channel == "feishu" and hasattr(port, "send_card"):
        try:
            from channel.feishu_cards import diff_preview_card
            await port.send_card(msg, diff_preview_card(
                job_id=str(getattr(getattr(runner, "current_job", None), "id", "") or ""),
                diff_summary=full_diff,
            ))
        except Exception:
            pass
    await port.reply(msg, full_diff)


async def _discard(msg, port, runner, _settings, _arg):
    await port.reply(msg, await runner.discard_last_job())


async def _apply(msg, port, runner, _settings, _arg):
    await port.reply(msg, await runner.apply_last_job())


async def _jobs(msg, port, runner, _settings, arg):
    limit = _int_arg(arg, default=8, lo=1, hi=30)
    await port.reply(msg, runner.jobs_text(limit))


async def _clean(msg, port, runner, _settings, arg):
    keep = _int_arg(arg, default=20, lo=1, hi=200)
    await port.reply(msg, await runner.clean_old_jobs(keep))


async def _memory(msg, port, runner, _settings, arg):
    """Optional positional args: [date] [category] (any order)."""
    from handlers.memory_v2_commands import handle
    if await handle(msg, port, _settings, arg):
        return
    date_str: str | None = None
    category: str | None = None
    for raw in (arg.split() if arg else []):
        token = raw.strip()
        if not token:
            continue
        if date_str is None and DATE_ARG_PATTERN.match(token):
            date_str = token
            continue
        lowered = token.lower()
        if category is None and lowered in runner.MEMO_CATEGORIES:
            category = lowered
            continue
    if date_str is not None:
        text = runner.read_journal(date_str, category)
        if not text:
            if category:
                await port.reply(msg, f"没找到或为空：Journal {date_str} 的 ## {category} 段不存在。")
            else:
                await port.reply(msg, f"没找到或为空：Journal {date_str} 还没有。")
            return
        header = f"Journal {date_str}"
        if category:
            header += f" · {category}"
        await port.reply(msg, f"{header}\n{text}")
        return
    text = runner.read_memory(category)
    if not text:
        if category:
            await port.reply(msg, f"今天的 MEMORY.md 里没有 ## {category} 段。")
        else:
            await port.reply(msg, "今天的 MEMORY.md 还是空的。直接发「记 xxx」就能写。")
        return
    header = f"MEMORY.md @ {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    if category:
        header += f" · {category}"
    await port.reply(msg, f"{header}\n{text}")


async def _journal(msg, port, runner, _settings, arg):
    first = arg.strip().split()[0] if arg.strip() else "10"
    limit = _int_arg(first, default=10, lo=1, hi=50)
    files = runner.list_journal(limit)
    if not files:
        await port.reply(msg, "JOURNAL/ 还没有条目。首次 12 点刷新后会出现。")
        return
    lines = [f"Journal (most recent {len(files)}):"]
    for path in files:
        size = path.stat().st_size
        lines.append(f"  {path.name}  ({size} bytes)")
    await port.reply(msg, "\n".join(lines))


async def _context(msg, port, _runner, settings, _arg):
    """Show the compact recent session summary for this chat/operator."""
    from conveyor.agents.chat_session import get_recent_turns
    turns = get_recent_turns(settings, msg)
    if not turns:
        await port.reply(msg, "暂无会话记录。")
        return
    lines = [f"最近 {len(turns)} 条对话记录：", ""]
    for t in turns:
        user = t.get("user", "")
        assistant = t.get("assistant", "")
        if user:
            lines.append(f"用户: {user}")
        if assistant:
            lines.append(f"助手: {assistant}")
        lines.append("")
    await port.reply(msg, "\n".join(lines))


async def _forget(msg, port, _runner, settings, _arg):
    """Clear this chat/operator session and chat tier history."""
    from conveyor.agents.chat_session import clear_session
    from handlers.chat import chat_key, reset
    removed = clear_session(settings, msg)
    reset(chat_key(msg, settings), settings=settings)
    await port.reply(msg, "会话记录与对话历史已清除。")


# P3.8: Queue commands

async def _queue_status(msg, port, _runner, _settings, _arg):
    """Show queue status."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    status = await queue.get_queue_status()
    await port.reply(msg, status)


async def _queue_cancel(msg, port, _runner, _settings, arg):
    """Cancel a queued job by ID."""
    if not arg.strip():
        await port.reply(msg, "用法: /queue_cancel <队列ID>")
        return
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    success, message = await queue.cancel(arg.strip())
    await port.reply(msg, message)


async def _queue_clear(msg, port, _runner, _settings, _arg):
    """Cancel all queued jobs directly."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    count = queue.queue_length
    if count == 0:
        await port.reply(msg, "队列为空，无需清空。")
        return
    # For now, clear directly (WRITE operation)
    cleared = await queue.clear()
    await port.reply(msg, f"已取消所有排队中的任务 ({cleared} 个)")


async def _queue_pause(msg, port, _runner, _settings, _arg):
    """Pause automatic dequeue."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    await queue.pause()
    await port.reply(msg, "队列已暂停，新任务仍可入队但不会自动执行。")


async def _queue_resume(msg, port, _runner, _settings, _arg):
    """Resume automatic dequeue."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    await queue.resume()
    await port.reply(msg, "队列已恢复，将自动执行下一个任务。")
    # Start the next job if a lane is free. Never on_job_completed() here: with
    # no ids it marks whichever job is running as completed.
    await queue.start_next()
