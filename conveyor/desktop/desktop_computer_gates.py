"""Navigation settle and completion gates for the desktop action loop."""
from __future__ import annotations

import re

from conveyor.desktop.desktop_computer_goals import (
    goal_needs_loaded_page,
    infer_target_app,
)
from conveyor.desktop.desktop_computer_progress import (
    _MUTATING_ACTIONS,
    _mutation_identity,
    _focus_identity,
    _fresh_browser_page_state,
    _VisualProgress,
    _browser_kind,
    _observed_browser_kind,
    _browser_foreground_observed,
)
from conveyor.desktop.desktop_computer_results import BROWSER_PAGE_STATES


# After Enter or a browser click returns, Firefox can still be painting the
# previous document. These bound the wait; they are not a content proof.
_NAV_PAINT_SECONDS = 1.0
_NAV_SAMPLE_SECONDS = 0.3
_NAV_TIMEOUT_SECONDS = 5.0


def _is_browser_navigation(action: dict, observation: dict) -> bool:
    """True for a browser Enter/Return or click. Address-bar keys do not count.

    Calculator and other non-browser fronts are unchanged. The check uses
    the pre-action observation, not a new screenshot.
    """
    if not isinstance(action, dict) or not _browser_foreground_observed(observation):
        return False
    act = str(action.get("action") or "")
    if act == "click":
        return True
    if act != "hotkey":
        return False
    keys = action.get("keys")
    if not isinstance(keys, list) or len(keys) != 1:
        return False
    return str(keys[0]).strip().lower() in {"enter", "return"}


class _BrowserSubmission:
    """Do not confuse an edited address bar with a loaded destination.

    Keep only focus identity and booleans, never the address or search text.
    Enter must be executed successfully on the same browser window. Explicit
    draft-only goals remain valid without submitting their text.
    """

    def __init__(self, goal: str) -> None:
        text = (goal or "").lower()
        draft_only = any(token in text for token in (
            "without submitting", "do not submit", "don't submit", "without pressing enter",
            "do not press enter", "don't press enter", "不要提交", "不要按回车", "不按回车",
        ))
        self.enabled = goal_needs_loaded_page(goal) and not draft_only
        # A URL can be ordinary form text. Only the address-focus sequence
        # proves navigation in a goal that explicitly asks to fill a field.
        # "form" is a whole word so "information" and "platform" do not count.
        self.url_entry = not (
            re.search(r"(?<![A-Za-z0-9])forms?(?![A-Za-z0-9])", text) is not None
            or any(word in text for word in ("input field", "text field", "表单", "输入框"))
        )
        self.address_focus: tuple | None = None
        self.pending_focus: tuple | None = None

    @property
    def pending(self) -> bool:
        return self.pending_focus is not None

    def status(self, observation: dict) -> str:
        focus = _focus_identity(observation)
        if self.pending_focus is not None:
            return "awaiting_submit"
        if self.address_focus == focus:
            return "address_focused"
        return "unknown"

    def note_success(self, action: dict, observation: dict) -> None:
        if not self.enabled or not _browser_foreground_observed(observation):
            return
        focus = _focus_identity(observation)
        act = action.get("action")
        keys = {str(k).strip().lower() for k in (action.get("keys") or [])}
        if act == "hotkey":
            if keys in ({"ctrl", "l"}, {"control", "l"}, {"cmd", "l"},
                        {"command", "l"}, {"meta", "l"}, {"alt", "d"}, {"f6"}):
                self.address_focus = focus
            elif keys in ({"enter"}, {"return"}):
                if self.pending_focus == focus:
                    self.pending_focus = None
                self.address_focus = None
        elif act == "type":
            text = str(action.get("text") or "").strip().lower()
            if self.address_focus == focus or (self.url_entry and text.startswith(("http://", "https://"))):
                self.pending_focus = focus
        elif act == "click":
            # Clicking might dismiss the suggestions; it does not prove that
            # an edited address was submitted.
            self.address_focus = None


class _NavigationSettle:
    """Fresh observes until the GUI stops changing, or the deadline passes.

    Stability is an indicator. It does not prove the page body is correct.
    """

    def __init__(self, now: float) -> None:
        self.deadline = now + _NAV_TIMEOUT_SECONDS
        self.next_sample_at = now + _NAV_PAINT_SECONDS
        self.last: tuple | None = None
        self.matches = 0
        self.active = True
        self.loaded_focus: tuple | None = None
        self.loaded_samples = 0
        self.last_sample_at = now

    def loaded_after_deadline(self, now: float) -> bool:
        # Ads and clocks can change every frame on a ready page. Pixels
        # alone must not turn that into failure. Only after the full paint
        # budget, accept repeated fresh loaded observations of the same
        # verified browser. This permits fresh visual review, not proof of semantic correctness.
        return (now >= self.deadline and self.loaded_samples >= 2
                and now - self.last_sample_at <= 1.0)

    def sample(self, result: dict, now: float) -> str:
        self.next_sample_at = now + _NAV_SAMPLE_SECONDS
        self.last_sample_at = now
        state = _fresh_browser_page_state(result)
        focus = _focus_identity(result)
        if (state == "loaded" and result.get("effect") != "loading"
                and _browser_foreground_observed(result)
                and isinstance(result.get("sha256"), str) and result["sha256"]
                and isinstance(result.get("screenshot_id"), str) and result["screenshot_id"]):
            self.loaded_samples = self.loaded_samples + 1 if focus == self.loaded_focus else 1
            self.loaded_focus = focus
        else:
            self.loaded_samples = 0
            self.loaded_focus = None
        if state == "loading" or result.get("effect") == "loading":
            self.last = None
            self.matches = 0
            return "loading"
        digest = result.get("sha256")
        if not isinstance(digest, str) or not digest:
            self.last = None
            self.matches = 0
            return "sampling"
        sig = (digest, _focus_identity(result), state)
        if sig == self.last:
            self.matches += 1
        else:
            self.last = sig
            self.matches = 1
        if self.matches >= 2:
            self.active = False
            return "settled"
        return "sampling"


def _failure_signature(action: dict, error_code: str) -> tuple:
    """Group retries of the same attempt.

    Target-app text is omitted: a forced bare observe strips a broken
    target, and that must not look like a brand-new failure.
    """
    return (str(action.get("action") or ""), error_code, _mutation_identity(action)[1])


def _reject_done(
    *,
    goal: str,
    browser_goal: bool,
    observation: dict,
    trajectory: list[dict],
    progress: _VisualProgress,
    navigation_pending: bool = False,
    address_pending: bool = False,
) -> str | None:
    """Return a reason to refuse a planner ``done``, or None to accept it."""
    if address_pending:
        return "browser_navigation_not_submitted: press Enter in the address bar, then verify the new page"
    if navigation_pending:
        # A loaded title captured before the next document paints is not done.
        return "navigation_unsettled"
    if progress.same_unchanged >= 2 and progress.recovery_used:
        return "no_visual_progress"
    if not isinstance(observation, dict) or not observation.get("screenshot_id"):
        return "unverified_done"
    if not observation.get("sha256"):
        return "unverified_done"
    if progress.pending is not None:
        return "unverified_done"
    if _latest_mutation_failed(trajectory):
        return "unverified_done"
    if not browser_goal:
        return None
    last = trajectory[-1] if trajectory else None
    fresh = (
        isinstance(last, dict)
        and last.get("action_type") == "observe"
        and last.get("result_ok", True)
        and last.get("screenshot_id")
        and last.get("screenshot_id") == observation.get("screenshot_id")
    )
    if not fresh or not _browser_foreground_observed(observation):
        return "unverified_browser_window" if not _browser_foreground_observed(observation) else "unverified_done"
    requested = _browser_kind(infer_target_app(goal))
    if requested and _observed_browser_kind(observation) != requested:
        return "unverified_browser_window"
    if goal_needs_loaded_page(goal):
        # Loaded is required. A title is not content proof, and unknown,
        # blank, error, and loading all fail this gate.
        state = observation.get("browser_page_state")
        if state not in BROWSER_PAGE_STATES or state != "loaded":
            return "unverified_browser_window"
    return None


def _latest_mutation_failed(trajectory: list[dict]) -> bool:
    """True when the newest click/type/hotkey/scroll did not succeed."""
    for entry in reversed(trajectory or []):
        if not isinstance(entry, dict):
            continue
        if entry.get("action_type") not in _MUTATING_ACTIONS:
            continue
        return not bool(entry.get("result_ok", True))
    return False


def _action_text(action: dict) -> str:
    """Flatten an action's payload for blocked-keyword scanning."""
    if not isinstance(action, dict):
        return ""
    parts = [str(action.get("action", ""))]
    for key in ("text", "keys", "summary", "reason", "label", "target", "target_app", "app", "title", "url"):
        v = action.get(key)
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, list):
            parts.extend(str(x) for x in v)
    return " ".join(parts)
