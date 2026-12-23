"""conveyor/core/danger_level.py — how risky a tool is to run.

Kept free of project imports so personal_tools.base can use it without
pulling in handlers.tools.registry and the handler stack.
"""
from __future__ import annotations

from enum import Enum


class DangerLevel(str, Enum):
    READ = "read"           # safe: host snapshots, logs tail, git status
    WRITE_SAFE = "write_safe"  # mutates state but low-risk/soft: audit, no confirmation
    WRITE = "write"         # mutates state: restart service, apply changes
    DESTRUCTIVE = "destructive"  # irreversible: clean, discard
