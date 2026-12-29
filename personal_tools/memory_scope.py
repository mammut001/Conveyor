"""Owner and chat scope for long-term memory."""
from __future__ import annotations

from types import ModuleType
from typing import Any


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "long_term_memory_enabled", False) or getattr(settings, "memory_v2_enabled", False))


def store(settings: Any) -> ModuleType:
    """The memory module in use. Both have remember_fact, forget_fact, list_facts, api_list and api_item."""
    if getattr(settings, "memory_v2_enabled", False):
        from personal_tools import memory_v2 as chosen
    else:
        from personal_tools import long_term_memory as chosen
    return chosen


# Conveyor is single-operator: Telegram accepts exactly one user id, Feishu
# exactly one open_id (channel/auth.py), and the web console one token. So by
# default every channel shares one memory ("remember on Telegram, recall on the
# web"). CONVEYOR_LONG_TERM_MEMORY_SHARED=false keeps per-operator stores.
SHARED_OWNER = "owner"
WEB_OPERATOR = "web-console"


def shared(settings: Any) -> bool:
    return bool(getattr(settings, "long_term_memory_shared", True))


GROUP_REFUSAL = "长期记忆只在私聊和 Web 控制台可用，群聊里不能读取或修改。"


def allowed_in_chat(settings: Any, channel: str, chat_type: str) -> bool:
    """Whether this conversation may see or change durable memory.

    The authenticated web console and private chats (Telegram ``private``,
    Feishu ``p2p``) may. Group chats -- and any chat whose type is unknown --
    may not, because other people read the replies there.
    CONVEYOR_LONG_TERM_MEMORY_GROUPS=true opts groups back in.
    """
    if channel == "web":
        return True
    if chat_type == "p2p":
        return True
    return bool(getattr(settings, "long_term_memory_groups", False))


def allowed_for(settings: Any, msg: Any) -> bool:
    raw = getattr(msg, "raw", None)
    if isinstance(raw, dict) and raw.get("untrusted_event"):
        return False  # webhook-triggered routine runs: payload is outside data
    return allowed_in_chat(
        settings,
        str(getattr(msg, "channel", "") or ""),
        str(getattr(msg, "chat_type", "") or "unknown"),
    )


AGENT_OWNER_PREFIX = "agent:"


def agent_owner(agent_id: str) -> str:
    """Memory owner key of one agent."""
    return f"{AGENT_OWNER_PREFIX}{agent_id}"


def owner_for_chat(settings: Any, operator_id: str, channel: str, chat_id: str) -> str:
    """Whose memory a conversation reads and writes.

    An agent the operator created keeps its own facts, separate from every
    other agent's. The default agent (Telegram, Feishu, older web sessions)
    uses the operator's store exactly as before.
    """
    from conveyor.agents import agent_context
    if agent_context.enabled(settings):
        return agent_context.for_request(
            settings, channel, chat_id, operator_id).memory_owner
    try:
        from conveyor.agents import agents

        agent = agents.agent_for_chat(settings, channel, chat_id)
    except Exception:
        agent = None
    if agent and not agent.get("is_default"):
        return agent_owner(agent["id"])
    return operator_id


def _operator(operator_id: str, settings: Any = None) -> str:
    operator_id = (operator_id or "").strip()[:200]
    if operator_id.startswith(AGENT_OWNER_PREFIX):
        return operator_id  # an agent's memory is its own even in shared mode
    if settings is not None and shared(settings):
        return SHARED_OWNER
    return operator_id
