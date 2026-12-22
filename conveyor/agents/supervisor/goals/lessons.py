from __future__ import annotations

import logging
from typing import Any

from conveyor.core.redaction import redact_text, truncate

from .constants import (
    MAX_LESSON_CHARS,
    MAX_LESSON_ITEMS,
)

log = logging.getLogger("conveyor.supervisor_goals")

def _store_goal_lessons(settings: Any, goal: dict[str, Any], raw_lessons: Any) -> None:
    """Persist up to 3 short repository lessons when a goal ends as achieved.

    Model output derived from repository content is marked ``source="untrusted"``.
    Duplicates, cap overflows, secret rejections, and storage errors are skipped
    silently (logging a redacted warning) and never fail the goal.
    """
    if not isinstance(raw_lessons, list) or not raw_lessons:
        return
    repo_id = str(goal.get("repo_id") or "").strip()
    if not repo_id:
        return
    try:
        from conveyor.agents import agent_memory
    except Exception:
        return
    if getattr(settings, "agent_notes_enabled", None) is False:
        return
    scope = f"{agent_memory.REPO_PREFIX}{repo_id}"
    if len(raw_lessons) > MAX_LESSON_ITEMS:
        log.warning(
            "goal %s: evaluator returned %d lessons; capping to %d",
            goal.get("id"),
            len(raw_lessons),
            MAX_LESSON_ITEMS,
        )
    seen: set[str] = set()
    count = 0
    for item in raw_lessons:
        if count >= MAX_LESSON_ITEMS:
            break
        if not isinstance(item, str):
            continue
        count += 1
        text = item.strip()
        if not text:
            continue
        if len(text) > MAX_LESSON_CHARS:
            log.warning(
                "goal %s: skipping lesson over %d chars (%d chars): %s",
                goal.get("id"),
                MAX_LESSON_CHARS,
                len(text),
                truncate(redact_text(text), 120),
            )
            continue
        norm = " ".join(text.split())
        if norm in seen:
            continue
        seen.add(norm)
        try:
            agent_memory.add_note(settings, scope, text, source="untrusted")
        except agent_memory.AgentMemoryError as exc:
            log.warning(
                "goal %s: skipping lesson (%s): %s",
                goal.get("id"),
                exc.code,
                truncate(redact_text(text), 120),
            )
        except Exception as exc:
            log.warning(
                "goal %s: failed to store lesson (%s)",
                goal.get("id"),
                type(exc).__name__,
            )
