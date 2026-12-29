"""channel/mentions.py — detect / strip the bot's own @mention.

Shared by the Telegram and Feishu adapters so "@bot /status" and
"@bot 这是真的吗" reach the dispatcher as "/status" and "这是真的吗".
No SDK imports.
"""
from __future__ import annotations

import re

from channel.types import InboundMessage


def _pattern(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w@])@" + re.escape(name) + r"(?!\w)", re.IGNORECASE)


def mentions(text: str, name: str) -> bool:
    """Whether ``text`` contains an ``@name`` mention."""
    if not text or not name:
        return False
    return bool(_pattern(name).search(text))


def strip_mention(text: str, name: str) -> str:
    """Remove ``@name`` mentions (case-insensitive) and tidy whitespace."""
    if not text or not name:
        return (text or "").strip()
    # Tidy only the spaces around the removed mention: indentation elsewhere
    # (a pasted code block) must survive.
    pattern = _pattern(name)
    return re.sub(r"[ \t]*" + pattern.pattern + r"[ \t]*", " ", text, flags=pattern.flags).strip()


def is_addressed_to_bot(msg: InboundMessage) -> bool:
    """Whether the bot should act on this message at all.

    Private chats: always. Group chats: only when the bot is @mentioned or
    the message replies to the bot — the same rule Grok-style bots use, so
    the bot stays quiet in group conversation that is not meant for it.
    """
    if msg.chat_type == "p2p":
        return True
    return bool(msg.mentioned_bot)
