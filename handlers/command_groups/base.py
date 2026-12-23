"""Command handler types and argument helpers."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable

from channel.types import InboundMessage, OutboundPort
from conveyor.core.config import Settings
from runner import CodexRunner

CommandHandler = Callable[[InboundMessage, OutboundPort, CodexRunner, Settings, str], Awaitable[None]]


@dataclass(frozen=True)
class CommandSpec:
    name: str
    summary: str
    handler: CommandHandler
    takes_arg: bool = False
    # Some commands take an optional arg (jobs, audit, diag, log, etc.).
    takes_optional_arg: bool = False


# ---- Helpers --------------------------------------------------------------

def _int_arg(arg: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(arg)))
    except (TypeError, ValueError):
        return default


def _join_arg(arg: str) -> str:
    """Arg passed by the dispatcher is whitespace-trimmed; rejoin to
    allow commands like `/diag 30 min` to use multi-word since-clauses."""
    return arg.strip()
