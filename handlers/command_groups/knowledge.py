"""File search, knowledge base, web and research command handlers."""
from __future__ import annotations

# File Search / Knowledge Base (P4.2)

async def _files_roots(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "files.list_roots"))


async def _files_search(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /files_search <查询词>")
        return
    await port.reply(msg, await run_tool(settings, "files.search", arg, operator_id=msg.operator_id,
                                      channel=msg.channel, chat_id=msg.chat_id))


async def _files_read(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /files_read <文件路径>")
        return
    await port.reply(msg, await run_tool(settings, "files.read", arg))


async def _kb_index(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "kb.index", "")


async def _kb_status(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "kb.status"))


async def _kb_search(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /kb_search <查询词>")
        return
    await port.reply(msg, await run_tool(settings, "kb.search", arg))


async def _project_docs(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    if not arg.strip():
        await port.reply(msg, "用法: /project_docs <查询词>")
        return
    await handle_hybrid_project(msg, port, runner, settings, "kb.collect_facts", arg)


async def _kb_collect_facts(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_hybrid_project
    if not arg.strip():
        await port.reply(msg, "用法: /kb_collect_facts <查询词>")
        return
    await handle_hybrid_project(msg, port, runner, settings, "kb.collect_facts", arg)


# Web Fetch / Search / Research (P4.1)

async def _web_fetch(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /web_fetch <url>")
        return
    await _invoke_tool(msg, port, settings, "web.fetch", arg)


async def _web_text(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /web_text <url>")
        return
    await _invoke_tool(msg, port, settings, "web.text", arg)


async def _web_headers(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /web_headers <url>")
        return
    await _invoke_tool(msg, port, settings, "web.headers", arg)


async def _web_search(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /web_search <查询词>")
        return
    await _invoke_tool(msg, port, settings, "web.search", arg)


async def _research(msg, port, runner, settings, arg):
    from handlers.tools.runner import run_tool, handle_hybrid_project
    if not arg.strip():
        await port.reply(msg, "用法: /research <问题>")
        return
    # Use hybrid synthesis for research
    await handle_hybrid_project(msg, port, runner, settings, "research.run", arg)


async def _project_research(msg, port, runner, settings, arg):
    from handlers.tools.runner import run_tool, handle_hybrid_project
    if not arg.strip():
        await port.reply(msg, "用法: /project_research [项目ID] <问题>")
        return
    # Use hybrid synthesis for project research
    await handle_hybrid_project(msg, port, runner, settings, "research.project", arg)
