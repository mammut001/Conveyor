"""conveyor/core/tool_registry.py — structured tool registry.

Each ToolSpec describes a deterministic capability the bot can invoke
without Codex. Dangerous tools require explicit operator confirmation
before execution (see conveyor/core/tool_confirm.py).

This table is empty until the handlers.tools package has been imported. To look
a tool up, import from handlers.tools.registry, which makes sure of that.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable

from conveyor.core.config import Settings
from conveyor.core.danger_level import DangerLevel

ToolExecutor = Callable[[Settings, str], Awaitable[str]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    summary: str
    danger: DangerLevel
    executor: ToolExecutor
    # Natural-language keywords used by the intent router (conservative).
    keywords: tuple[str, ...] = ()


TOOL_REGISTRY: dict[str, ToolSpec] = {}


def register_tool(spec: ToolSpec) -> ToolSpec:
    TOOL_REGISTRY[spec.name] = spec
    return spec


def get_tool(name: str) -> ToolSpec | None:
    return TOOL_REGISTRY.get(name)


def requires_confirmation(spec: ToolSpec) -> bool:
    return spec.danger in (DangerLevel.WRITE, DangerLevel.DESTRUCTIVE)
