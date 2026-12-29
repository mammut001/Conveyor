"""handlers/tools — structured tool registry for Conveyor agent layer."""
from handlers.tools import executors as _executors  # noqa: F401 — register tools
from conveyor.core.tool_registry import TOOL_REGISTRY, DangerLevel, ToolSpec, get_tool
from handlers.tools.runner import (
    handle_hybrid,
    handle_route,
    parse_tool_callback,
    try_resolve_confirmation,
    execute_confirmed,
    cancel_pending,
)
from agent_coordination import agent_delegation as _agent_delegation


# Delegation checks every tool it hands on against the chat tier's policy. That
# policy is built on this package, so it is looked up when a call needs it.
def _delegation_lookup(name, settings):
    from handlers import chat_tools
    return chat_tools._get_tool_spec(name, settings)


def _delegation_exposed(name, spec, settings):
    from handlers import chat_tools
    return chat_tools.is_exposed(name, spec, settings)


_agent_delegation.set_tool_policy(_delegation_lookup, _delegation_exposed)

__all__ = [
    "TOOL_REGISTRY",
    "DangerLevel",
    "ToolSpec",
    "get_tool",
    "handle_route",
    "handle_hybrid",
    "try_resolve_confirmation",
    "parse_tool_callback",
    "execute_confirmed",
    "cancel_pending",
]
