from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate

from .constants import (
    DECISIONS,
    MAX_NEXT_PROMPT_CHARS,
    MAX_QUESTION_CHARS,
    MAX_REASON_CHARS,
    MAX_SUMMARY_CHARS,
)
from .inputs import (
    _display_title,
)
from .prompts import (
    _build_eval_prompt,
)
from .store import (
    _update_goal,
    _utc_now,
)

log = logging.getLogger("conveyor.supervisor_goals")

def _strip_code_fences(text: str) -> str:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned[3:]
        if cleaned[:4].lower() == "json":
            cleaned = cleaned[4:]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
    return cleaned.strip()


def _parse_decision(raw_output: Any) -> dict[str, Any] | None:
    """Robustly parse the evaluator's JSON object (fences / prose tolerated)."""
    if not isinstance(raw_output, str):
        return None
    text = _strip_code_fences(raw_output)
    start = text.find("{")
    if start < 0:
        return None
    decoder = json.JSONDecoder()
    for candidate in (text[start:], text):
        try:
            obj, _end = decoder.raw_decode(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _normalize_decision(parsed: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        return {
            "decision": "",
            "reason": "",
            "next_prompt": "",
            "question": "",
            "summary": "",
            "round_title": "",
            "lessons": [],
        }
    raw_decision = str(parsed.get("decision") or "").strip().lower()
    if raw_decision not in DECISIONS:
        raw_decision = ""

    def _text(key: str) -> str:
        value = parsed.get(key)
        if value is None:
            return ""
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        return redact_text(value).strip()

    raw_lessons = parsed.get("lessons")
    lessons: list[Any] = list(raw_lessons) if isinstance(raw_lessons, list) else []

    result = {
        "decision": raw_decision,
        "reason": _text("reason"),
        "next_prompt": _text("next_prompt"),
        "question": _text("question"),
        "summary": _text("summary"),
        "round_title": _text("round_title"),
        "lessons": lessons,
    }
    if "_raw_output" in parsed:
        result["_raw_output"] = parsed["_raw_output"]
    return result


def _derive_round_title(
    decision: dict[str, Any],
    iteration: dict[str, Any],
    task: dict[str, Any],
    n: int,
) -> str:
    candidate = str(decision.get("round_title") or "").strip()
    if not candidate:
        raw_summary = str(decision.get("summary") or "").strip()
        if raw_summary and not raw_summary.startswith(f"第 {n} 轮已结束"):
            first_line = raw_summary.splitlines()[0].strip()
            candidate = first_line
    if not candidate:
        prompt_text = str(iteration.get("prompt") or "")
        marker = "本轮要做："
        idx = prompt_text.find(marker)
        if idx >= 0:
            candidate = prompt_text[idx + len(marker):].strip().splitlines()[0].strip()
    if not candidate:
        goal_text = str(task.get("goal") or "").strip()
        if goal_text:
            candidate = goal_text.splitlines()[0].strip()
    if not candidate:
        candidate = f"第 {n} 轮改进"
    return _display_title(candidate)


def _prepare_evaluator_call(
    settings: Any,
    goal: dict[str, Any],
    iterations: list[dict[str, Any]],
    retry_message: str | None = None,
) -> tuple[bool, str, Any, Any, str, int]:
    roles = ags.load_roles(settings)
    coordinator = roles["coordinator"]
    executor = ags.get_executor(settings, "chat")
    ok, reason = executor.available()
    if not ok:
        return False, str(reason or ""), None, None, "", 0
    prompt = _build_eval_prompt(goal, iterations, settings, retry_message=retry_message)
    timeout = max(30, min(int(ags.task_timeout(settings)), 600))
    return True, "", executor, coordinator, prompt, timeout


async def _to_thread(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run a synchronous goal/DB step in a worker thread.

    If the caller task is cancelled while the thread step is in flight, wait for
    it to finish before propagating ``CancelledError`` so ``SupervisorWorkerManager.stop()``
    never returns while SQLite writes are still active.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        while not fut.done():
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                pass
            except BaseException:
                break
        raise


async def _ask_evaluator(
    settings: Any,
    goal: dict[str, Any],
    iterations: list[dict[str, Any]],
    *,
    worktree_path: str,
    repo_path: str,
    task_id: str,
    retry_message: str | None = None,
) -> dict[str, str]:
    """Ask the coordinator chat model for a decision. Never raises."""
    empty = _normalize_decision(None)
    try:
        ok, reason, executor, coordinator, prompt, timeout = await _to_thread(
            _prepare_evaluator_call,
            settings,
            goal,
            iterations,
            retry_message=retry_message,
        )
        if not ok:
            log.warning(
                "goal %s: evaluator chat unavailable: %s",
                goal["id"],
                truncate(redact_text(str(reason or "")), MAX_REASON_CHARS),
            )
            return empty
        ctx = ags.ExecutionContext(
            task_id=task_id,
            repo_path=repo_path,
            worktree_path=worktree_path,
            stage="goal_evaluation",
            metadata={"goal_id": goal["id"]},
        )
        result = await ags._invoke_role_executor(
            executor,
            role=coordinator,
            prompt=prompt,
            worktree_path=worktree_path,
            timeout_seconds=timeout,
            task_id=task_id,
            context=ctx,
        )
    except Exception as exc:
        log.warning("goal %s: evaluator call failed: %s", goal["id"], type(exc).__name__)
        return empty
    if not getattr(result, "success", False):
        safe_error = truncate(redact_text(str(getattr(result, "error", "") or "")), MAX_REASON_CHARS)
        log.warning("goal %s: evaluator returned failure: %s", goal["id"], safe_error)
        return empty
    parsed = _parse_decision(getattr(result, "output", ""))
    if parsed is None:
        log.warning("goal %s: evaluator output was not parsable JSON", goal["id"])
        # Return the actual output for retry logic
        return _normalize_decision({"_raw_output": getattr(result, "output", "")})
    return _normalize_decision(parsed)


def _stage_eval_fields(
    settings: Any,
    goal_id: str,
    *,
    summary: str = "",
    question: str | None = None,
    last_next_prompt: str | None = None,
) -> None:
    """Persist evaluation metadata on the goal row before `_record_decision` commits,
    so `_reapply_decision` has full fidelity if a later write fails."""
    updates: dict[str, Any] = {
        "summary": truncate(redact_text(summary), MAX_SUMMARY_CHARS),
        "updated_at": _utc_now(),
    }
    if question is not None:
        updates["question"] = truncate(redact_text(question), MAX_QUESTION_CHARS)
    if last_next_prompt is not None:
        updates["last_next_prompt"] = truncate(redact_text(last_next_prompt), MAX_NEXT_PROMPT_CHARS)
    _update_goal(settings, goal_id, **updates)


def _completion_is_current(settings: Any, task_id: str) -> bool:
    """A finished task can certify a goal only while its accepted snapshot matches."""
    if not task_id:
        return False
    try:
        task = ags.get_task(settings, task_id)
        if not task or task.get("state") != "completed":
            return False
        acceptance = ags.effective_acceptance(settings, task_id)
        if not acceptance or acceptance.get("passed") is not True:
            return False
        if (acceptance.get("evidence_source") != "operator_validation+independent_review"
                or acceptance.get("provenance_verified") is not True):
            return False
        checks = acceptance.get("executed_checks")
        return bool(isinstance(checks, list) and checks and all(
            isinstance(check, dict) and check.get("passed") is True
            and bool(check.get("execution_id"))
            and check.get("target_sha") == acceptance.get("sha")
            and check.get("target_fingerprint") == acceptance.get("fingerprint")
            for check in checks
        ))
    except Exception:
        log.exception("goal completion acceptance check failed for task %s", task_id)
        return False
