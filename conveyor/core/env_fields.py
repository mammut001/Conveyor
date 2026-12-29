"""Dataclass fields that read themselves from the environment.

    web_fetch_timeout_seconds: int = number("WEB_FETCH_TIMEOUT_SECONDS", 10)

says in one place which variable a setting comes from, its default and its limits.

A variable that is set but left blank means "off" for a flag, "none" for a list, and
the default for text and numbers. Spaces around a value are ignored.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import field, fields
from typing import Any

from conveyor.core.env_flags import env_flag


def _env_field(default: Any, read: Callable[[], Any]) -> Any:
    return field(default=default, metadata={"read_env": read})


def flag(name: str, default: bool = False) -> Any:
    return _env_field(default, lambda: env_flag(name, default))


def text(*names: str, default: str | None = None, lower: bool = False) -> Any:
    """The first of these variables that is not blank."""
    return _env_field(default, lambda: read_text(*names, default=default, lower=lower))


def number(name: str, default: float, *, low: float | None = None, high: float | None = None) -> Any:
    """An int or a float, as the default is. A value outside the limits becomes the nearest limit."""
    def read() -> float:
        value = read_number(name, default)
        if low is not None:
            value = max(low, value)
        if high is not None:
            value = min(high, value)
        return value

    return _env_field(default, read)


def words(name: str, default: tuple[str, ...] = (), *, lower: bool = False) -> Any:
    """A comma-separated list."""
    return _env_field(default, lambda: read_words(name, default, lower=lower))


def read_text(*names: str, default: Any = None, lower: bool = False) -> Any:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value.lower() if lower else value
    return default


def read_number(name: str, default: float) -> Any:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        return type(default)(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be {'an integer' if isinstance(default, int) else 'a number'}") from exc


def read_words(name: str, default: tuple[str, ...] = (), *, lower: bool = False) -> tuple[str, ...]:
    value = os.getenv(name)
    if value is None:
        return default
    if lower:
        value = value.lower()
    return tuple(word for word in (part.strip() for part in value.split(",")) if word)


def read_env_fields(cls: type) -> dict[str, Any]:
    """The current value of every field of this dataclass that was declared with a function above."""
    return {f.name: f.metadata["read_env"]() for f in fields(cls) if "read_env" in f.metadata}
