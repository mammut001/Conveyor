"""Patch supervisor names that now live in a submodule and on the facade."""
from __future__ import annotations

from unittest.mock import patch

try:
    from tests.worker_cli_guard import install as _install_worker_cli_guard
except ImportError:
    from worker_cli_guard import install as _install_worker_cli_guard

_install_worker_cli_guard()


class DualPatch:
    """Replace a name on the facade and on the module that actually calls it."""

    def __init__(self, *targets: str, **kwargs):
        if not targets or not kwargs:
            raise ValueError("DualPatch needs a target and a replacement")
        self._patches = [patch(target, **kwargs) for target in targets]

    def __enter__(self):
        return [item.__enter__() for item in self._patches]

    def __exit__(self, exc_type, exc, tb):
        result = False
        for item in reversed(self._patches):
            result = item.__exit__(exc_type, exc, tb) or result
        return result

    def start(self):
        for item in self._patches:
            item.start()
        return self

    def stop(self):
        for item in reversed(self._patches):
            item.stop()


def patch_get_executor(replacement):
    """Patch both the facade and runtime.executors.

    Goals and the service call ``ags.get_executor``. The runtime calls
    ``executors.get_executor``. A test that wants every caller to see the
    fake has to replace both.
    """
    return DualPatch(
        "conveyor.agents.agent_supervisor.get_executor",
        "conveyor.agents.supervisor.runtime.executors.get_executor",
        new=replacement,
    )


def patch_goal(name, home, **kwargs):
    """Patch a goals name on the facade and on the module that defines it.

    Callers still on the facade look the name up there. Callers that moved
    use ``home.name()``. Replacing both keeps one test working for the whole
    split.
    """
    return DualPatch(
        f"conveyor.agents.supervisor_goals.{name}",
        f"conveyor.agents.supervisor.goals.{home}.{name}",
        **kwargs,
    )


def patch_notify(replacement):
    """Patch notify_goal_change on the facade and on goal_notify.

    api and lifecycle call ``goal_notify.notify_goal_change``. Code that has
    not moved yet still calls the facade binding.
    """
    return DualPatch(
        "conveyor.agents.supervisor_goals.notify_goal_change",
        "conveyor.agents.goal_notify.notify_goal_change",
        new=replacement,
    )
