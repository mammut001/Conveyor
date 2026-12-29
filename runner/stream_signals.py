"""What a job shows while the model thinks or a command runs: without it the chat looks frozen.

Shared by the readers of the Codex and the Pi event stream. These classes only keep the time.
A reader asks them for a line (``take``) when it may send one.
"""
from __future__ import annotations

# Read when they are needed, not at import, so that a test can set them.
THINKING_INDICATOR = "💭 thinking..."
THINKING_THRESHOLD_SECONDS = 1.0
TOOL_PULSE_THRESHOLD_SECONDS = 4.0
TOOL_PULSE_INTERVAL_SECONDS = 4.0

# A line that starts with one of these says what the job is doing. Every other line is the agent's
# own text, which only the "verbose" progress mode shows.
STATUS_MARKS = ("🔧", "💭", "⏳")


def is_status_line(line: str) -> bool:
    return line.startswith(STATUS_MARKS)


class ThinkingIndicator:
    """THINKING_INDICATOR, once for each stretch of reasoning that lasts a while."""

    def __init__(self) -> None:
        self._since: float | None = None
        self._sent = False

    def reasoning(self, now: float) -> None:
        if self._since is None:
            self._since = now

    def interrupted(self) -> None:
        """Something else arrived. The next stretch is counted from its own start."""
        self._since = None
        self._sent = False

    def take(self, now: float) -> str:
        if self._since is None or self._sent or now - self._since < THINKING_THRESHOLD_SECONDS:
            return ""
        self._sent = True
        return THINKING_INDICATOR


class ToolPulse:
    """The line of the command that is running, with its seconds, again every few seconds."""

    def __init__(self) -> None:
        self._line = ""
        self._call: str | None = None
        self._since: float | None = None
        self._last: float | None = None

    def started(self, line: str, now: float, call: str | None = None) -> None:
        self._line, self._call, self._since, self._last = line, call, now, None

    def ended(self, call: str | None = None) -> None:
        """The call is over. If either side has no id, it is taken to be the one that is shown."""
        if call is None or self._call is None or call == self._call:
            self._line, self._call, self._since, self._last = "", None, None, None

    def take(self, now: float) -> str:
        if self._since is None or now - self._since < TOOL_PULSE_THRESHOLD_SECONDS:
            return ""
        if self._last is not None and now - self._last < TOOL_PULSE_INTERVAL_SECONDS:
            return ""
        self._last = now
        return f"{self._line} ({int(now - self._since)}s)..."
