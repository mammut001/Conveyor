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
    _QUESTION_RE,
    _normalize_request,
    host_edit_imperative,
    is_destructive_request,
    is_time_sensitive,
)

logger = logging.getLogger(__name__)

BUSY_CHAT_TIMEOUT_SECONDS = 10
_MAX_LIGHT_CHARS = 80
_TRAILING_PUNCT = " ，,。.！!？?~～"

_GREETING_RE = re.compile(
    r"(?:你好|您好|哈喽|哈啰|嗨|嘿|hi|hello|hey)[啊呀吗呢]?"
    r"|在吗|在不在|早|早上好|上午好|中午好|下午好|晚上好|晚安"
    r"|谢谢[你您]?|多谢|辛苦了|你是谁",
    re.IGNORECASE,
)

# Reject anything that may ask for work, approve work, or depend on files,
# jobs, reminders, prior turns or shell paths.
_NON_LIGHT_RE = re.compile(
    r"帮我|帮忙|请|给我|替我|麻烦|把|继续|开始|接着|重试|再来"
    r"|文件|目录|任务|进度|结果|失败|报错|错误|刚才|上次|之前"
    r"|提醒|记住|记下|这个|那个|它|[/\\`]"
)

_BUSY_CHAT_NOTICE = (
    "现在执行环境正忙，你只回答这一条简短的消息。"
    "如果它要求做事、批准或延续之前的工作，或者需要查看文件、任务、服务器才能回答，"
    "只回复 [[ESCALATE]]。不要说你已经开始、完成或安排了任何事情。"
)


def is_light_message(msg: Any, text: str) -> bool:
    """True only for short greetings, thanks or plain knowledge questions."""
    if getattr(msg, "attachments", None) or getattr(msg, "reply_to", None):
        return False
    normalized = _normalize_request(text)
    if not normalized or len(normalized) > _MAX_LIGHT_CHARS or "\n" in normalized or "\r" in normalized:
        return False
    if normalized.startswith("/"):
        return False
    stripped = normalized.rstrip(_TRAILING_PUNCT)
    if _GREETING_RE.fullmatch(stripped):
        return True
    if (
        _OWN_RE.search(normalized)
        or _ACTION_RE.search(normalized)
        or host_edit_imperative(normalized)
        or is_time_sensitive(normalized)
        or is_destructive_request(normalized)
        or _NON_LIGHT_RE.search(normalized)
    ):
        return False
    return bool(_QUESTION_RE.search(normalized))


async def answer_if_busy(msg: Any, settings: Any, runner: Any, text: str) -> str | None:
    """Answer a light message directly when it would wait on another chat's job.

    Returns None whenever the caller should keep the normal queue path.
    """
    try:
        if not is_light_message(msg, text):
            return None
        from runner.chat_client import complete_chat, config_from_settings

        config = config_from_settings(settings)
        if config is None:
            return None
        from handlers.job_queue import get_job_queue

        if not get_job_queue().would_wait(msg, runner):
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
        if checked.escalate or not checked.body or checked.confidence == "low" or checked.removed_links != 0:
            return None
        return checked.body
    except Exception as exc:
        logger.warning("busy chat failed (%s); falling back to queue", type(exc).__name__)
        return None
