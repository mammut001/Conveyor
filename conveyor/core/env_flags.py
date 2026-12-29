from __future__ import annotations

import os
from collections.abc import Mapping

TRUE_WORDS = frozenset({"1", "true", "yes", "on"})


def is_true(value: object) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() in TRUE_WORDS


def env_flag(
    name: str,
    default: bool = False,
    env: Mapping[str, str] | None = None,
) -> bool:
    source = os.environ if env is None else env
    value = source.get(name)
    if value is None:
        return default
    return is_true(value)
