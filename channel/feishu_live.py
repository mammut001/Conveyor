"""channel/feishu_live.py — late-bound holder for the connected Feishu channel.

The Feishu entrypoint creates the channel in main() and stores it here so
other modules can reach it without importing the entrypoint (which would run
it a second time under its real module name when it is already ``__main__``).

Deliberately imports nothing: no handlers, runner, entrypoints or SDK.
"""
from __future__ import annotations

from typing import Any

_channel: Any = None


def set_channel(channel: Any) -> None:
    global _channel
    _channel = channel


def get_channel() -> Any:
    return _channel
