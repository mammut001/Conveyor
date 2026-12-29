"""Config file section IO helpers for the intent decider."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping

from conveyor.core import provider_config

logger = logging.getLogger("conveyor.agents.intent_decider")


def _safe_config_path(settings: Any) -> Path | None:
    if settings is None or not getattr(settings, "codex_memory_root", None):
        return None
    try:
        return provider_config.config_path(settings)
    except Exception:
        return None


def _parse_config_sections(text: str) -> dict[str, dict[str, str]]:
    """Parse every ``[section]`` of the simple TOML file into ``{section: {key: value}}``."""
    sections: dict[str, dict[str, str]] = {}
    section = ""
    for line in text.splitlines():
        sec_match = provider_config._SECTION_RE.match(line)
        if sec_match:
            section = sec_match.group(1).strip()
            continue
        if not section:
            continue
        assign = provider_config._ASSIGNMENT_RE.match(line)
        if not assign:
            continue
        key, raw = assign.groups()
        sections.setdefault(section, {})[key] = provider_config._decode_toml_string(raw)
    return sections


def _replace_config_section(text: str, section: str, values: Mapping[str, str]) -> str:
    """Return ``text`` with ``section`` rewritten from ``values``; other sections stay."""
    output: list[str] = []
    current = ""
    skip_section = False
    for line in text.splitlines():
        sec_match = provider_config._SECTION_RE.match(line)
        if sec_match:
            current = sec_match.group(1).strip()
            skip_section = current == section
            if skip_section:
                continue
        if skip_section:
            continue
        output.append(line)

    remainder = "\n".join(output).strip()
    block_lines = [f"[{section}]"]
    block_lines += [f"{key} = {provider_config._toml_string(str(value))}" for key, value in values.items()]
    block = "\n".join(block_lines)
    if remainder:
        return remainder + "\n\n" + block + "\n"
    return block + "\n"


def _write_config_section(path: Path, section: str, values: Mapping[str, str]) -> bool:
    """Atomically write one section; an unchanged rewrite leaves the file alone."""
    try:
        existing = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    except OSError:
        return False
    updated = _replace_config_section(existing, section, values)
    if updated == existing:
        return False
    try:
        provider_config._atomic_write(path, updated)
    except OSError:
        logger.warning("intent_decider config write failed section=%s", section)
        return False
    return True


def _read_stored_section(settings: Any) -> dict[str, str]:
    path = _safe_config_path(settings)
    if path is None or not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    return dict(_parse_config_sections(text).get("intent_decider", {}))


def _replace_intent_decider_section(text: str, values: dict[str, str]) -> str:
    return _replace_config_section(
        text,
        "intent_decider",
        {
            "provider": values["provider"],
            "endpoint": values["endpoint"],
            "model": values["model"],
            "secret_name": values["secret_name"],
        },
    )
