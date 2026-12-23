"""Text return value carrying an explicit executed/ok flag."""
from __future__ import annotations


class ActionResult(str):
    """A str that also records whether the action actually succeeded."""

    ok: bool

    def __new__(cls, text: str, *, ok: bool) -> ActionResult:
        obj = super().__new__(cls, text)
        obj.ok = bool(ok)
        return obj


def action_ok(value: object, *, default: bool = True) -> bool:
    """Read an ActionResult's explicit flag without matching message text."""
    return bool(getattr(value, "ok", default))
