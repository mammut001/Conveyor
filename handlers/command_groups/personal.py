"""Notes, reminders, topic watches and teammate command handlers."""
from __future__ import annotations

import asyncio


async def _note(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "notes.add", arg)


async def _notes(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    query = (arg or "").strip()
    if not query:
        await _invoke_tool(msg, port, settings, "notes.list_recent", "")
        return
    await _invoke_tool(msg, port, settings, "notes.search", query)


async def _remind(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "reminders.create", arg)


async def _reminders(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "reminders.list", arg)


async def _watch(msg, port, _runner, settings, arg):
    """Subscribe to proactive updates for a topic."""
    from personal_tools.topic_watch import watch_topic
    arg = (arg or "").strip()
    if not arg:
        await port.reply(msg, "用法：/watch <话题> [小时数]（例如：/watch AI Agent 进展 4h）")
        return
    parts = arg.rsplit(None, 1)
    topic = arg
    hours = 6.0
    if len(parts) == 2:
        try:
            h_str = parts[1].rstrip("hH小时")
            hours = float(h_str)
            topic = parts[0]
        except ValueError:
            pass
    res = watch_topic(settings, msg.operator_id, msg.channel, msg.chat_id, topic, hours)
    await port.reply(msg, res.text)


async def _watches(msg, port, _runner, settings, _arg):
    """List all active topic watches for this operator."""
    from personal_tools.topic_watch import list_watches
    res = list_watches(settings, msg.operator_id)
    await port.reply(msg, res.text)


async def _unwatch(msg, port, _runner, settings, arg):
    """Cancel a topic subscription."""
    from personal_tools.topic_watch import unwatch_topic
    arg = (arg or "").strip().lstrip("#")
    try:
        watch_id = int(arg)
    except ValueError:
        await port.reply(msg, "用法：/unwatch <id>。发 /watches 查看当前关注列表。")
        return
    res = unwatch_topic(settings, msg.operator_id, watch_id)
    await port.reply(msg, res.text)


async def _teammate(msg, port, _runner, settings, arg):
    """Inspect or configure the Always-On Teammate sentry."""
    from personal_tools.sentry import run_teammate_command
    res = await asyncio.to_thread(run_teammate_command, settings, arg or "")
    await port.reply(msg, res)


async def _pulse(msg, port, _runner, settings, arg):
    """Generate teammate daily morning or evening pulse."""
    from personal_tools.sentry import teammate_daily_pulse
    res = await asyncio.to_thread(
        teammate_daily_pulse,
        settings,
        mode=(arg or "auto").strip().lower(),
        operator_id=msg.operator_id,
    )
    await port.reply(msg, res)
