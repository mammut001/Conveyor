"""handlers/chat_threads.py — short-term threads for the chat tier."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from channel.types import InboundMessage

if TYPE_CHECKING:
    from conveyor.core.config import Settings


HISTORY_TTL_SECONDS = 30 * 60


# ---- short-term memory -----------------------------------------------------


@dataclass
class _Thread:
    turns: deque = field(default_factory=deque)
    last: float = 0.0


@dataclass(frozen=True)
class LastRequest:
    """What ``/deep`` re-runs on Codex (built from the operator's words)."""
    codex_prompt: str
    confirm: bool  # escalation waiting for the operator's confirmation


_threads: dict[str, _Thread] = {}
_last: dict[str, LastRequest] = {}


def chat_key(msg: InboundMessage, settings: "Settings | None" = None) -> str:
    from conveyor.agents import agent_context
    if settings is not None and agent_context.enabled(settings):
        return agent_context.history_key(
            settings, msg.channel, msg.chat_id, msg.operator_id)
    return f"{msg.channel}:{msg.chat_id}"


def history(
    key: str,
    limit: int,
    *,
    now: float | None = None,
    settings: "Settings" | None = None,
) -> list[dict]:
    from handlers import chat_memory

    if limit <= 0:  # history off; [-0:] would return everything
        return []
    now = time.time() if now is None else now
    thread = _threads.get(key)
    if thread is not None and now - thread.last <= HISTORY_TTL_SECONDS:
        return list(thread.turns)[-2 * max(0, limit):]

    # Not in memory or expired in memory; try persistent SQLite store
    if settings is not None:
        turns = chat_memory.get_history(
            settings.codex_memory_root,
            key,
            limit,
            ttl_seconds=HISTORY_TTL_SECONDS,
            now=now,
        )
        if turns:
            th = _threads.setdefault(key, _Thread())
            th.turns = deque(turns, maxlen=2 * max(1, limit))
            th.last = now
            return turns

    _threads.pop(key, None)
    return []


def remember(
    key: str,
    user: str,
    assistant: str,
    limit: int,
    *,
    now: float | None = None,
    settings: "Settings" | None = None,
) -> None:
    from handlers import chat_memory

    thread = _threads.setdefault(key, _Thread())
    thread.turns.append({"role": "user", "content": user})
    thread.turns.append({"role": "assistant", "content": assistant})
    while len(thread.turns) > 2 * max(1, limit):
        thread.turns.popleft()
    thread.last = time.time() if now is None else now

    if settings is not None:
        chat_memory.add_turn(
            settings.codex_memory_root,
            key,
            user,
            assistant,
            limit,
            now=thread.last,
        )


def set_last(
    key: str,
    request: LastRequest,
    *,
    settings: "Settings" | None = None,
) -> None:
    from handlers import chat_memory

    _last[key] = request
    if settings is not None:
        chat_memory.save_last_request(
            settings.codex_memory_root,
            key,
            chat_memory.StoredLastRequest(request.codex_prompt, request.confirm),
        )


def pop_last(
    key: str,
    *,
    settings: "Settings" | None = None,
) -> LastRequest | None:
    from handlers import chat_memory

    mem_last = _last.pop(key, None)
    if settings is not None:
        stored = chat_memory.pop_last_request(settings.codex_memory_root, key)
        if mem_last is not None:
            return mem_last
        if stored is not None:
            return LastRequest(codex_prompt=stored.codex_prompt, confirm=stored.confirm)
    return mem_last


def reset(
    key: str | None = None,
    *,
    settings: "Settings" | None = None,
) -> None:
    from handlers import chat_memory

    if key is None:
        _threads.clear()
        _last.clear()
    else:
        _threads.pop(key, None)
        _last.pop(key, None)

    memory_root = settings.codex_memory_root if settings is not None else None
    chat_memory.clear_history(memory_root, key)
