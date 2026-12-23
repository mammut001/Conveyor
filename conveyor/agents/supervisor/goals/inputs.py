from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any, Callable

from conveyor.core.redaction import redact_text, truncate

from .constants import (
    DEFAULT_MAX_ITERATIONS,
    GOAL_MODES,
    GOAL_MODE_OUTCOME,
    MAX_DURATION_MINUTES,
    MAX_MAX_ITERATIONS,
    MAX_OUTCOME_CHARS,
    MAX_TITLE_CHARS,
    MIN_DURATION_MINUTES,
    MIN_MAX_ITERATIONS,
    TITLE_ELLIPSIS,
)
from .store import (
    _service_error,
)

log = logging.getLogger("conveyor.supervisor_goals")

def _clamp_duration_minutes(raw: Any) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"持续时间必须是 {MIN_DURATION_MINUTES} 到 {MAX_DURATION_MINUTES} 之间的整数（分钟）",
            code="invalid_duration",
        )
    if isinstance(raw, float) and not raw.is_integer():
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"持续时间必须是 {MIN_DURATION_MINUTES} 到 {MAX_DURATION_MINUTES} 之间的整数（分钟）",
            code="invalid_duration",
        )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"持续时间必须是 {MIN_DURATION_MINUTES} 到 {MAX_DURATION_MINUTES} 之间的整数（分钟）",
            code="invalid_duration",
        )
    if value < MIN_DURATION_MINUTES or value > MAX_DURATION_MINUTES:
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"持续时间必须在 {MIN_DURATION_MINUTES} 到 {MAX_DURATION_MINUTES} 分钟之间（最长 24 小时）",
            code="invalid_duration",
        )
    return value


def _clean_mode(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return GOAL_MODE_OUTCOME
    mode = str(raw).strip().lower()
    if mode not in GOAL_MODES:
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            "目标运行模式无效，只支持达标即停或持续改进",
            code="invalid_mode",
        )
    return mode


def _clamp_max_iterations(raw: Any) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_MAX_ITERATIONS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"max_iterations must be an integer between {MIN_MAX_ITERATIONS} and {MAX_MAX_ITERATIONS}",
            code="invalid_max_iterations",
        )
    return max(MIN_MAX_ITERATIONS, min(MAX_MAX_ITERATIONS, value))


def _clean_outcome(raw: Any) -> str:
    if not isinstance(raw, str):
        raise _service_error(HTTPStatus.BAD_REQUEST, "outcome is required", code="invalid_outcome")
    outcome = raw.strip()
    if not outcome:
        raise _service_error(HTTPStatus.BAD_REQUEST, "outcome is required", code="invalid_outcome")
    if len(outcome) > MAX_OUTCOME_CHARS:
        raise _service_error(
            HTTPStatus.BAD_REQUEST,
            f"outcome must be 1-{MAX_OUTCOME_CHARS} characters",
            code="invalid_outcome",
        )
    if any(ch in outcome for ch in ("\x00",)):
        raise _service_error(HTTPStatus.BAD_REQUEST, "outcome contains invalid characters", code="invalid_outcome")
    return outcome


def _display_title(text: str) -> str:
    """One-line title: whitespace collapsed, cut at `MAX_TITLE_CHARS` with 「…」.

    Never the `...[truncated]` marker from `truncate()` (an 81-character single-line
    outcome used to collapse into nothing but that marker).
    """
    collapsed = " ".join(redact_text(str(text or "")).split())
    if len(collapsed) > MAX_TITLE_CHARS:
        return collapsed[:MAX_TITLE_CHARS] + TITLE_ELLIPSIS
    return collapsed


def _title_from_outcome(outcome: str) -> str:
    """Title = first non-empty line of the outcome (whitespace collapsed)."""
    raw = str(outcome or "")
    for line in raw.splitlines():
        title = _display_title(line)
        if title:
            return title
    return _display_title(raw)


def _clean_title(raw: Any, outcome: str) -> str:
    if raw is None:
        return _title_from_outcome(outcome)
    if not isinstance(raw, str):
        raise _service_error(HTTPStatus.BAD_REQUEST, "title must be a string", code="invalid_title")
    cleaned = raw.strip()
    if not cleaned:
        return _title_from_outcome(outcome)
    return _display_title(cleaned)
