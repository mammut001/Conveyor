"""Patch supervisor names that now live in a submodule and on the facade."""
from __future__ import annotations

from unittest.mock import patch


class DualPatch:
    """Replace a name on the facade and on the module that actually calls it."""

    def __init__(self, *targets: str, new):
        self._patches = [patch(target, new) for target in targets]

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
