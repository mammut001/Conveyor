"""job_lanes.py — which Codex jobs may run side by side.

A lane is a queue of jobs that must not overlap. Everything is in the
``default`` lane unless ``CONVEYOR_AGENT_PARALLEL_JOBS`` is above 1; then each
agent that has its own project folder gets a lane of its own, because its jobs
touch a different repository and cannot collide with anyone else's.

Each lane has its own runner object (its own "current job" and "last job"),
so commands sent in an agent's conversation — /status, /cancel, /diff,
/apply — act on that agent's jobs.

Which lane a chat belongs to is decided in conveyor.agents.agent_lanes.
"""
from __future__ import annotations

from typing import Any

DEFAULT_LANE = "default"


def parallel_limit(settings: Any) -> int:
    try:
        return max(1, min(4, int(getattr(settings, "agent_parallel_jobs", 1) or 1)))
    except (TypeError, ValueError):
        return 1


def _own(obj: Any, name: str) -> Any:
    """An attribute the object itself carries. Plain getattr would be fooled
    by test doubles that answer every attribute with another double."""
    try:
        return vars(obj).get(name)
    except TypeError:
        return None


def base_runner(runner: Any) -> Any:
    """The runner the process started with, from any of its lanes."""
    return _own(runner, "_lane_base") or runner


def lane_runners(runner: Any) -> dict[str, Any]:
    """Every runner that shares this base runner's lanes, keyed by lane."""
    base = base_runner(runner)
    registry = _own(base, "_lane_runners")
    if not isinstance(registry, dict):
        registry = {DEFAULT_LANE: base}
        try:
            base._lane_runners = registry
        except AttributeError:
            return {DEFAULT_LANE: base}
    return registry


def runner_of_job(runner: Any, queue_job_id: str) -> Any | None:
    """The runner currently executing a queue job, if it runs in this process."""
    for candidate in lane_runners(runner).values():
        current = getattr(candidate, "current_job", None)
        if current is not None and str(getattr(current, "external_id", "") or "") == str(queue_job_id):
            return candidate
    return None
