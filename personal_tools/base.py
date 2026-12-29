"""personal_tools/base.py — the types every personal tool module uses.

OAuth tokens stay outside Codex prompt reach: only the executors, which run
on the server, ever see them.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from conveyor.core.danger_level import DangerLevel

__all__ = [
    "DangerLevel",
    "ToolResult",
    "PersonalExecutor",
    "PersonalTool",
]


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    text: str


PersonalExecutor = Callable[..., Awaitable[ToolResult]]


@dataclass(frozen=True)
class PersonalTool:
    """One tool, e.g. notes.add: what the chat is told about it, and the function that runs it.

    A module lists its tools in TOOLS, and registry.py collects them.
    """

    name: str
    summary: str
    danger: DangerLevel
    executor: PersonalExecutor
    keywords: tuple[str, ...] = ()
    # Waits for the network, a subprocess or many files, so it runs in a thread of its own.
    blocking: bool = False
