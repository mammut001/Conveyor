"""Project, setup and import/export command handlers."""
from __future__ import annotations

# Project commands (P3.9)

async def _projects(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "projects.list"))


async def _project_add(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, (
            "用法: /project_add <名称> | <类型> | <描述> | [github_repo] | [关键词]\n\n"
            "示例:\n"
            "  /project_add My App | mobile_app | iOS 待办应用 | user/repo | todo,productivity\n"
            "  /project_add 研究课题 | research | AI 对 NLP 的影响\n\n"
            "支持的类型: generic, mobile_app, web_app, bot, library, research, course, business"
        ))
        return
    await _invoke_tool(msg, port, settings, "projects.add", arg)


async def _project_use(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /project_use <id>")
        return
    await _invoke_tool(msg, port, settings, "projects.use", arg)


async def _project_show(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "projects.show", arg))


async def _project_remove(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /project_remove <id>")
        return
    await _invoke_tool(msg, port, settings, "projects.remove", arg)


async def _project_progress(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "project.progress", arg)


async def _project_status(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    await handle_hybrid_project(msg, port, runner, settings, "project.status", arg)


async def _project_health(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    await handle_hybrid_project(msg, port, runner, settings, "project.health", arg)


async def _project_roadmap(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    await handle_hybrid_project(msg, port, runner, settings, "project.roadmap", arg)


async def _project_next(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    await handle_hybrid_project(msg, port, runner, settings, "project.next", arg)


async def _project_release_checklist(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    await handle_hybrid_project(msg, port, runner, settings, "project.release_checklist", arg)


async def _project_brief(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    await handle_hybrid_project(msg, port, runner, settings, "project.brief", arg)


# Setup commands (P3.10)

async def _setup(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "setup.status"))


async def _setup_status(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "setup.status"))


async def _setup_check(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "setup.check"))


async def _setup_project(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "setup.project"))


async def _setup_gmail(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "setup.gmail"))


async def _setup_google(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "setup.google"))


async def _setup_github(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "setup.github"))


# Project Import/Export (P3.11)

async def _project_export(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "project.export", arg))


async def _project_export_all(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "project.export_all"))


async def _project_import(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /project_import <JSON>")
        return
    await _invoke_tool(msg, port, settings, "project.import", arg)


async def _project_template(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "project.template", arg))
