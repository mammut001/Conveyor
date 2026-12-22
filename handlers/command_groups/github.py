"""GitHub command handlers."""
from __future__ import annotations

# GitHub commands (P3.6)

async def _github_status(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "github.status"))


async def _github_issues(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    query = arg.strip() if arg.strip() else "open"
    await port.reply(msg, await run_tool(settings, "github.issues", query))


async def _github_issue(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /github_issue <number>")
        return
    await port.reply(msg, await run_tool(settings, "github.issue", arg.strip()))


async def _github_prs(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    state = arg.strip() if arg.strip() else "open"
    await port.reply(msg, await run_tool(settings, "github.prs", state))


async def _github_pr(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /github_pr <number>")
        return
    await port.reply(msg, await run_tool(settings, "github.pr", arg.strip()))


async def _github_ci(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "github.ci", arg.strip()))


async def _github_create_issue(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /github_create_issue <标题> | <正文>")
        return
    await _invoke_tool(msg, port, settings, "github.create_issue", arg)


async def _github_comment(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /github_comment <number> | <正文>")
        return
    await _invoke_tool(msg, port, settings, "github.comment", arg)
