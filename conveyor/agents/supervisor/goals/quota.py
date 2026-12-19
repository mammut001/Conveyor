from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import agent_supervisor_pool as worker_pool
from conveyor.agents import supervisor_service as svc
from conveyor.agents import worker_usage
from conveyor.agents import workers

from .constants import (
    DECISION_CONTINUE,
    DECISION_GIVE_UP,
    DEFAULT_QUOTA_PAUSE_MINUTES,
    GOAL_EXHAUSTED,
    GOAL_RUNNING,
    GOAL_WAITING_QUOTA,
    QUOTA_EXCEEDED_DEADLINE_SUMMARY,
    STOP_REASON_QUOTA,
)
from .lifecycle import (
    _finish_deadline,
    _finish_goal,
    _waiting_quota_goals,
)
from .store import (
    _clear_iteration_for_retry,
    _connect,
    _deadline_passed,
    _format_utc,
    _parse_utc,
    _utc_now,
)
from . import store

log = logging.getLogger("conveyor.supervisor_goals")

# Executions the Supervisor runs itself (repo checks), not a model executor.
# Their error text is command output: tracebacks and random worktree paths
# ("sup-<ms-timestamp>-<hex>"), which must never be read as a quota message.
NON_PROVIDER_EXECUTORS = frozenset({"operator-validation"})


def _task_failure_texts(
    settings: Any, task: dict[str, Any], *, provider_only: bool = False
) -> list[str]:
    """Texts that may explain a failed round.

    ``provider_only`` keeps only what a model executor itself reported (the task
    error plus its executions' errors, minus the Supervisor's own repo checks).
    Repo check output and reviewer issues quote tracebacks and random paths, so
    they are not evidence about the model's quota.
    """
    texts: list[str] = []
    err = str(task.get("error") or "").strip()
    if err:
        texts.append(err)
    task_id = str(task.get("id") or "")
    if task_id:
        try:
            for ex in ags.list_executions(settings, task_id=task_id, limit=10):
                if provider_only and str(ex.get("executor") or "") in NON_PROVIDER_EXECUTORS:
                    continue
                for key in ("error", "error_message", "stderr"):
                    val = str(ex.get(key) or "").strip()
                    if val:
                        texts.append(val)
        except Exception:
            pass
        if provider_only:
            return texts
        try:
            acc = ags.latest_acceptance(settings, task_id)
            if isinstance(acc, dict):
                issues = acc.get("issues")
                if issues is None and isinstance(acc.get("issues_json"), str):
                    try:
                        decoded = json.loads(acc["issues_json"])
                        issues = decoded if isinstance(decoded, list) else []
                    except Exception:
                        issues = []
                if isinstance(issues, list):
                    for item in issues:
                        s = str(item or "").strip()
                        if s:
                            texts.append(s)
        except Exception:
            pass
    return texts


def _load_workers_state_for_clock(settings: Any) -> dict[str, Any]:
    """Read workers state, preferring raw JSON file so patched `store._now()` comparisons stay accurate."""
    try:
        state = workers.load_workers_state(settings)
    except Exception:
        state = {}
    try:
        state_path = workers.get_state_path(settings)
        if state_path.is_file():
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(state)
                if isinstance(raw.get("cooling"), dict):
                    merged["cooling"] = raw["cooling"]
                if isinstance(raw.get("thresholds"), dict):
                    merged["thresholds"] = raw["thresholds"]
                if isinstance(raw.get("enabled"), list):
                    merged["enabled"] = raw["enabled"]
                return merged
    except Exception:
        pass
    return state


def _has_cooling_or_over_threshold_worker(settings: Any, now_ts: float) -> bool:
    state = _load_workers_state_for_clock(settings)
    cooling = state.get("cooling") or {}
    if isinstance(cooling, dict):
        for entry in cooling.values():
            if not isinstance(entry, dict):
                continue
            try:
                if float(entry.get("reset_at") or 0) > now_ts:
                    return True
            except (TypeError, ValueError):
                continue
    thresholds = state.get("thresholds") or {}
    enabled = state.get("enabled") or worker_usage.USAGE_WORKER_IDS
    for wid in enabled:
        try:
            raw_thresh = thresholds.get(str(wid)) if isinstance(thresholds, dict) else None
            threshold = int(raw_thresh) if raw_thresh is not None else 100
            usage = worker_usage.get_usage(str(wid))
            if workers.usage_over_threshold(usage, threshold, now_ts):
                return True
        except Exception:
            continue
    return False


def _is_quota_failure(settings: Any, task: dict[str, Any]) -> bool:
    """Whether a failed round failed because the model pool is out of quota.

    Quota is a fact about the pool, so it is only inferred from structured pool
    signals (the pool's own markers, cooling / over-threshold workers) or from a
    provider's own quota message. Arbitrary failure text — repo check output,
    tracebacks, paths — is never enough.
    """
    task_state = str(task.get("state") or "")
    if task_state not in ("failed", "blocked"):
        return False
    texts = _task_failure_texts(settings, task)
    if not texts:
        return False
    now_ts = store._now().timestamp()
    for text in texts:
        # Structured pool signals: the pool writes these itself, so they cannot
        # show up by accident inside a check output or a random worktree path.
        if worker_pool.ALL_QUOTA_PREFIX in text:
            return True
        if "冷却中" in text or "用量阈值" in text or "over_threshold" in text:
            return True
        if worker_pool.NO_WORKER_REASON in text and _has_cooling_or_over_threshold_worker(settings, now_ts):
            return True
    # A provider quota message is only read from what a model executor itself
    # reported. `workers.classify_failure` is a blunt keyword match (its bare
    # `429` also sits inside `sup-<ms-timestamp>-<hex>` worktree names and
    # timestamps), so running it over repo-check output would pause a healthy
    # goal as if the pool were out of quota.
    for text in _task_failure_texts(settings, task, provider_only=True):
        if workers.classify_failure(text) is not None:
            return True
    return False


def _earliest_quota_reset(settings: Any, task: dict[str, Any]) -> datetime:
    now_dt = store._now()
    now_ts = now_dt.timestamp()
    candidates: list[float] = []

    state = _load_workers_state_for_clock(settings)
    cooling = state.get("cooling") or {}
    if isinstance(cooling, dict):
        for entry in cooling.values():
            if not isinstance(entry, dict):
                continue
            try:
                reset_ts = float(entry.get("reset_at") or 0)
            except (TypeError, ValueError):
                continue
            if reset_ts > now_ts:
                candidates.append(reset_ts)

    for text in _task_failure_texts(settings, task, provider_only=True):
        parsed_sec = workers.parse_reset_seconds(text)
        if parsed_sec is not None and parsed_sec > 0:
            candidates.append(now_ts + float(parsed_sec))

    thresholds = state.get("thresholds") or {}
    enabled = state.get("enabled") or worker_usage.USAGE_WORKER_IDS
    for wid in enabled:
        try:
            usage = worker_usage.get_usage(str(wid))
            raw_thresh = thresholds.get(str(wid)) if isinstance(thresholds, dict) else None
            threshold = int(raw_thresh) if raw_thresh is not None else None
            for window in (usage or {}).get("windows") or []:
                reset_raw = window.get("resets_at")
                if not isinstance(reset_raw, (int, float)) or isinstance(reset_raw, bool):
                    continue
                if float(reset_raw) <= now_ts:
                    continue
                used = window.get("used_percent")
                if threshold is not None and isinstance(used, (int, float)) and used < threshold:
                    continue
                candidates.append(float(reset_raw))
        except Exception:
            continue

    if candidates:
        return datetime.fromtimestamp(min(candidates), tz=timezone.utc)
    return now_dt + timedelta(minutes=DEFAULT_QUOTA_PAUSE_MINUTES)


def _format_relative_resume_zh(resume_dt: datetime, *, now: datetime | None = None) -> str:
    """Server-safe relative pause summary for `waiting_quota` (never uses server clock HH:MM)."""
    ref = now or store._now()
    seconds = max(0.0, (resume_dt - ref).total_seconds())
    minutes = max(1, int(round(seconds / 60.0))) if seconds > 0 else 0
    if minutes <= 0:
        return "模型额度暂时用完，稍后会自动继续。"
    if minutes < 60:
        return f"模型额度暂时用完，大约 {minutes} 分钟后自动继续。"
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return f"模型额度暂时用完，大约 {hours} 小时后自动继续。"
    return f"模型额度暂时用完，大约 {hours} 小时 {rem} 分后自动继续。"


def _resume_waiting_quota_goal(settings: Any, goal_id: str) -> bool:
    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """UPDATE supervisor_goals
               SET state = ?, resume_at = NULL, updated_at = ?
               WHERE id = ? AND state = ?""",
            (GOAL_RUNNING, now, goal_id, GOAL_WAITING_QUOTA),
        )
        resumed = cur.rowcount == 1
        if resumed:
            conn.commit()
        else:
            conn.rollback()
        return resumed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _resume_due_waiting_quota(settings: Any) -> list[str]:
    """Check every `waiting_quota` goal and resume those whose pause is due.

    Driven directly by each tick of the existing goal loop
    (`SupervisorWorkerManager` → `advance_goals`, every 0.5 s) using the
    persisted `resume_at` column, so a pause survives a server restart with
    nothing extra to recreate.

    - deadline already passed → finish with `stop_reason='deadline'`;
    - `resume_at` reached (or missing) → back to `running`, the next tick
      re-dispatches the same round (its task id was cleared when it paused);
    - otherwise the goal keeps waiting; its id is returned.
    """
    if settings is None or not svc.is_enabled(settings):
        return []
    pending: list[str] = []
    for goal in _waiting_quota_goals(settings):
        goal_id = str(goal["id"])
        if _deadline_passed(goal):
            _finish_deadline(settings, goal)
            continue
        resume_dt = _parse_utc(goal.get("resume_at"))
        if resume_dt is None or store._now() >= resume_dt:
            if _resume_waiting_quota_goal(settings, goal_id):
                log.info("goal %s: resumed from waiting_quota", goal_id)
        else:
            pending.append(goal_id)
    return pending


def _maybe_handle_quota_failure(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    iteration: dict[str, Any],
    iterations: list[dict[str, Any]],
    task: dict[str, Any],
) -> bool:
    goal_id = str(goal["id"])
    n = int(iteration["n"])
    fresh_goal = store._get_goal_row(settings, goal_id)
    if fresh_goal["state"] != GOAL_RUNNING:
        # Stopped / answered meanwhile: the normal evaluation path records that the
        # round's result was discarded (and keeps the round's task id for the diff).
        return False
    task_id = str(iteration.get("task_id") or "")
    fresh_task = (ags.get_task(settings, task_id) if task_id else None) or task
    if not _is_quota_failure(settings, fresh_task):
        return False

    if _deadline_passed(fresh_goal):
        store._record_decision(
            settings,
            goal_id,
            n,
            decision=DECISION_CONTINUE,
            reason="已到截止时间",
            task_state=str(fresh_task.get("state") or ""),
            passed=False,
        )
        _finish_deadline(settings, fresh_goal, store._iterations(settings, goal_id))
        return True

    resume_dt = _earliest_quota_reset(settings, fresh_task)
    deadline_dt = _parse_utc(fresh_goal.get("deadline_at"))
    if deadline_dt is not None and resume_dt >= deadline_dt:
        store._record_decision(
            settings,
            goal_id,
            n,
            decision=DECISION_GIVE_UP,
            reason="模型额度用完，下次可用时间已超过截止时间",
            task_state=str(fresh_task.get("state") or ""),
            passed=False,
        )
        _finish_goal(
            settings,
            fresh_goal,
            GOAL_EXHAUSTED,
            summary=QUOTA_EXCEEDED_DEADLINE_SUMMARY,
            stop_reason=STOP_REASON_QUOTA,
        )
        return True

    # Pause without burning a round. Only a goal that is still `running` may move
    # to `waiting_quota` (never overwrite a stop the owner just made).
    resume_iso = _format_utc(resume_dt)
    relative_summary = _format_relative_resume_zh(resume_dt)
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """UPDATE supervisor_goals
               SET state = ?, resume_at = ?, question = '', stop_reason = '',
                   summary = ?, updated_at = ?
               WHERE id = ? AND state = ?""",
            (
                GOAL_WAITING_QUOTA,
                resume_iso,
                relative_summary,
                _utc_now(),
                goal_id,
                GOAL_RUNNING,
            ),
        )
        paused = cur.rowcount == 1
        if paused:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if not paused:
        return False
    # Clear the round's task id so the same `n` and prompt are retried on resume.
    _clear_iteration_for_retry(settings, goal_id, n)
    log.info("goal %s: paused in waiting_quota until %s", goal_id, resume_iso)
    return True
