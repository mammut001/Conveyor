"""handlers/tools/tool_policy.py — which tools need confirmation, audit, or a block."""
from __future__ import annotations

from channel.types import InboundMessage
from conveyor.core.config import Settings
from conveyor.core.tool_registry import get_tool, requires_confirmation


def _requires_confirmation(tool_name: str, settings: Settings | None = None) -> bool:
    if tool_name == "main.route_delegate":
        from conveyor.agents import main_router
        return main_router.enabled(settings)
    from conveyor.agents import agent_messaging_v2
    from agent_coordination import agent_delegation
    if agent_delegation.enabled(settings) and tool_name == "agent.delegate":
        return True
    if agent_messaging_v2.enabled(settings) and tool_name in ("agent.message", "agent.reply"):
        return True
    from conveyor.core.tool_registry import DangerLevel
    if tool_name == "agents.parallel":
        return False
    # The desktop task tool has its own gate: blocked keywords refuse the
    # goal, and direct mode (always-direct or /computer_arm) must be on
    # before any click. A second confirmation would hide that reply and
    # stop a natural-language request from reaching the desktop.
    if tool_name == "computer.task":
        return False
    if tool_name == "github.create_issue" and getattr(settings, "draft_cards_enabled", False):
        return True
    if tool_name.startswith("mcp."):
        from mcp_client import get_mcp_tool_spec
        spec = get_mcp_tool_spec(settings, tool_name)
        if spec is not None:
            return spec.danger in (DangerLevel.WRITE, DangerLevel.DESTRUCTIVE)
        return True
    spec = get_tool(tool_name)
    if spec is not None:
        return requires_confirmation(spec)
    from personal_tools.registry import requires_personal_confirmation
    return requires_personal_confirmation(tool_name)


def _should_audit_no_confirm(tool_name: str) -> bool:
    """True for WRITE_SAFE tools: audit after execution but no confirmation."""
    from conveyor.core.tool_registry import DangerLevel
    spec = get_tool(tool_name)
    if spec is not None:
        return spec.danger == DangerLevel.WRITE_SAFE
    from personal_tools.registry import get_personal_tool
    pspec = get_personal_tool(tool_name)
    return pspec is not None and pspec.danger == DangerLevel.WRITE_SAFE


def _danger_label(tool_name: str, settings: Settings | None = None) -> str:
    if tool_name == "main.route_delegate":
        from conveyor.agents import main_router
        spec = main_router.spec(settings)
        return spec.danger.value if spec is not None else "unknown"
    if tool_name == "agents.parallel":
        return "read"
    if tool_name.startswith("mcp."):
        from mcp_client import get_mcp_tool_spec
        spec = get_mcp_tool_spec(settings, tool_name)
        if spec is not None:
            return spec.danger.value
        return "write"
    from conveyor.agents import agent_messaging_v2
    from agent_coordination import agent_delegation
    mail_spec = (agent_delegation.spec(settings) if tool_name == "agent.delegate"
                 else agent_messaging_v2.spec(settings, tool_name))
    if mail_spec is not None:
        return mail_spec.danger.value
    spec = get_tool(tool_name)
    if spec is not None:
        return spec.danger.value
    from personal_tools.registry import personal_tool_danger
    return personal_tool_danger(tool_name)


def _memory_blocked(settings: Settings, msg: InboundMessage, tool_name: str) -> bool:
    """memory.* and session.search are refused in group chats (shared memory must not leak there)."""
    if not (tool_name.startswith("memory.") or tool_name == "session.search"):
        return False
    from personal_tools.long_term_memory import allowed_for
    return not allowed_for(settings, msg)
