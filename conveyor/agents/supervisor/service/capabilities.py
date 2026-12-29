from __future__ import annotations

import logging
import os
import socket
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate

from .common import (
    _UI_EXPOSED_EXECUTORS,
    require_enabled,
)

log = logging.getLogger("conveyor.supervisor_service")

# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------

def _source_hostname() -> str:
    try:
        host = socket.gethostname().strip()
        if host:
            return host
    except Exception:
        pass
    try:
        return os.uname().nodename.strip() or "unknown"
    except Exception:
        return "unknown"


def get_capabilities(settings: Any) -> dict[str, Any]:
    require_enabled(settings)
    from runner.chat_client import config_from_settings

    roles_cfg = ags.load_roles(settings)
    role_sources = ags.role_executor_sources(settings)
    chat_cfg = config_from_settings(settings)
    coord_role = roles_cfg["coordinator"]
    coord_ok, coord_reason = ags.get_executor(settings, coord_role.executor).available()
    coord_model = (
        chat_cfg.model
        if (coord_role.executor == "chat" and chat_cfg is not None)
        else (coord_role.model or None)
    )

    roles_out: dict[str, Any] = {}
    for role_name in ("analyst", "implementer", "reviewer"):
        rc = roles_cfg[role_name]
        ok, reason = ags.get_executor(settings, rc.executor).available()
        entry: dict[str, Any] = {
            "executor": rc.executor,
            "model": rc.model or None,
            "location": rc.location,
            "available": bool(ok),
            # True when no operator configuration named this executor and the
            # server picked the first usable one for the owner.
            "auto_selected": role_sources.get(role_name) == "auto",
        }
        if not ok and reason:
            entry["reason"] = redact_text(reason)
        roles_out[role_name] = entry

    executors_out: list[dict[str, Any]] = []
    for exec_name, label in _UI_EXPOSED_EXECUTORS:
        adapter = ags.get_executor(settings, exec_name)
        ok, reason = adapter.available()
        item: dict[str, Any] = {
            "name": exec_name,
            "label": label,
            "available": bool(ok),
        }
        if not ok and reason:
            item["reason"] = redact_text(reason)
        executors_out.append(item)

    host = _source_hostname()
    coordinator_info: dict[str, Any] = {
        "executor": coord_role.executor,
        "model": coord_model,
        "available": bool(coord_ok),
    }
    if not coord_ok and coord_reason:
        coordinator_info["reason"] = redact_text(coord_reason)

    return {
        "enabled": True,
        "coordinator": coordinator_info,
        "roles": roles_out,
        "executors": executors_out,
        "missing_search_tools": ags.missing_search_tools(settings) if any(
            e["name"] == "pi" and e.get("available") for e in executors_out
        ) else [],
        "deployment": {
            "configured": False,
            "can_start": False,
            "reason": "这台机器上还没有配置远程执行节点。",
            "source_machine": host,
        },
        "source_machine": host,
    }
