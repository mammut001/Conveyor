"""personal_tools/registry.py — personal tool registry and execution."""
from __future__ import annotations

import asyncio

from conveyor.agents import agent_memory
from conveyor.automation import overnight_chat
from conveyor.core.config import Settings
from conveyor.core.danger_level import DangerLevel
from personal_tools import (
    briefing, browser_interact, browser_login, browser_read, browser_submit, calendar_google, contacts_google,
    email_smtp, file_search, github_tools, gmail_imap, google_oauth, hooks, kb, long_term_memory,
    memory_session_search, notes, planner, project_io, project_progress, projects, queue_tools, reminders,
    research, routines, sentry, setup, skills, web_fetch, web_search,
)
from personal_tools.base import PersonalExecutor, PersonalTool, ToolResult

PERSONAL_TOOL_REGISTRY: dict[str, PersonalTool] = {}
_PERSONAL_EXECUTORS: dict[str, PersonalExecutor] = {}
_BLOCKING_TOOLS: set[str] = set()

# In the order in which the chat model sees them. A module of this folder lists its own tools;
# those whose code lives in another package are written out here.
_TOOLS: tuple[PersonalTool, ...] = (
    *notes.TOOLS,
    *reminders.TOOLS,
    *gmail_imap.TOOLS,
    *email_smtp.TOOLS,
    *google_oauth.TOOLS,
    *calendar_google.TOOLS,
    *contacts_google.TOOLS,
    *briefing.TOOLS,
    *github_tools.TOOLS,
    *planner.TOOLS,
    *project_progress.TOOLS,
    PersonalTool("nightly.start", "启动有时限的预览夜间任务", DangerLevel.WRITE_SAFE, overnight_chat.start),
    PersonalTool("nightly.status", "查看夜间任务", DangerLevel.READ, overnight_chat.status),
    PersonalTool("nightly.cancel", "停止夜间任务", DangerLevel.WRITE_SAFE, overnight_chat.cancel),
    *projects.TOOLS,
    *setup.TOOLS,
    *project_io.TOOLS,
    # The external browser, on purpose separate from the older curl fetch tools below.
    *browser_read.TOOLS,
    *browser_interact.TOOLS,
    *browser_submit.TOOLS,
    *browser_login.TOOLS,
    *web_fetch.TOOLS,
    *web_search.TOOLS,
    *research.TOOLS,
    *file_search.TOOLS,
    *kb.TOOLS,
    *queue_tools.TOOLS,
    *routines.TOOLS,
    *hooks.TOOLS,
    # Long-term memory and skills have switches of their own: see is_exposed in handlers/chat_tool_policy.py.
    *long_term_memory.TOOLS,
    # WRITE_SAFE, and the chat tool loop runs it without approval: notes are only ever
    # injected as untrusted data, and the owner can edit them.
    PersonalTool(
        "memory.note",
        "代理自己的简短笔记：环境与主人项目（JSON {action: add|replace|remove, text, id?}；不存密钥）",
        DangerLevel.WRITE_SAFE,
        agent_memory.memory_note,
    ),
    *memory_session_search.TOOLS,
    *skills.TOOLS,
    *sentry.TOOLS,
)


def register_personal_tools() -> None:
    if PERSONAL_TOOL_REGISTRY:
        return
    for tool in _TOOLS:
        PERSONAL_TOOL_REGISTRY[tool.name] = tool
        _PERSONAL_EXECUTORS[tool.name] = tool.executor
        if tool.blocking:
            _BLOCKING_TOOLS.add(tool.name)


def get_personal_tool(name: str) -> PersonalTool | None:
    register_personal_tools()
    if name == "browser.login" and not browser_login.enabled():
        return None
    return PERSONAL_TOOL_REGISTRY.get(name)


def requires_personal_confirmation(name: str) -> bool:
    spec = get_personal_tool(name)
    if spec is None:
        return False
    return spec.danger in (DangerLevel.WRITE, DangerLevel.DESTRUCTIVE)


def _consume_task_exception(task: asyncio.Task[ToolResult]) -> None:
    if not task.cancelled():
        task.exception()


async def _await_and_audit(
    task: asyncio.Task[ToolResult],
    settings: Settings,
    spec: PersonalTool,
    tool_name: str,
    arg: str,
    *,
    operator_id: str,
    channel: str,
    chat_id: str,
) -> None:
    # A write already started in the worker thread cannot be stopped mid-call,
    # so wait for it and record the outcome before letting cancellation exit.
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if task.cancelled():
        return
    from conveyor.core.tool_audit import audit_tool_event

    exc = task.exception()
    if exc is not None:
        audit_tool_event(
            settings,
            operator_id=operator_id,
            chat_id=chat_id,
            channel=channel,
            tool_name=tool_name,
            arg=arg,
            danger=spec.danger.value,
            action="executed",
            error_preview=str(exc),
        )
        return
    audit_tool_event(
        settings,
        operator_id=operator_id,
        chat_id=chat_id,
        channel=channel,
        tool_name=tool_name,
        arg=arg,
        danger=spec.danger.value,
        action="executed",
        result_preview=task.result().text,
    )


async def execute_personal_tool(
    settings: Settings,
    tool_name: str,
    arg: str,
    *,
    operator_id: str,
    channel: str = "",
    chat_id: str = "",
) -> str:
    from conveyor.core.action_result import ActionResult
    register_personal_tools()
    spec = get_personal_tool(tool_name)
    if spec is None:
        return ActionResult(f"未知个人工具: {tool_name}", ok=False)
    executor = _PERSONAL_EXECUTORS.get(tool_name)
    if executor is None:
        return ActionResult(f"未知个人工具: {tool_name}", ok=False)
    try:
        if tool_name in _BLOCKING_TOOLS:
            task = asyncio.create_task(
                asyncio.to_thread(
                    lambda: asyncio.run(
                        executor(
                            settings, arg,
                            operator_id=operator_id,
                            channel=channel,
                            chat_id=chat_id,
                        )
                    )
                )
            )
            try:
                result: ToolResult = await asyncio.shield(task)
            except asyncio.CancelledError:
                if spec.danger != DangerLevel.READ:
                    await _await_and_audit(
                        task, settings, spec, tool_name, arg,
                        operator_id=operator_id, channel=channel, chat_id=chat_id,
                    )
                else:
                    task.add_done_callback(_consume_task_exception)
                raise
        else:
            result = await executor(
                settings, arg,
                operator_id=operator_id,
                channel=channel,
                chat_id=chat_id,
            )
    except Exception as exc:
        return ActionResult(f"个人工具 {tool_name} 执行失败: {type(exc).__name__}", ok=False)
    return ActionResult(result.text, ok=result.ok)


def personal_tool_danger(name: str) -> str:
    spec = get_personal_tool(name)
    return spec.danger.value if spec else "unknown"


register_personal_tools()
