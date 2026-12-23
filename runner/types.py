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
from conveyor.core.redaction import redact_text, safe_json, truncate
from scripts.job_metadata import job_sort_time, load_job_metadata, metadata_text

from enum import Enum
from dataclasses import dataclass, field
from typing import Awaitable, Callable
ProgressCallback = Callable[[str], Awaitable[None]]


class StreamedProse(str):
    """Progress text whose assistant.delta event the runner stores itself."""


# What redact_text recognises a secret by is partly what stands before it
# (security/secrets.py): "Bearer ", "Authorization:" and "password:" / "token=" /
# "api_key =" and the like, with whitespace around the separator. Redaction can
# also swallow the separator, so such a key at the end of the text is held back.
_SECRET_CONTEXT_TAIL = re.compile(
    r"(?:authorization:\s*)?bearer\s*\Z"
    r"|authorization:\s*\Z"
    r"|(?:token|secret|password|api[_-]?key)\s*(?:[:=]\s*)?\Z",
    re.IGNORECASE,
)


class RedactedProseBuffer:
    """Redacts streamed prose as it arrives, keeping the last word back.

    A secret split across two pieces is only recognisable once its whole word
    has arrived, so the text after the last whitespace waits for the next
    piece, a flush, or the cap. The cap matters for text without spaces
    (Chinese, long URLs): past it everything but the last 200 characters is
    released so the stream keeps moving.

    Some secrets are recognised by the words before them ("password: x"), so
    the raw text of the current line (at most CONTEXT_CHARS) is kept and the
    whole line is redacted each time. Only the part not yet released is
    returned. A key at the end ("password:", "Bearer") is held back as well,
    because the redaction can swallow its separator.
    """

    MAX_HELD_CHARS = 400
    KEEP_CHARS = 200
    CONTEXT_CHARS = 2000

    def __init__(self) -> None:
        self._line = ""
        self._cut = 0
        self._released = ""

    def feed(self, text: str) -> str:
        """Add a piece and return the redacted text that is safe to store now."""
        self._line += text
        end = len(self._line)
        cut = end
        while cut and not self._line[cut - 1].isspace():
            cut -= 1
        if end - cut > self.MAX_HELD_CHARS:
            cut = end - self.KEEP_CHARS
        cut = max(cut, self._cut)
        key = _SECRET_CONTEXT_TAIL.search(self._line, max(self._cut, cut - self.KEEP_CHARS), cut)
        if key:
            cut = key.start()
        if cut == self._cut:
            return ""
        redacted = redact_text(self._line[:cut])
        ready = self._after_released(redacted)
        start = max(self._line.rfind("\n", 0, cut) + 1, end - self.CONTEXT_CHARS)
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
        self._line = self._released = ""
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
    return os.getenv("CONVEYOR_CODEX_SANDBOX_NETWORK", "true").strip().lower() in (
        "true", "1", "yes", "on",
    )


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
    usage: dict[str, int] = field(default_factory=dict)
    cancel_requested: bool = False
    process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    # Stable queue/control-plane id. The runner keeps its existing timestamp
    # id for logs/worktrees; clients correlate through this optional adapter.
    external_id: str | None = None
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
