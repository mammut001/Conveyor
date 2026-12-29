"""Visual progress and browser foreground checks for the desktop action loop."""
from __future__ import annotations

from conveyor.desktop.desktop_computer_results import (
    BROWSER_PAGE_STATES,
    browser_page_state_from_title,
)


_MUTATING_ACTIONS = frozenset({"click", "type", "hotkey", "scroll"})


def _with_observed_target(action: dict, observation: dict) -> dict:
    """Fill pid for type/hotkey/scroll from the window just observed.

    The Linux driver rejects those actions when pid is missing. The
    observation pid is the front window the planner was just shown.
    """
    if not isinstance(action, dict) or not isinstance(observation, dict):
        return action
    if action.get("action") not in {"type", "hotkey", "scroll"}:
        return action
    if action.get("pid") is not None:
        if (
            action.get("window_id") is None
            and str(action["pid"]) == str(observation.get("pid"))
            and observation.get("window_id") is not None
        ):
            return dict(action, window_id=observation["window_id"])
        return action
    pid = observation.get("pid")
    if pid is None:
        return action
    bound = dict(action)
    bound["pid"] = pid
    if bound.get("window_id") is None and observation.get("window_id") is not None:
        bound["window_id"] = observation["window_id"]
    return bound


def _mutation_identity(action: dict) -> tuple:
    """Identity of one mutating action. Text is hashed so it is not stored."""
    import hashlib
    act = str(action.get("action") or "")
    if act == "click":
        payload: tuple = (action.get("x"), action.get("y"), action.get("button") or "left")
    elif act == "type":
        raw = str(action.get("text") or "").encode("utf-8")
        payload = (hashlib.sha256(raw).hexdigest()[:16], len(raw))
    elif act == "hotkey":
        payload = tuple(str(k) for k in (action.get("keys") or []))
    elif act == "scroll":
        payload = (action.get("dx"), action.get("dy"))
    else:
        payload = ()

    def _num(value: object) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    return (act, payload, _num(action.get("pid")), _num(action.get("window_id")))


def _focus_identity(observation: dict) -> tuple:
    if not isinstance(observation, dict):
        return (None, None, None)
    pid = observation.get("pid")
    wid = observation.get("window_id")
    try:
        pid_i = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        pid_i = None
    try:
        wid_i = int(wid) if wid is not None else None
    except (TypeError, ValueError):
        wid_i = None
    return (observation.get("active_app"), pid_i, wid_i)


def _reported_window_title(observation: dict) -> str:
    """Title the backend already reported, or the matching window's title.

    Legacy Mac observations list windows but omit ``window_title``. Only a
    row that matches the observed pid or window id is used. Nothing is
    invented when that identity is missing.
    """
    if not isinstance(observation, dict):
        return ""
    raw = observation.get("window_title")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()[:120]
    windows = observation.get("windows")
    if not isinstance(windows, list):
        return ""
    pid = observation.get("pid")
    wid = observation.get("window_id")
    for row in windows:
        if not isinstance(row, dict):
            continue
        matched = False
        if wid is not None:
            try:
                matched = int(row.get("window_id")) == int(wid)
            except (TypeError, ValueError):
                matched = False
        if not matched and pid is not None and wid is None:
            try:
                matched = int(row.get("pid")) == int(pid)
            except (TypeError, ValueError):
                matched = False
        if not matched:
            continue
        title = row.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()[:120]
    return ""


def _windows_have_title(observation: dict) -> bool:
    windows = observation.get("windows")
    if not isinstance(windows, list):
        return False
    return any(isinstance(row, dict) and isinstance(row.get("title"), str) and row.get("title").strip() for row in windows)


def _fresh_browser_page_state(result: dict) -> str:
    """State for this result only. A raw title is not kept.

    Legacy Mac results omit ``browser_page_state`` and put a short title on
    the matching window row. That title is classified and discarded.
    """
    raw = result.get("browser_page_state")
    if isinstance(raw, str) and raw in BROWSER_PAGE_STATES:
        return raw
    if not _reported_window_title(result) and "window_title" not in result and not _windows_have_title(result):
        return "unknown"
    return browser_page_state_from_title(_reported_window_title(result))


class _VisualProgress:
    """Stall only when the same mutation is still on the same window and pixels.

    A matching PNG by itself is not failure: independent desktops can keep
    serving one fixture image while clicks, typing and hotkeys do different
    work. Waits and loading titles are not stalls.
    """

    def __init__(self) -> None:
        self.pending: tuple | None = None
        self.last_identity: tuple | None = None
        self.same_unchanged = 0
        self.recovery_used = False
        self.recover_next = False
        self.stalled_hash: str | None = None

    def reset(self) -> None:
        self.pending = None
        self.last_identity = None
        self.same_unchanged = 0
        self.recovery_used = False
        self.recover_next = False
        self.stalled_hash = None

    def note_mutation(self, action: dict, before_hash: object, observation: dict) -> None:
        if str(action.get("action") or "") not in _MUTATING_ACTIONS:
            return
        before = before_hash if isinstance(before_hash, str) and before_hash else None
        self.pending = (_mutation_identity(action), before, _focus_identity(observation))

    def note_observe(self, result: dict) -> str:
        if self.recover_next:
            return "recovery"
        if self.pending is None:
            return "ignore"
        identity, before, focus = self.pending
        self.pending = None
        if _fresh_browser_page_state(result) == "loading" or result.get("effect") == "loading":
            return "ignore"
        after = result.get("sha256")
        if not isinstance(before, str) or not isinstance(after, str):
            return "ignore"
        if after != before or _focus_identity(result) != focus:
            self.last_identity = None
            self.same_unchanged = 0
            self.recovery_used = False
            self.stalled_hash = None
            return "progress"
        if identity == self.last_identity:
            self.same_unchanged += 1
        else:
            self.last_identity = identity
            self.same_unchanged = 1
            self.recovery_used = False
            self.stalled_hash = None
        if self.same_unchanged >= 2 and not self.recovery_used:
            self.recovery_used = True
            self.stalled_hash = after
            self.recover_next = True
            return "needs_recovery"
        if self.same_unchanged >= 2 and self.recovery_used:
            return "stall"
        return "unchanged"

    def note_recovery_observe(self, result: dict) -> bool:
        """True when the one recovery observe is still the stalled image."""
        self.recover_next = False
        after = result.get("sha256") if isinstance(result, dict) else None
        loading = isinstance(result, dict) and _fresh_browser_page_state(result) == "loading"
        if self.stalled_hash and after == self.stalled_hash and not loading:
            return True
        self.reset()
        return False


def _browser_kind(app: object) -> str | None:
    from conveyor.desktop.desktop_linux_browser import BROWSERS, canonical_browser

    if str(app or "").strip().lower() == "safari":
        return "Safari"  # Completion compatibility, never a Linux launch capability.
    browser = canonical_browser(app)
    return browser if browser in BROWSERS else None


def _observed_browser_kind(observation: dict) -> str | None:
    app = observation.get("active_app")
    if app and app != "Unknown":
        return _browser_kind(app)
    return _browser_kind(observation.get("ax_app"))


def _browser_foreground_observed(observation: dict) -> bool:
    """Do not let the model declare a browser task done from XFCE panels.

    This is only a browser-window gate, not proof that a webpage loaded or
    that a weather forecast was read. End-to-end page verification is separate.
    """
    if not isinstance(observation, dict):
        return False
    return _observed_browser_kind(observation) is not None
