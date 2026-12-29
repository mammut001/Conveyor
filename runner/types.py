"""runner/types.py — split out of runner.py.

The original runner.py was 2005 lines and 5 big
responsibilities. This file is one slice.

runner/core.py attaches each function on this module
to the CodexRunner class as a method at import time,
so callers see the same public surface.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from conveyor.core.config import Settings, load_settings
from conveyor.core.env_flags import env_flag
from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, safe_json, truncate, whole_characters
from conveyor.core.job_metadata import job_sort_time, load_job_metadata, metadata_text

from enum import Enum
from dataclasses import dataclass, field
from typing import Awaitable, Callable
ProgressCallback = Callable[[str], Awaitable[None]]


class StreamedProse(str):
    """Progress text whose assistant.delta event the runner stores itself."""


# Characters that can appear inside fixed-alphabet secret tokens. CJK text and
# punctuation stop a token run, so they can be released as soon as they arrive.
_TOKEN_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._~+/=:-"
)
_TOKEN_TAIL_RE = re.compile(r"[A-Za-z0-9._~+/=:-]+\Z")

# What redact_text recognises a secret by is partly what stands before it
# (security/secrets.py): "Bearer ", "Authorization:", "password:" / "token=" /
# "api_key =", or a query parameter. Redaction can also swallow the separator,
# so such a key at the end of the text is held back.
_SECRET_CONTEXT_TAIL = re.compile(
    r"(?:authorization:\s*)?bearer\s*\Z"
    r"|authorization:\s*\Z"
    r"|\b(?:token|secret|password|api[_-]?key)\s*(?:[:=]\s*['\"]?)?\Z"
    r"|[?&](?:access_key|ticket)=\Z",
    re.IGNORECASE,
)


class RedactedProseBuffer:
    """Redacts streamed prose as it arrives, holding back only open tokens and half an emoji.

    A secret split across two pieces is only recognisable once its whole token
    has arrived, so a trailing run of token characters (and any key context
    immediately before it, such as "password:" or "Authorization: Bearer ")
    waits for the next piece or a flush. CJK characters and punctuation break
    token runs and are released right away, unless they sit inside a secret
    pattern that is still open at the end of the line.

    The raw text of the current line (at most CONTEXT_CHARS behind the cut) is
    kept so patterns see the words before a token; trimming never drops part
    of an open token or its key context.
    """

    CONTEXT_CHARS = 2000

    def __init__(self) -> None:
        self._line = ""
        self._cut = 0
        self._released = ""
        self._half = ""  # of an emoji: the other half comes with the next piece

    def _safe_cut(self, end: int) -> int:
        cut = end
        if cut > self._cut and self._line[cut - 1] in _TOKEN_CHARS:
            token = _TOKEN_TAIL_RE.search(self._line, self._cut, cut)
            if token:
                cut = token.start()
        key = _SECRET_CONTEXT_TAIL.search(self._line, self._cut, cut)
        if key:
            cut = key.start()
        # Keep any match still open at end (for example a password value with
        # non-token punctuation or CJK characters) whole until its delimiter.
        if cut > self._cut and not self._line[end - 1].isspace():
            for pattern in SECRET_VALUE_PATTERNS:
                for match in pattern.finditer(self._line):
                    if match.end() == end and match.start() < cut:
                        cut = match.start()
        return max(cut, self._cut)

    def feed(self, text: str) -> str:
        """Add a piece and return the redacted text that is safe to store now."""
        text = self._half + text
        self._half = text[-1:] if "\ud800" <= text[-1:] <= "\udbff" else ""
        self._line += whole_characters(text[:-1] if self._half else text)
        end = len(self._line)
        cut = self._safe_cut(end)
        if cut == self._cut:
            return ""
        redacted = redact_text(self._line[:cut])
        ready = self._after_released(redacted)
        start = max(self._line.rfind("\n", 0, cut) + 1, cut - self.CONTEXT_CHARS)
        if start > 0:
            self._line = self._line[start:]
            cut -= start
            redacted = redact_text(self._line[:cut])
        self._cut = cut
        self._released = redacted
        return ready

    def flush(self) -> str:
        """Return the held-back text, redacted, and forget it."""
        ready = self._after_released(redact_text(self._line))
        self._line = self._released = self._half = ""
        self._cut = 0
        return ready

    def _after_released(self, redacted: str) -> str:
        # Later context can change what was redacted before; return only what
        # follows the common part, so nothing is repeated and nothing leaks.
        return redacted[len(os.path.commonprefix([self._released, redacted])):]


DEFAULT_CODEX_SANDBOX = "workspace-write"


def configured_sandbox() -> str:
    """Codex sandbox mode for jobs.

    ``workspace-write`` confines writes to the job's worktree and the
    directories passed with ``--add-dir``. ``danger-full-access`` restores the
    old full-host behaviour and has to be asked for explicitly.
    """
    return os.getenv("CONVEYOR_CODEX_SANDBOX", "").strip() or DEFAULT_CODEX_SANDBOX


def sandbox_network_enabled() -> bool:
    """Whether a workspace-write job may reach the network.

    Codex turns network off in workspace-write unless the config key is set,
    and jobs need it for package installs and web fetches.
    """
    return env_flag("CONVEYOR_CODEX_SANDBOX_NETWORK", True)


class JobMode(str, Enum):
    RUN = "run"
    FIX = "fix"
    # MEMO used to live here. The memo path bypasses codex entirely now
    # (see _handle_memo_fast_path in bot.py), so there is no codex-side
    # mode to route to. MEMORY.md is written by the runner's own helpers.

    @property
    def sandbox(self) -> str:
        # Confined to the job's worktree plus the dirs passed with --add-dir.
        # danger-full-access is still available, but only by asking for it.
        return configured_sandbox()

    @property
    def stdin_prefix(self) -> str:
        label = "chat" if self is JobMode.RUN else "fix"
        sandbox = self.sandbox
        network = "network on" if sandbox_network_enabled() else "network off"
        return (
            f"[mode: {label} | sandbox: {sandbox} | {network} | "
            "shell and file access on the bot host]\n\n"
        )


class JobState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Legacy text marker that once meant "the operator approved a destructive
# action". Approval is now carried by Job.destructive_confirmed, which only the
# approval executor sets; this string is stripped from every prompt so text the
# user types, or context pulled into the prompt, can never claim approval.
DESTRUCTIVE_CONFIRM_TAG = "[OPERATOR_CONFIRMED_DESTRUCTIVE]"


@dataclass
class Job:
    id: str
    mode: JobMode
    prompt: str
    sandbox: str
    state: JobState = JobState.RUNNING
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    return_code: int | None = None
    worktree_path: Path | None = None
    # Repository this job works in when it is not the configured workspace
    # (an agent's own project folder).
    workspace_root: Path | None = None
    # Lane the job runs in (job_lanes.py); jobs in one lane never overlap.
    lane: str = "default"
    log_path: Path | None = None
    final_message_path: Path | None = None
    metadata_path: Path | None = None
    summary: str = ""
    last_event: str = "starting"
    error: str = ""
    attempt: int = 0
    max_attempts: int = 1
    rate_limited: bool = False
    # Stopped because one shell or search call ran past its time limit; never a rate limit.
    tool_limit_hit: bool = False
    usage: dict[str, int] = field(default_factory=dict)
    cancel_requested: bool = False
    process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    # Stable queue/control-plane id. The runner keeps its existing timestamp
    # id for logs/worktrees; clients correlate through this optional adapter.
    external_id: str | None = None
    # Set by the queue that owns external_id: writes this job's current state
    # (its worktree, its refinement chain) back to the queued row.
    persist_queue_binding: Callable[["Job"], None] | None = field(default=None, repr=False, compare=False)
    worktree_created: bool = False
    # True only when the operator approved this destructive task through the
    # approval step (handlers/tools/executors.py). Never derived from prompt text.
    destructive_confirmed: bool = False


@dataclass(frozen=True)
class JobRecord:
    id: str
    state: str
    mode: str
    final_preview: str
    log_dir: Path
    worktree_path: Path | None
    updated_at: datetime
    lane: str = "default"
