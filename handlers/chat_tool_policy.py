"""handlers/chat_tool_policy.py — tool lookup, exposure policy and schemas."""
from __future__ import annotations

import logging
from typing import Any

from conveyor.core.config import Settings
import handlers.tools.executors  # register builtin tools into TOOL_REGISTRY
from handlers.tools.registry import TOOL_REGISTRY, DangerLevel
from personal_tools.registry import PERSONAL_TOOL_REGISTRY, register_personal_tools

logger = logging.getLogger("handlers.chat_tools")

REVERSE_TOOL_MAP: dict[str, str] = {}


def tool_to_func_name(tool_name: str) -> str:
    """Map tool name to OpenAI function name matching ^[a-zA-Z0-9_-]{1,64}$."""
    return tool_name.replace(".", "__")


def func_to_tool_name(func_name: str) -> str:
    """Reverse map OpenAI function name to original tool name."""
    return REVERSE_TOOL_MAP.get(func_name, func_name.replace("__", "."))


def _get_tool_spec(name: str, settings: Settings | None = None) -> Any | None:
    from conveyor.agents.agent_security import killed
    if killed(settings) and (name.startswith("agent.") or name == "main.route_delegate"):
        return None
    if name == "main.route_delegate":
        from conveyor.agents.main_router import spec
        return spec(settings)
    if name == "agent.delegate":
        from agent_coordination.agent_delegation import spec
        return spec(settings)
    if name in ("agent.inbox", "agent.reply"):
        from conveyor.agents.agent_messaging_v2 import spec
        return spec(settings, name)
    if name == "agent.message":
        from conveyor.agents import named_agents
        from conveyor.agents import agent_messaging_v2
        return (agent_messaging_v2.spec(settings, name) if agent_messaging_v2.enabled(settings)
                else named_agents.message_spec() if named_agents.enabled(settings) else None)
    if name.startswith("subagent."):
        from conveyor.agents import subagents
        return subagents.specs(settings).get(name)
    if name == "agents.parallel":
        from handlers.subagents import get_subagent_tool_spec
        return get_subagent_tool_spec(settings)
    if name.startswith("mcp."):
        from mcp_client import get_mcp_tool_spec
        return get_mcp_tool_spec(settings, name)
    register_personal_tools()
    if name in PERSONAL_TOOL_REGISTRY:
        return PERSONAL_TOOL_REGISTRY[name]
    return TOOL_REGISTRY.get(name)


# Read-only tools that reach arbitrary network targets. Tool output is fed back
# to the model, so a prompt-injected page could use these to exfiltrate data.
# Excluded from chat tool mode unless allowlisted via CONVEYOR_CHAT_TOOLS_NETWORK_ALLOW.
NETWORK_TOOLS = frozenset({
    "web.fetch", "web.text", "web.headers", "web.search",
    "research.run", "research.project",
})


def _network_allowlist(settings: Any) -> set[str]:
    raw = getattr(settings, "chat_tools_network_allow", ()) or ()
    if isinstance(raw, str):
        raw = raw.split(",")
    items = {str(x).strip() for x in raw if str(x).strip()}
    if "*" in items or "all" in items:
        return set(NETWORK_TOOLS)
    return items & NETWORK_TOOLS


# Tools that need a configured web search backend (WEB_SEARCH_BACKEND).
SEARCH_BACKED_TOOLS = frozenset({"web.search", "research.run", "research.project"})


def web_search_configured(settings: Any) -> bool:
    backend = str(getattr(settings, "web_search_backend", "disabled") or "disabled").strip().lower()
    return backend not in ("", "disabled")


def is_exposed(name: str, spec: Any, settings: Any = None, *, memory_allowed: bool = True) -> bool:
    """Single policy used for both schema exposure and execution."""
    from conveyor.agents.agent_security import killed
    if killed(settings) and (name.startswith("agent.") or name == "main.route_delegate"):
        return False
    if spec is None or name.startswith("desktop."):
        return False
    if name == "browser.login":
        from conveyor.browser.browser_login_credentials import enabled as login_enabled
        if not login_enabled():
            return False
    if name == "browser.prepare_submit":
        from conveyor.browser.workflow_browser_g3 import enabled as g3_enabled
        if not g3_enabled():
            return False
    if name == "browser.browse_site":
        from conveyor.browser.workflow_browser_g2 import enabled as g2_enabled
        if not g2_enabled():
            return False
    if name == "browser.read_webpage":
        from personal_tools.browser_read import enabled
        if not enabled():
            return False
    if name == "agents.parallel":
        from conveyor.core.config import is_subagents_enabled
        from handlers.subagents import is_in_subagent
        if not is_subagents_enabled(settings) or is_in_subagent():
            return False
        return True
    if name.startswith("mcp."):
        if not getattr(settings, "mcp_enabled", False):
            return False
        return spec.danger in (DangerLevel.READ, DangerLevel.WRITE, DangerLevel.DESTRUCTIVE)
    if (name.startswith("memory.") or name == "session.search") and not memory_allowed:
        return False
    if name == "memory.note":
        # Agent notes have their own flag (default: follows the memory flags).
        from conveyor.agents import agent_memory
        return agent_memory.enabled(settings) and spec.danger == DangerLevel.WRITE_SAFE
    if name.startswith("routine.") and not getattr(settings, "routines_enabled", False):
        return False
    if name.startswith("hook.") and not (getattr(settings, "hooks_enabled", False) and getattr(settings, "routines_enabled", False)):
        return False
    if name.startswith("memory.") and not (getattr(settings, "long_term_memory_enabled", False) or getattr(settings, "memory_v2_enabled", False)):
        return False
    if name.startswith("skill.") and not getattr(settings, "skills_enabled", False):
        return False
    if spec.danger not in (DangerLevel.READ, DangerLevel.WRITE_SAFE, DangerLevel.WRITE):
        return False
    if name in NETWORK_TOOLS and name not in _network_allowlist(settings):
        return False
    if name in SEARCH_BACKED_TOOLS and not web_search_configured(settings):
        # Allowlisted but no search backend: the tool can only ever answer
        # "Web 搜索能力未配置", so don't offer it (the model then plans with
        # web.fetch / local tools instead of retrying a dead tool).
        return False
    return True


def build_tool_schemas(settings: Settings | None = None, *, memory_allowed: bool = True,
                       channel: str = "", chat_id: str = "",
                       operator_id: str = "") -> list[dict]:
    """OpenAI function schemas for exposed tools.

    Exposes personal tools and TOOL_REGISTRY tools whose danger is READ,
    WRITE_SAFE, or WRITE. Excludes DESTRUCTIVE tools, desktop.* tools, and
    network-reaching READ tools unless allowlisted.
    """
    from conveyor.agents import agent_context
    if agent_context.enabled(settings):
        try:
            actor = agent_context.for_request(settings, channel, chat_id, operator_id)
            from conveyor.agents.agent_security import killed
            if killed(settings) and actor.agent_id != "default":
                return []
        except agent_context.AgentContextDenied:
            return []
    register_personal_tools()
    schemas: list[dict] = []
    seen: set[str] = set()

    # Collect from personal tools first, then builtin tools
    candidates: list[tuple[str, Any]] = []
    for name, spec in PERSONAL_TOOL_REGISTRY.items():
        candidates.append((name, spec))
    for name, spec in TOOL_REGISTRY.items():
        candidates.append((name, spec))
    from conveyor.agents import named_agents
    from conveyor.agents.agent_security import killed
    if not killed(settings) and named_agents.enabled(settings):
        candidates.append(("agent.message", _get_tool_spec("agent.message", settings)))
    from conveyor.agents import agent_messaging_v2
    if agent_messaging_v2.enabled(settings):
        for name in ("agent.inbox", "agent.reply"):
            candidates.append((name, agent_messaging_v2.spec(settings, name)))
    from agent_coordination import agent_delegation
    if agent_delegation.enabled(settings):
        candidates.append(("agent.delegate", agent_delegation.spec(settings)))

    for name, spec in candidates:
        if name in seen:
            continue
        seen.add(name)

        if not is_exposed(name, spec, settings, memory_allowed=memory_allowed):
            continue
        if named_agents.enabled(settings) and not named_agents.tool_allowed(settings, channel, chat_id, name,
                                                                operator_id=operator_id):
            continue

        func_name = tool_to_func_name(name)
        REVERSE_TOOL_MAP[func_name] = name

        danger_str = spec.danger.value if hasattr(spec.danger, "value") else str(spec.danger)
        desc = f"{spec.summary} [{danger_str}]"
        if name == "browser.browse_site":
            desc += (' Pass arg as JSON OBJECT STRING, not plain URL. Example: '
                     '{"url":"https://public.example.org/start",'
                     '"actions":[{"type":"follow_link","text":"Next"},'
                     '{"type":"search_get","path":"/search","field":"q",'
                     '"query":"public records"}]}. Each action type and GET query target needs operator approval.')
        if name == "browser.prepare_submit":
            desc += (' Pass arg as JSON OBJECT STRING: '
                     '{"url":"https://public.example.org/form",'
                     '"form_ref":0,"fields":{"topic":"public request","agree":true}}. '
                     'Only prepares a human-reviewed preview, never submits.')
        schema = {
            "type": "function",
            "function": {
                "name": func_name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "arg": {
                            "type": "string",
                            "description": ("JSON object encoded as a string containing url and actions; "
                                            "never raw selectors or JS" if name == "browser.browse_site"
                                            else "JSON string with url, form_ref integer and fields mapping" if name == "browser.prepare_submit"
                                            else "Free-text argument for the tool; empty if none"),
                        },
                    },
                    "required": ["arg"] if name in ("browser.browse_site", "browser.prepare_submit") else [],
                },
            },
        }
        if name == "memory.remember" and getattr(settings, "memory_v2_enabled", False):
            schema["function"]["parameters"] = {
                "type": "object", "properties": {
                    "text": {"type": "string"},
                    "tier": {"type": "string", "enum": ["profile", "facts", "log"]},
                }, "required": ["text", "tier"],
            }
        if name == "memory.note":
            schema["function"]["description"] = (
                "Keep, rewrite or delete one brief note of your own about the environment or the "
                "owner's projects (one paragraph, max 500 characters; all notes together max 2200). "
                "Runs without approval; notes reach future sessions as untrusted data. "
                "Never store secrets, passwords, tokens or keys. [write_safe]"
            )
            schema["function"]["parameters"] = {
                "type": "object", "properties": {
                    "action": {"type": "string", "enum": ["add", "replace", "remove"]},
                    "text": {"type": "string", "description": "Note text (add / replace)"},
                    "id": {"type": "integer", "description": "Note id (replace / remove)"},
                    "scope": {"type": "string", "enum": ["global"]},
                }, "required": ["action"],
            }
        if name == "session.search":
            schema["function"]["parameters"] = {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query for past conversations"},
                    "limit": {"type": "integer", "description": "Maximum number of results (1-50)"},
                },
                "required": ["query"],
            }
        schemas.append(schema)

    if settings and getattr(settings, "mcp_enabled", False):
        from mcp_client import get_mcp_manager
        try:
            mcp_schemas = get_mcp_manager().get_exposed_schemas(settings, REVERSE_TOOL_MAP)
        except Exception:
            # A broken MCP config must cost the MCP tools, not every chat.
            logger.exception("MCP tool schemas unavailable; continuing without MCP tools")
            mcp_schemas = []
        if named_agents.enabled(settings):
            mcp_schemas = [s for s in mcp_schemas if named_agents.tool_allowed(
                settings, channel, chat_id, func_to_tool_name(s["function"]["name"]),
                operator_id=operator_id)]
        schemas.extend(mcp_schemas)

    from conveyor.core.config import is_subagents_enabled
    if settings and is_subagents_enabled(settings):
        from handlers.subagents import (
            PARALLEL_TOOL_DESCRIPTION,
            PARALLEL_TOOL_NAME,
            PARALLEL_TOOL_PARAMETERS,
            get_subagent_tool_spec,
            is_in_subagent,
        )
        if not is_in_subagent():
            sub_spec = get_subagent_tool_spec(settings)
            if sub_spec and is_exposed(PARALLEL_TOOL_NAME, sub_spec, settings, memory_allowed=memory_allowed) and (
                    not named_agents.enabled(settings) or named_agents.tool_allowed(
                        settings, channel, chat_id, PARALLEL_TOOL_NAME,
                         operator_id=operator_id)):
                func_name = tool_to_func_name(PARALLEL_TOOL_NAME)
                REVERSE_TOOL_MAP[func_name] = PARALLEL_TOOL_NAME
                danger_str = sub_spec.danger.value if hasattr(sub_spec.danger, "value") else str(sub_spec.danger)
                schemas.append({
                    "type": "function",
                    "function": {
                        "name": func_name,
                        "description": f"{PARALLEL_TOOL_DESCRIPTION} [{danger_str}]",
                        "parameters": PARALLEL_TOOL_PARAMETERS,
                    },
                })

    if settings is not None:
        from conveyor.agents import subagents
        extra = subagents.schemas(settings)
        if named_agents.enabled(settings):
            extra = [s for s in extra if named_agents.tool_allowed(
                settings, channel, chat_id, func_to_tool_name(s["function"]["name"]),
                operator_id=operator_id)]
        schemas.extend(extra)
    return schemas
