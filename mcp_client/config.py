"""mcp_client/config.py — Configuration loading and validation for MCP servers."""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from conveyor.core.atomic_file import write_text_atomic
from mcp_client.types import ServerConfig
from mcp_client.toml_support import parse_toml, normalize_toml_server, strict_server

logger = logging.getLogger("conveyor.mcp.config")

SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_SERVERS = 20


def clean_target(server: ServerConfig) -> str:
    """Format safe target description without secrets or query parameters."""
    if server.transport == "stdio":
        if not server.command:
            return "stdio"
        cmd_name = Path(server.command).name
        n_args = len(server.args)
        arg_str = f"{n_args} arg" if n_args == 1 else f"{n_args} args"
        return f"{cmd_name} ({arg_str})"
    elif server.transport == "http":
        if not server.url:
            return "http"
        try:
            parsed = urlsplit(server.url)
            hostname = parsed.hostname or ""
            netloc = f"{hostname}:{parsed.port}" if parsed.port else hostname
            return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
        except Exception:
            return server.url
    return ""


class _Invalid(Exception):
    """A server entry breaks a rule; the message is what the owner reads."""


def _strings(raw: dict, key: str) -> list[str]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _Invalid(f"'{key}' must be a list of strings")
    return list(value)


def _mapping(raw: dict, key: str) -> dict[str, str]:
    value = raw.get(key, {})
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise _Invalid(f"'{key}' must be a mapping of string to string")
    return dict(value)


def _from_env(raw: dict, key: str) -> dict[str, str]:
    """Names of variables of this process. Only MCP_* may be handed to a server."""
    value = _mapping(raw, key)
    for name, variable in value.items():
        if not variable.startswith("MCP_"):
            raise _Invalid(f"{key} '{name}' references invalid env var '{variable}': must start with MCP_")
    return value


def _integer(raw: dict, key: str, default: int, low: int, high: int) -> int:
    value = raw.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise _Invalid(f"'{key}' must be an integer between {low} and {high}")
    return value


def _switch(raw: dict, key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise _Invalid(f"'{key}' must be a boolean")
    return value


def validate_server(name: str, raw: dict, index: int) -> ServerConfig:
    """Validate a single server dictionary. Returns ServerConfig with validation_error if invalid."""
    # What an invalid entry still shows about itself; everything else keeps its default.
    shown: dict[str, Any] = {"name": name, "transport": "stdio"}
    try:
        if index >= MAX_SERVERS:
            if isinstance(raw, dict):
                shown["transport"] = raw.get("transport", "stdio")
            raise _Invalid(f"Maximum {MAX_SERVERS} servers limit exceeded")
        if not isinstance(raw, dict):
            raise _Invalid("Server definition must be a JSON object")
        transport = raw.get("transport")
        shown["transport"] = str(transport or "stdio")
        if not SERVER_NAME_RE.match(name):
            raise _Invalid(f"Invalid server name '{name}': must match ^[a-z0-9][a-z0-9_-]{{0,31}}$")
        if transport == "stdio":
            command = raw.get("command")
            if not isinstance(command, str) or not os.path.isabs(command):
                raise _Invalid("stdio transport requires an absolute 'command' path")
            shown["command"] = command
            shown["args"] = _strings(raw, "args")
            if not isinstance(raw.get("cwd"), str | None):
                raise _Invalid("'cwd' must be a string")
            shown["cwd"] = raw.get("cwd")
        elif transport == "http":
            url = raw.get("url")
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                raise _Invalid("http transport requires a URL starting with http:// or https://")
            shown["url"] = url
        else:
            raise _Invalid(f"Invalid transport '{transport}': must be 'stdio' or 'http'")
        if "allow_tools" not in raw:
            raise _Invalid("'allow_tools' is required (list of strings or ['*'])")
        shown["allow_tools"] = _strings(raw, "allow_tools")
        read_only_tools = _strings(raw, "read_only_tools")
        if "*" in read_only_tools:
            raise _Invalid("'read_only_tools' cannot contain '*' wildcard")
        shown["read_only_tools"] = read_only_tools
        rest = {
            "env": _mapping(raw, "env"),
            "env_from": _from_env(raw, "env_from"),
            "headers": _mapping(raw, "headers"),
            "headers_from": _from_env(raw, "headers_from"),
            "timeout_seconds": _integer(raw, "timeout_seconds", 30, 1, 120),
            "max_output_chars": _integer(raw, "max_output_chars", 4000, 200, 20000),
            "enabled": _switch(raw, "enabled", True),
            "trust_read_only_hint": _switch(raw, "trust_read_only_hint", False),
        }
    except _Invalid as exc:
        return ServerConfig(**shown, validation_error=str(exc))
    return ServerConfig(**shown, **rest)


def load_mcp_servers(config_path: Path) -> tuple[dict[str, ServerConfig], str | None]:
    """Load and validate MCP servers from JSON or TOML configuration.

    Returns (servers_dict, file_error).
    If file is missing: returns ({}, None).
    If file has syntax or schema error: logs error and returns (servers_dict, error_message).
    """
    if not config_path.is_file():
        return {}, None

    try:
        raw_text = config_path.read_text(encoding="utf-8")
        is_toml = config_path.suffix.lower() == ".toml"
        data = parse_toml(raw_text) if is_toml else json.loads(raw_text)
    except Exception as exc:
        err_msg = "Invalid MCP TOML syntax" if config_path.suffix.lower() == ".toml" else f"Failed to parse MCP config JSON file: {exc}"
        logger.error(err_msg)
        return {}, err_msg

    if not isinstance(data, dict):
        err_msg = "MCP config root must be a JSON object"
        logger.error(err_msg)
        return {}, err_msg

    raw_servers = data.get("servers", {})
    if not isinstance(raw_servers, dict):
        err_msg = "MCP config 'servers' field must be a JSON object"
        logger.error(err_msg)
        return {}, err_msg

    servers: dict[str, ServerConfig] = {}
    for idx, (name, raw_cfg) in enumerate(raw_servers.items()):
        levels: dict[str, str] = {}
        if config_path.suffix.lower() == ".toml":
            try:
                raw_cfg, levels = normalize_toml_server(str(name), raw_cfg)
            except ValueError as exc:
                # raw_cfg may not even be a table ("notes = \"oops\""); this
                # handler must not raise, or one typo breaks every tool chat.
                transport = raw_cfg.get("transport", "stdio") if isinstance(raw_cfg, dict) else "stdio"
                servers[str(name)] = ServerConfig(name=str(name), transport=str(transport), validation_error=str(exc))
                continue
        cfg = validate_server(str(name), raw_cfg, idx)
        servers[cfg.name] = strict_server(cfg, levels) if config_path.suffix.lower() == ".toml" else cfg

    return servers, None


def state_file_path(memory_root: Path) -> Path:
    return memory_root / "mcp_state.json"


def load_disabled_servers(memory_root: Path) -> set[str]:
    """Read set of server names explicitly disabled by operator via Web UI."""
    path = state_file_path(memory_root)
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("disabled"), list):
            return {str(x) for x in data["disabled"]}
    except Exception:
        logger.warning("Failed to parse %s; treating disabled set as empty", path)
    return set()


def save_disabled_servers(memory_root: Path, disabled: set[str]) -> None:
    """Save disabled server names to 0600 state file atomically."""
    path = state_file_path(memory_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps({"disabled": sorted(disabled)}, indent=2)
    write_text_atomic(path, content, mode=0o600)


def is_server_effective_enabled(server: ServerConfig, disabled_set: set[str]) -> bool:
    """Server is effectively enabled if enabled in config, not in disabled state, and valid."""
    return server.enabled and (server.name not in disabled_set) and (server.validation_error is None)
