"""What a durable workflow answers when a step cannot be recorded."""
from __future__ import annotations


class WorkflowConflict(Exception):
    """A stale revision, used request ID, or illegal state transition."""


class WorkflowNotFound(Exception):
    pass
