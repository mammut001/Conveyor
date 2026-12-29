"""LLM fallback classification for ambiguous chat intents."""

from __future__ import annotations

import json
import logging
from typing import Any

from .detection import (
    MAX_DURATION_MINUTES,
    MIN_DURATION_MINUTES,
    Intent,
    _AMBIGUOUS_INTENT_HINT_RE,
    _GITHUB_RE,
    _clean_project_candidate,
    _is_clear_negative,
    detect_intent,
)

logger = logging.getLogger("conveyor.agents.chat_intents")

def _parse_model_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`").lstrip()
        if raw.startswith("json"):
            raw = raw[4:].lstrip()
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("expected JSON object")
    return parsed


async def classify_intent(
    text: str,
    settings: Any,
    *,
    model: Any = None,
) -> Intent | None:
    """Detect intent deterministically, falling back to chat-tier LLM only when ambiguous."""
    direct = detect_intent(text)
    if direct is not None:
        return direct

    raw = (text or "").strip()
    if not raw or raw.startswith("/") or _is_clear_negative(raw):
        return None
    if not _AMBIGUOUS_INTENT_HINT_RE.search(raw):
        return None

    if model is None:
        from dataclasses import replace
        from runner.chat_client import complete_chat, config_from_settings

        cfg = config_from_settings(settings)
        if cfg is None:
            return None

        async def model(messages: list[dict[str, str]]) -> dict[str, Any]:
            return await complete_chat(
                replace(cfg, max_tokens=min(cfg.max_tokens, 200), timeout=min(cfg.timeout, 10)),
                messages,
                tools=None,
            )

    prompt = [
        {
            "role": "system",
            "content": (
                "Classify the owner's web chat message into ONE JSON object and output JSON ONLY:\n"
                '{"intent": "create_project" | "start_timed_goal" | null, '
                '"project_name": string | null, '
                '"duration_minutes": integer | null, '
                '"goal_text": string}\n'
                "Rules:\n"
                "- Return intent=null for questions, past tense, negations, or unrelated chat.\n"
                "- For create_project: extract project_name if explicitly named, else null.\n"
                "- For start_timed_goal: duration_minutes must be an integer between 30 and 1440 (default 60 if hours implied without number? No, return null if no time duration is requested); goal_text is the goal portion.\n"
                "- Output strict JSON only, no markdown commentary."
            ),
        },
        {"role": "user", "content": raw},
    ]

    try:
        answer = await model(prompt)
        content = answer.get("content") if isinstance(answer, dict) else None
        if not isinstance(content, str):
            return None
        data = _parse_model_json(content)
    except Exception:
        logger.debug("Chat intent model classification failed or returned invalid JSON", exc_info=True)
        return None

    kind = data.get("intent")
    if kind not in ("create_project", "start_timed_goal"):
        return None

    proj = data.get("project_name")
    project_name = _clean_project_candidate(proj) if isinstance(proj, str) else None
    mentions_github = bool(_GITHUB_RE.search(raw))

    if kind == "create_project":
        return Intent(
            kind="create_project",
            project_name=project_name,
            duration_minutes=None,
            goal_text="",
            mentions_github=mentions_github,
        )

    dur = data.get("duration_minutes")
    if type(dur) is not int or dur < MIN_DURATION_MINUTES or dur > MAX_DURATION_MINUTES:
        return None
    goal_text = data.get("goal_text") if isinstance(data.get("goal_text"), str) else ""
    return Intent(
        kind="start_timed_goal",
        project_name=project_name,
        duration_minutes=dur,
        original_duration_minutes=None,
        goal_text=goal_text.strip(),
        mentions_github=mentions_github,
    )
