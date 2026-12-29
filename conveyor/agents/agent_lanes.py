"""Which lane a conversation's jobs run in, and the runner that owns the lane.

The lanes themselves are described in conveyor.core.job_lanes.
"""
from __future__ import annotations

import threading
from typing import Any

from conveyor.core.job_lanes import DEFAULT_LANE, base_runner, lane_runners, parallel_limit

_lock = threading.Lock()


def lane_for_chat(settings: Any, channel: str, chat_id: str) -> str:
    """Lane of a conversation's jobs."""
    if parallel_limit(settings) <= 1:
        return DEFAULT_LANE
    try:
        from conveyor.agents import agents

        agent = agents.agent_for_chat(settings, channel, chat_id)
    except Exception:
        return DEFAULT_LANE
    if agent and not agent.get("is_default") and agent.get("workspace_path"):
        return str(agent["id"])
    return DEFAULT_LANE


def runner_for_lane(runner: Any, lane: str) -> Any:
    """The runner that owns `lane`, created on first use.

    A runner that cannot be cloned (a test double, another backend) keeps
    everything in its own lane: jobs then simply queue behind each other.
    """
    if not lane or lane == DEFAULT_LANE:
        return base_runner(runner)
    with _lock:
        registry = lane_runners(runner)
        existing = registry.get(lane)
        if existing is not None:
            return existing
        base = registry[DEFAULT_LANE]
        try:
            from runner import CodexRunner, PiBackend

            if type(base) not in (CodexRunner, PiBackend):
                return base
            clone = type(base)(base.settings)
            clone.lane = lane
            clone._lane_base = base
        except Exception:
            return base
        registry[lane] = clone
        return clone


def runner_for_chat(runner: Any, settings: Any, channel: str, chat_id: str) -> Any:
    return runner_for_lane(runner, lane_for_chat(settings, channel, chat_id))
