"""handlers/route_result.py — the value an intent route produces."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

RouteKind = Literal["deterministic", "hybrid", "llm"]


@dataclass(frozen=True)
class RouteResult:
    kind: RouteKind
    tools: tuple[str, ...] = ()
    tool_items: tuple[tuple[str, str], ...] = ()
    question: str = ""
    arg: str = ""
