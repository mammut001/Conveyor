"""Short conversational answers while another conversation's job holds the lane."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from typing import Any

from handlers.chat_answer import check_answer, extract_urls
from handlers.chat_prompt import system_prompt
from handlers.chat_rules import (
    _ACTION_RE,
    _OWN_RE,
    _normalize_request,
    host_edit_imperative,
    is_destructive_request,
    is_time_sensitive,
)

logger = logging.getLogger(__name__)

BUSY_CHAT_TIMEOUT_SECONDS = 10
_MAX_LIGHT_CHARS = 80
_TRAILING_PUNCT = " ，,。.！!？?~～"
_INNER_CLAUSE_PUNCT_RE = re.compile(r"[，,；;。!?！？]")

_GREETING_RE = re.compile(
    r"(?:你好|您好|哈喽|哈啰|嗨|嘿|hi|hello|hey)[啊呀吗呢]?"
    r"|在吗|在不在|早|早上好|上午好|中午好|下午好|晚上好|晚安"
    r"|谢谢[你您]?|多谢|辛苦了|你是谁",
    re.IGNORECASE,
)

# Narrow allow-list of single-clause concept definitions and comparisons (X/Y 1-30 chars).
_TERM = r"(?:\S.{0,28}\S|\S)"
_CONCEPT_RE = re.compile(
    r"什么是\s*\S.{0,29}"
    r"|什么叫\s*\S.{0,29}"
    rf"|{_TERM}\s*是什么意思"
    rf"|{_TERM}\s*[和跟]\s*{_TERM}\s*(?:的|有什么)\s*区别(?:是什么)?"
    r"|what\s+(?:is|are)\s+\S.{0,29}"
    rf"|what\s+does\s+{_TERM}\s+mean"
    rf"|(?:what\s+is\s+(?:the\s+)?)?difference\s+between\s+{_TERM}\s+and\s+\S.{{0,29}}",
    re.IGNORECASE,
)

# Reject anything that may ask for work, approve work, or depend on files,
# jobs, reminders, prior turns or shell paths.
_NON_LIGHT_RE = re.compile(
    r"帮我|帮忙|请|给我|替我|麻烦|把|继续|开始|接着|重试|再来"
    r"|文件|目录|任务|进度|结果|失败|报错|错误|刚才|上次|之前"
    r"|提醒|记住|记下|这个|那个|它|[/\\`]"
)

# Extra allow-list rejects: question types excluded, references back/to owner,
# host/personal nouns, consent/choice/stop words, and work verbs.
# ASCII lookarounds keep CI/PR/it matching next to CJK without matching inside words.
_CONCEPT_REJECT_RE = re.compile(
    r"为什么|为啥|怎么|如何"
    r"|这|那|它|第[0-9一二三四五六七八九十两]+|上面|前面|刚才|你|我|咱"
    r"|磁盘|内存|网站|首页|登录|按钮|测试|分支|服务|数据库里|日程|会议|待办|收件箱|邮箱|订单|提醒|任务|状态|配置"
    r"|批准|同意|可以|选|取消|停|你定|你决定|按你说的|随便|都行"
    r"|发|写|做|加|记|告诉|通知|优化|分析|查|搜|打开|关掉|订|翻译|整理|改|删|部署"
    r"|(?<![A-Za-z0-9_])(?:"
    r"how|why"
    r"|my|our|your|this|that|it|the\s+(?:last|first|second)|on\s+(?:my|the)"
    r"|ci|pr|disk\s+usage|site|build|calendar|inbox|reminders?|tasks?|status|configs?|my\s+ip"
    r"|approve|go\s+ahead|do\s+it|stop|cancel"
    r"|send|write|add|update|check|tell|book|make|search|find|fix|delete|run|deploy"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_CARD_MARKERS = ("已发按钮卡", "已发数字选项", "批准", "拒绝")

_DOING_VERBS = (
    r"记下|记录|记|完成|安排|发送|发|处理|修改|改|取消|提交|开始|创建|新建|建|删除|删"
    r"|执行|运行|跑|修复|修|更新|部署|回滚|推送|合并|重启|安装|卸载|清空|生成|排查|检查|查"
    r"|写|做|加|告诉|通知|优化|分析|搜|搜索|打开|关掉|订|翻译|整理|测试|跟进|同步|联系|回复|准备|弄"
)
_ACTION_CLAIM_RE = re.compile(
    r"已(?:经)?(?:记下|完成|安排|发送|处理|修改|取消|提交|开始|创建|删除)"
    rf"|(?:马上|这就|我来|正在|稍后|我会)\s*(?:帮你|为你|替你|给你|先|去|把|你|您){{0,3}}\s*(?:{_DOING_VERBS})"
    r"|\bI['’](?:ve|ll)\b"
    r"|\bI\s+have\s+(?:done|started|scheduled|sent)\b",
    re.IGNORECASE,
)

_BUSY_CHAT_NOTICE = (
    "现在执行环境正忙，你只回答这一条简短的消息。"
    "如果它要求做事、批准或延续之前的工作，或者需要查看文件、任务、服务器才能回答，"
    "只回复 [[ESCALATE]]。不要说你已经开始、完成或安排了任何事情。"
)


def _classify_light_message(msg: Any, text: str) -> str | None:
    if getattr(msg, "attachments", None) or getattr(msg, "reply_to", None):
        return None
    normalized = _normalize_request(text)
    if not normalized or len(normalized) > _MAX_LIGHT_CHARS or "\n" in normalized or "\r" in normalized:
        return None
    if normalized.startswith("/"):
        return None
    stripped = normalized.rstrip(_TRAILING_PUNCT)
    if not stripped or _INNER_CLAUSE_PUNCT_RE.search(stripped):
        return None
    if _GREETING_RE.fullmatch(stripped):
        return "greeting"
    if not _CONCEPT_RE.fullmatch(stripped):
        return None
    if (
        _OWN_RE.search(normalized)
        or _ACTION_RE.search(normalized)
        or host_edit_imperative(normalized)
        or is_time_sensitive(normalized)
        or is_destructive_request(normalized)
        or _NON_LIGHT_RE.search(normalized)
        or _CONCEPT_REJECT_RE.search(normalized)
    ):
        return None
    return "concept"


def is_light_message(msg: Any, text: str) -> bool:
    """True only for short greetings, thanks or narrow concept questions."""
    return _classify_light_message(msg, text) is not None


def _last_turn_awaits_reply(settings: Any, msg: Any) -> bool:
    from handlers.session import get_recent_turns

    turns = get_recent_turns(settings, msg, n=1)
    if not turns:
        return False
    assistant = str(turns[-1].get("assistant") or "").strip()
    if not assistant:
        return False
    return assistant.endswith(("?", "？")) or any(m in assistant for m in _CARD_MARKERS)


async def answer_if_busy(msg: Any, settings: Any, runner: Any, text: str) -> str | None:
    """Answer a light message directly when it would wait on another chat's job.

    Returns None whenever the caller should keep the normal queue path.
    """
    try:
        kind = _classify_light_message(msg, text)
        if kind is None:
            return None
        from runner.chat_client import complete_chat, config_from_settings

        config = config_from_settings(settings)
        if config is None:
            return None
        from handlers.job_queue import get_job_queue

        if not get_job_queue().would_wait(msg, runner):
            return None
        if kind != "concept" and _last_turn_awaits_reply(settings, msg):
            return None

        from conveyor.agents.agents import agent_for_chat, instructions_for_chat
        from handlers.session import build_context_prompt
        from personal_tools.memory_scope import allowed_for, owner_for_chat

        agent_name, agent_instructions = instructions_for_chat(settings, msg.channel, msg.chat_id)
        system = system_prompt(
            settings,
            has_evidence=False,
            can_search=False,
            tools_enabled=False,
            operator_id=owner_for_chat(settings, msg.operator_id, msg.channel, msg.chat_id),
            memory_query=text,
            memory_allowed=allowed_for(settings, msg),
            agent_name=agent_name,
            agent_instructions=agent_instructions,
        )
        # Never pass worktree_info: on the shared lane it belongs to another chat's job.
        agent = agent_for_chat(settings, msg.channel, msg.chat_id)
        name = str(agent.get("name") or "").strip() if isinstance(agent, dict) else ""
        if name:
            system += f"\n你在这个对话里的名字是「{name}」。"
        system += f"\n{_BUSY_CHAT_NOTICE}"

        user = build_context_prompt(settings, msg) + text
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        cfg = dataclasses.replace(config, timeout=min(config.timeout, BUSY_CHAT_TIMEOUT_SECONDS))
        out = await asyncio.wait_for(complete_chat(cfg, messages), cfg.timeout)
        raw = str(out.get("content") or "")
        checked = check_answer(raw, extract_urls(text))
        if (
            checked.escalate
            or not checked.body
            or checked.confidence == "low"
            or checked.removed_links != 0
            or _ACTION_CLAIM_RE.search(checked.body)
        ):
            return None
        return checked.body
    except Exception as exc:
        logger.warning("busy chat failed (%s); falling back to queue", type(exc).__name__)
        return None
