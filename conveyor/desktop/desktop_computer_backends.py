"""Computer step backends for the desktop action loop."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from conveyor.core.config import Settings
from conveyor.desktop.desktop_computer_requests import (
    HOST_SCOPE,
    cancel_pending_computer_step,
    get_computer_task,
    task_scope,
)
from conveyor.desktop.desktop_cua import CuaDriver, FakeCuaTransport
from conveyor.desktop.human_takeover import HumanTakeoverStore


class ComputerBackendError(Exception):
    """Raised when a step cannot be executed / observed."""


class HttpComputerBackend:
    """Wait for the Mac agent to claim + complete the step on the VPS store.

    The Mac polls the control plane (which writes the same store), so the
    VPS executor only needs to poll the local store for completion.
    """

    def __init__(self, settings: Settings, *, poll_interval: float = 0.5) -> None:
        self.settings = settings
        self.poll_interval = poll_interval

    async def execute_step(self, settings: Settings, task_id: str, step_id: str, action: dict) -> dict:
        deadline = time.monotonic() + settings.conveyor_computer_max_seconds
        takeover_store = HumanTakeoverStore(settings)
        while time.monotonic() < deadline:
            task = get_computer_task(settings, task_id)
            if not isinstance(task, dict):
                raise ComputerBackendError("task_missing")
            step = task.get("steps", {}).get(step_id)
            if not isinstance(step, dict):
                raise ComputerBackendError("step_missing")
            status = step.get("status")
            if status == "pending" and takeover_store.current() is not None:
                cancel_pending_computer_step(
                    settings,
                    task_id,
                    step_id,
                    reason="human_takeover_active",
                )
                raise ComputerBackendError("human_takeover_active")
            if status == "completed":
                result = step.get("result") or {}
                if not isinstance(result, dict):
                    result = {}
                return result
            if status == "failed":
                # A bad click or a type that missed its window is feedback
                # for the planner, not the end of the task.
                return {
                    "result_ok": False,
                    "error": str(step.get("error") or "step_failed")[:128],
                }
            if status in ("expired", "cancelled"):
                if status == "cancelled" and (
                    step.get("error") == "human_takeover_active"
                    or takeover_store.current() is not None
                ):
                    raise ComputerBackendError("human_takeover_active")
                raise ComputerBackendError(f"step_{status}")
            await asyncio.sleep(self.poll_interval)
        raise ComputerBackendError("step_timeout")


class FakeComputerBackend:
    """Deterministic backend: run the action through a fake Cua driver and
    immediately complete the step in the store. No network, no real Cua."""

    def __init__(self, settings: Settings, *, node_id: str = "") -> None:
        self.settings = settings
        self.node_id = node_id or (settings.conveyor_desktop_node_id or "macbook-payton")
        self.driver = CuaDriver(settings, node_id=self.node_id, transport=FakeCuaTransport())

    async def execute_step(self, settings: Settings, task_id: str, step_id: str, action: dict) -> dict:
        result = self.driver.execute(action)
        from conveyor.desktop.desktop_computer_requests import complete_computer_step
        complete_computer_step(settings, step_id, self.node_id, result)
        return result


def build_backend(settings: Settings, task_id: str | None = None) -> Any:
    """Executor for a task's steps.

    A task that belongs to an agent with its own desktop runs right here on
    that display. Everything else goes to the host's desktop node as before.
    """
    if settings.conveyor_computer_backend == "fake":
        return FakeComputerBackend(settings)
    task = get_computer_task(settings, task_id) if task_id else None
    scope = task_scope(task)
    if scope != HOST_SCOPE and isinstance(task, dict) and task.get("agent_id"):
        from conveyor.agents import agents
        from conveyor.desktop.desktop_x11 import X11ComputerBackend

        agent = agents.AgentStore(settings).get(str(task["agent_id"]))
        if agent and agent.get("display") is not None and not agent["archived"]:
            return X11ComputerBackend(settings, agent_id=agent["id"], display=int(agent["display"]), scope=scope)
        raise ComputerBackendError("agent_desktop_missing")
    return HttpComputerBackend(settings)
