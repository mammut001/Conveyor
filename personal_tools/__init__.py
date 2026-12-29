"""personal_tools — Conveyor Personal Tools Hub (P3.1: local notes + reminders).

Future: Gmail, Calendar, Contacts, GitHub integrations register here.
OAuth tokens never enter Codex prompts — only server-side executors.

The registry is imported on first use so that importing this package
stays cheap for processes that never touch a personal tool.
"""
from __future__ import annotations

import importlib

__all__ = [
    "PERSONAL_TOOL_REGISTRY",
    "execute_personal_tool",
    "get_personal_tool",
    "register_personal_tools",
    "requires_personal_confirmation",
]


def __getattr__(name: str):
    if name in __all__:
        registry = importlib.import_module("personal_tools.registry")
        return getattr(registry, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
