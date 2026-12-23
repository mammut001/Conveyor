"""Gmail, Google, Calendar and contacts command handlers."""
from __future__ import annotations

async def _gmail_status(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "gmail.status", operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id))


async def _gmail_recent(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "gmail.recent", arg, operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id))


async def _gmail_search(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /gmail_search <关键词>")
        return
    await port.reply(msg, await run_tool(settings, "gmail.search", arg, operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id))


async def _gmail_read(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /gmail_read <邮件ID>")
        return
    await port.reply(msg, await run_tool(settings, "gmail.read", arg, operator_id=msg.operator_id, channel=msg.channel, chat_id=msg.chat_id))


async def _email_send(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /email_send <收件人> | <主题> | <正文>")
        return
    await _invoke_tool(msg, port, settings, "email.send", arg)


# Google OAuth / Calendar / Contacts commands (P3.4)

async def _google_status(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "google.status"))


async def _auth_google(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "google.auth", arg)


async def _google_revoke(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(msg, port, settings, "google.revoke", "")


async def _calendar_status(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "calendar.status"))


async def _calendar_today(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "calendar.today"))


async def _calendar_tomorrow(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "calendar.tomorrow"))


async def _calendar_week(msg, port, _runner, settings, _arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "calendar.week"))


async def _calendar_search(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /calendar_search <关键词>")
        return
    await port.reply(msg, await run_tool(settings, "calendar.search", arg, operator_id=msg.operator_id,
                                      channel=msg.channel, chat_id=msg.chat_id))


async def _calendar_freebusy(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /calendar_freebusy <时间范围>\n示例: /calendar_freebusy 14:00-16:00")
        return
    await port.reply(msg, await run_tool(settings, "calendar.freebusy", arg))


async def _calendar_create(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    if not arg.strip():
        await port.reply(msg, "用法: /calendar_create <标题> | <时间> | <描述>\n示例: /calendar_create 周会 | 明天 14:00-15:00 | 讨论计划")
        return
    await _invoke_tool(msg, port, settings, "calendar.create", arg)


async def _contacts_search(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    if not arg.strip():
        await port.reply(msg, "用法: /contacts_search <关键词>")
        return
    await port.reply(msg, await run_tool(settings, "contacts.search", arg, operator_id=msg.operator_id,
                                      channel=msg.channel, chat_id=msg.chat_id))
