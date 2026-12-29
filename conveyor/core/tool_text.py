"""Tool names, arguments and results as the chat model sees them."""
from __future__ import annotations

import json
import re
from typing import Any

from conveyor.core.redaction import redact_text

# Function name -> tool name, for names the "__" rule cannot reverse. Callers
# add to this one dict; never replace it.
REVERSE_TOOL_MAP: dict[str, str] = {}


def tool_to_func_name(tool_name: str) -> str:
    """Map tool name to OpenAI function name matching ^[a-zA-Z0-9_-]{1,64}$."""
    return tool_name.replace(".", "__")


def func_to_tool_name(func_name: str) -> str:
    """Reverse map OpenAI function name to original tool name."""
    return REVERSE_TOOL_MAP.get(func_name, func_name.replace("__", "."))


def format_tool_result(tool_name: str, raw_res: Any, max_len: int = 4000) -> str:
    """Format, redact, truncate, and wrap tool result as untrusted XML."""
    raw_str = redact_text(str(raw_res or ""))
    truncated = raw_str[:max_len] if len(raw_str) > max_len else raw_str
    # Any closing-tag spelling ("</ tool-result>", "</tool-result x>") must not end the block.
    neutralized = re.sub(r"<\s*/\s*tool-result\s*>", "&lt;/tool-result&gt;", truncated, flags=re.IGNORECASE)
    neutralized = re.sub(r"<\s*/\s*tool-result", "&lt;/tool-result", neutralized, flags=re.IGNORECASE)
    return f'<tool-result name="{tool_name}" untrusted="true">\n{neutralized}\n</tool-result>'


def parse_tool_arg(raw_args: Any) -> str:
    """The ``arg`` string of a tool call, or "" when there is none."""
    if isinstance(raw_args, dict):
        val = raw_args.get("arg", "")
        return str(val) if val is not None else ""
    if isinstance(raw_args, str):
        trimmed = raw_args.strip()
        if not trimmed:
            return ""
        try:
            parsed = json.loads(trimmed)
            if isinstance(parsed, dict):
                val = parsed.get("arg", "")
                return str(val) if val is not None else ""
        except (json.JSONDecodeError, ValueError):
            return ""
    return ""
