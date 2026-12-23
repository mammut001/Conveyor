"""Briefing, planner and scheduler command handlers."""
from __future__ import annotations

# Daily Briefing commands (P3.5)

async def _brief_today(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "briefing.today"))


async def _brief_tomorrow(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "briefing.tomorrow"))


async def _brief_settings(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "briefing.status"))


async def _brief_enable(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    local_time = arg.strip() if arg.strip() else "09:00"
    await _invoke_tool(msg, port, settings, "briefing.enable", local_time)


async def _brief_disable(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "briefing.disable", "")


async def _brief_probe(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "briefing.probe"))


# Planner commands (P3.7)

async def _plan_today(msg, port, runner, settings, _arg):
    from handlers.tools.runner import handle_hybrid
    from handlers.intent import RouteResult
    from personal_tools.planner import DAILY_PRIORITY, build_planner_prompt
    route = RouteResult(kind="hybrid", tool_items=DAILY_PRIORITY.tool_items, question="今日优先级分析")
    await handle_hybrid(msg, port, runner, settings, route)


async def _plan_dev(msg, port, runner, settings, _arg):
    from handlers.tools.runner import handle_hybrid
    from handlers.intent import RouteResult
    from personal_tools.planner import DEV_PLAN
    route = RouteResult(kind="hybrid", tool_items=DEV_PLAN.tool_items, question="开发计划")
    await handle_hybrid(msg, port, runner, settings, route)


async def _plan_health(msg, port, runner, settings, _arg):
    from handlers.tools.runner import handle_hybrid
    from handlers.intent import RouteResult
    from personal_tools.planner import PROJECT_HEALTH
    route = RouteResult(kind="hybrid", tool_items=PROJECT_HEALTH.tool_items, question="项目健康检查")
    await handle_hybrid(msg, port, runner, settings, route)


async def _plan_triage(msg, port, runner, settings, _arg):
    from handlers.tools.runner import handle_hybrid
    from handlers.intent import RouteResult
    from personal_tools.planner import INBOX_TRIAGE
    route = RouteResult(kind="hybrid", tool_items=INBOX_TRIAGE.tool_items, question="邮件分类整理")
    await handle_hybrid(msg, port, runner, settings, route)


async def _plan_schedule(msg, port, runner, settings, _arg):
    from handlers.tools.runner import handle_hybrid
    from handlers.intent import RouteResult
    from personal_tools.planner import SCHEDULE_REVIEW
    route = RouteResult(kind="hybrid", tool_items=SCHEDULE_REVIEW.tool_items, question="日程审查")
    await handle_hybrid(msg, port, runner, settings, route)


async def _planners(msg, port, _runner, _settings, _arg):
    from personal_tools.planner import planner_status
    result = planner_status()
    await port.reply(msg, result.text)


async def _scheduler_status(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "scheduler_status"))


async def _scheduler_probe(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "scheduler_probe"))


async def _scheduler_probe_live(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "scheduler_probe_live", "")
