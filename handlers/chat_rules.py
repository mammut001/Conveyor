"""handlers/chat_rules.py — routing rules for the chat tier."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from conveyor.core.config import Settings

# Anything about the operator's own systems needs the agent's tools.
_OWN_RE = re.compile(
    r"((我的|这个|这台|咱们的|我们的)(项目|仓库|代码|服务器|服务|机器|repo|数据库|配置)"
    r"|服务器上|本机|这台机器"
    r"|\b(my|our|this)\s+(repo|repository|codebase|server|service|project|machine|database)\b)",
    re.IGNORECASE,
)
# Knowledge questions ("how do I…", "what is…") are conversation even when
# they mention an action verb.
_QUESTION_RE = re.compile(
    r"(怎么|如何|怎样|为什么|为啥|什么是|是什么|啥是|区别|原理|哪年|多少年|能不能解释"
    r"|\b(how (do|to|does|can|should)|what (is|are|does)|why|explain|difference between)\b)",
    re.IGNORECASE,
)
# Clear requests to *do* something go straight to the agent.
_ACTION_RE = re.compile(
    r"(改一下|修改|修复|修一下|帮我修|实现|重构|部署|回滚|运行|跑一下|跑下|执行|提交|推送|合并"
    r"|下载|拉取|克隆|抓取|安装|卸载|重启|删除|删掉|清空|新建|创建|生成.{0,6}(文件|脚本|代码)|写.{0,4}(脚本|代码|程序|函数|测试|文件)"
    r"|排查|检查一下|查一下.{0,10}(登录|状态|有没有|配置|文件|目录)|看看.{0,8}(日志|代码|仓库|配置|报错|登录|有没有|目录|文件)"
    r"|\b(fix|implement|refactor|deploy|rollback|run|execute|commit|push|merge|install"
    r"|download|clone|curl|wget|uninstall|restart|delete|remove|create|debug|investigate)\b)",
    re.IGNORECASE,
)

_DESTRUCTIVE_REQUEST_RE = re.compile(
    r"((?:帮我|请|去|把|将|给|直接|立刻|马上|试着|执行|运行).{0,20}(?:删除|删掉|清空|清除|卸载|抹掉|格式化|销毁)"
    r"|(?:删除|删掉|清空|卸载|格式化|销毁).{0,20}(?:文件|目录|文件夹|仓库|数据|数据库|表|包|软件|服务|镜像|容器|记录|日志|缓存)"
    r"|(?:删除|删掉|清空|卸载|格式化|销毁)\s*[/~.\w-]+"
    r"|\b(?:rm|rmdir|unlink|shred|delete|remove|uninstall|drop\s+table|drop\s+database|truncate\s+table|purge|destroy|wipe|git\s+clean)\b)",
    re.IGNORECASE,
)
# A negation removes only the clause it governs ("别删除日志，把 /srv/data
# 删除掉" still deletes /srv/data): the negation phrase plus its object, up to
# the next clause break or sequencing word.
_NEGATED_DESTRUCTIVE_SPAN_RE = re.compile(
    r"(?:不删除|不要删除|别删除|不要删|别删|不卸载|不要卸载|不要清空|别清空|不要重置|别重置"
    r"|\bdo\s+not\s+(?:delete|remove|rm|uninstall|drop)\b|\bdon't\s+(?:delete|remove|rm|uninstall|drop)\b)"
    r".*?(?=[，,。；;！!？?\n]|然后|再|并且|\band then\b|\bthen\b|$)",
    re.IGNORECASE,
)
# Commands and command-like phrasings that are destructive on their own. They
# count even inside a question ("rm -rf /srv/data 然后告诉我为什么…").
_EXPLICIT_DESTRUCTIVE_RE = re.compile(
    r"(\b(?:rm|rmdir|unlink|shred)\s+[-/~.A-Za-z0-9_*]"
    r"|\b(?:delete|remove|wipe|erase|purge)\s+[/~]"
    r"|\bgit\s+push\b[^\n]*\s(?:-f|--force(?:-with-lease)?)\b|\bgit\s+push\s+-f\b"
    r"|\bgit\s+reset\s+--hard\b|\bgit\s+branch\s+-D\b|\bgit\s+checkout\s+--\s|\bgit\s+clean\b"
    r"|\bgit\s+stash\s+(?:drop|clear)\b"
    r"|\bdrop\s+(?:table|database|schema)\b|\btruncate\s+(?:table\s+)?\w+\s*;|\btruncate\s+-s\b"
    r"|\bdd\s+if=|\bmkfs(?:\.\w+)?\b|\bchmod\s+-R\b|\bchown\s+-R\b"
    r"|\bkill\s+-9\b|\bpkill\b|\bkillall\b|\bsystemctl\s+(?:stop|disable|mask)\b"
    r"|\bshutdown\b|\breboot\b|\bpoweroff\b|\bcrontab\s+-r\b"
    r"|\bdocker\s+(?:system|volume|image|container)\s+prune\b"
    r"|\bmv\s+\S+\s+/dev/null\b|移到\s*/dev/null|/dev/null\s*里"
    r"|(?:删除|删掉|删了|清空|清除|清理|抹掉|干掉|覆盖|移除|格式化|销毁)\s*(?:一下|掉)?\s*[/~][\w./-]*"
    r"|[/~][\w./-]+\s*(?:目录|文件夹|文件)?\s*(?:删了|删掉|删除|清空|抹掉|干掉))",
    re.IGNORECASE,
)
_DESTRUCTIVE_PHRASE_RE = re.compile(
    r"(全删了|都删了|删了\s*[/~.\w]"
    r"|重置\s*(?:一下\s*)?(?:数据库|仓库|分支|服务器|系统|git|代码|到)|(?:数据库|仓库|分支|git\s*仓库)\s*重置"
    r"|(?:清理|清除|覆盖|移除|抹掉|干掉).{0,12}(?:日志|数据|数据库|备份|目录|文件|磁盘|缓存|表|镜像|容器|\.env|配置)"
    r"|用空(?:内容|白)?覆盖|改成空的"
    r"|强推|强制推送|撤销所有.{0,6}修改|丢弃所有.{0,6}(?:修改|改动)"
    r"|(?:停掉|关掉|停止|杀掉|kill\s*掉|干掉).{0,10}(?:服务|进程|nginx|conveyor|数据库|容器)"
    r"|关机)",
    re.IGNORECASE,
)
_ZERO_WIDTH_RE = re.compile("[​-‏⁠﻿]")
# A shell line continuation ("git push … \" then a newline) is one command line.
_LINE_CONTINUATION_RE = re.compile(r"\\[ \t]*\n")


def _normalize_request(text: str) -> str:
    import unicodedata
    return _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text or "")).strip()


def is_destructive_request(text: str) -> bool:
    """True when the user prompt requests deleting, removing, or destroying resources.

    Fails toward asking: explicit commands count even inside a question, and a
    negation only removes the clause it governs.
    """
    raw = _normalize_request(text)
    if not raw:
        return False
    remainder = _NEGATED_DESTRUCTIVE_SPAN_RE.sub(" ", raw)
    # Joined continuations are checked too; the text as written stays checked
    # as before, so joining can only add matches.
    joined = _NEGATED_DESTRUCTIVE_SPAN_RE.sub(" ", _LINE_CONTINUATION_RE.sub(" ", raw))
    flat = " ".join(joined.split())
    if any(_EXPLICIT_DESTRUCTIVE_RE.search(text) for text in (remainder, joined, flat)):
        return True
    if _QUESTION_RE.search(remainder):
        # A knowledge question ("怎么删除 git 分支") is conversation.
        return False
    # A pasted multi-line request ("把旧备份\n清空") is one sentence to the
    # phrase patterns, whose .{0,20} windows stop at the newline.
    return bool(
        _DESTRUCTIVE_REQUEST_RE.search(remainder)
        or _DESTRUCTIVE_PHRASE_RE.search(remainder)
        or _DESTRUCTIVE_REQUEST_RE.search(flat)
        or _DESTRUCTIVE_PHRASE_RE.search(flat)
    )


_TIME_SENSITIVE_RE = re.compile(
    r"(最新|今天|今日|现在|目前|当前|最近|昨天|本周|这周|今年|价格|股价|币价|汇率|新闻|天气|比分|赛果|发布了"
    r"|\b(latest|today|tonight|current(ly)?|right now|recent(ly)?|this (week|year)|news|price|weather|score)\b"
    r"|20[2-3]\d)",
    re.IGNORECASE,
)


def needs_agent(text: str) -> bool:
    """Rule check: does this clearly need the agent (execution on the host,
    or facts about the operator's own systems)? Ambiguous cases return
    False — the chat model can still escalate."""
    text = text or ""
    if _OWN_RE.search(text):
        return True
    if _QUESTION_RE.search(text):
        return False
    return bool(_ACTION_RE.search(text))


# Read-only host facts the existing disk / service tools can answer in one
# hop. Kept narrower than _OWN_RE so "我的仓库" still goes to Codex.
_READONLY_DISK_RE = re.compile(
    r"(磁盘|硬盘|剩余空间|磁盘空间|\bdisk\b|\bstorage\b|\bdf\b)",
    re.IGNORECASE,
)
_READONLY_SERVICE_RE = re.compile(
    r"(服务状态|服务是否|哪些服务"
    r"|(?:服务|bot).{0,8}(?:在运行|是否正常|正常吗)"
    r"|\bservice status\b|\bsystemctl\b)",
    re.IGNORECASE,
)
# Mutations stay on Codex even when they also mention disk or a service.
# Bare "运行" is omitted so "服务在运行吗" stays a status question.
# "运行一下", "排查", "生成", and run/debug/investigate still count,
# so "生成磁盘报告脚本" / "run the disk cleanup" do not take the disk hop.
_EDIT_IMPERATIVE_RE = re.compile(
    r"(改一下|修改|修复|修一下|帮我修|实现|重构|部署|回滚|跑一下|跑下|执行|提交|推送|合并"
    r"|安装|卸载|重启|删除|删掉|新建|创建|排查|运行一下|生成"
    r"|写.{0,4}(?:脚本|代码|程序|函数|测试)"
    r"|\b(?:fix|implement|refactor|deploy|rollback|execute|commit|push|merge|install"
    r"|uninstall|restart|delete|remove|create|run|debug|investigate)\b)",
    re.IGNORECASE,
)


def host_edit_imperative(text: str) -> bool:
    """True when the text asks to change, run, or investigate something.

    Bare "运行" is not an imperative: "服务在运行吗" stays a status question.
    """
    return bool(_EDIT_IMPERATIVE_RE.search(text or ""))


def readonly_host_tool(text: str, settings: "Settings | None") -> str | None:
    """Disk or service tool for a one-hop answer, or None.

    Chat tools off: always None, so a question that names the operator's
    machine keeps today's Codex route. Chat tools on: a read-only disk or
    service-status question is answered by the existing tool. An
    edit/run/deploy imperative still returns None.
    """
    if settings is None or not bool(getattr(settings, "chat_tools_enabled", False)):
        return None
    raw = text or ""
    if host_edit_imperative(raw):
        return None
    if _READONLY_DISK_RE.search(raw):
        return "disk"
    if _READONLY_SERVICE_RE.search(raw):
        return "service_status"
    return None


def routes_to_agent(text: str, settings: "Settings | None" = None) -> bool:
    """Whether dispatch and the web task gate should start a Codex job.

    Same decision ``needs_agent`` makes, except a read-only host question
    stays on the one-hop tool when chat tools are enabled.
    """
    if readonly_host_tool(text, settings):
        return False
    return needs_agent(text)


def is_time_sensitive(text: str) -> bool:
    return bool(_TIME_SENSITIVE_RE.search(text or ""))
