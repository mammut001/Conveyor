"""runner/prefetch.py — split out of runner.py.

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


# Module-level constants (also on CodexRunner class shell)

DAILY_WORKTREE_FORMAT = "%Y-%m-%d"
from runner.types import Job, JobMode
from conveyor.core.config import Settings, load_settings
from conveyor.core.redaction import redact_text, safe_json, truncate
from conveyor.core.job_metadata import job_sort_time, load_job_metadata, metadata_text
def _tool_registry_text(self, job: Job) -> str:
    sandbox = getattr(job, "sandbox", None) or getattr(getattr(job, "mode", None), "sandbox", None) or JobMode.RUN.sandbox
    return (
        f'<tool-registry sandbox="{sandbox}" policy="fact-auto-user-explicit-otherwise">\n'
        "This is a conversational agent turn with full host access on the bot\n"
        "VPS: you CAN run shell anywhere on the machine, use web tools, read/write\n"
        "files outside the worktree, and invoke the runner CLI. The bot's keyword\n"
        "fast path already handles bare 记 x / /memo without codex.\n\n"
        "For MEMORY.md entries, prefer `python -m runner memorize` so the runner\n"
        "handles category classification and dedup — but shell and built-in file\n"
        "tools are available if needed.\n\n"
        "Available tools (cd \"$CODEX_WORKSPACE_ROOT\" first for project work):\n\n"
        "  memorize: write a single categorized entry into today's MEMORY.md.\n"
        "    The runner CLI lives at $CODEX_RUNNER_HOME:\n"
        "      cd \"$CODEX_RUNNER_HOME\" && .venv/bin/python -m runner memorize [--category <cat>] [--quiet] \"<content>\"\n"
        "    Categories: fact | preference | convention | tool-quirk | unfiled\n"
        "    Omit --category to let the runner's classifier pick one. Default\n"
        '    auto-timestamp is on for "fact" only. Pass --quiet to suppress the\n'
        '    "记下了: ..." confirmation line.\n\n'
        "  memorize policy (three-tier):\n"
        "    - fact: you MAY auto-invoke when something is objectively true and\n"
        "      verifiable (e.g. a close price, a server IP, a tool's behavior).\n"
        "    - preference / convention / tool-quirk: only invoke when the user\n"
        "      EXPLICITLY asked (e.g. '记住...', '/memo ...', or said they want\n"
        "      a preference recorded). Do not infer from casual conversation.\n"
        "    - unfiled: safe landing when the category is unclear. The 12pm\n"
        "      cron will reclassify unfiled entries via the runner's classifier.\n\n"
        "  recall_memory: read today's MEMORY.md (or one section).\n"
        '    Use: cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m runner recall-memory [category]\n'
        "    Output: section markdown to stdout, empty on miss, rc=0.\n\n"
        "  recall_journal: read a past day's archived journal.\n"
        '    Use: cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m runner recall-journal <YYYY-MM-DD> [category]\n'
        "    Output: section markdown to stdout, empty on miss, rc=0.\n\n"
        "  reminders: create or list owner reminders.\n"
        '    Create: cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m personal_tools.cli reminders.create "明天早上8点 开会"\n'
        '    List:   cd "$CODEX_RUNNER_HOME" && .venv/bin/python -m personal_tools.cli reminders.list\n'
        "    This command cannot change or cancel a reminder. To cancel one, run List\n"
        "    above to get its number, then tell the user to send exactly 「取消提醒 <编号>」\n"
        "    (for example 「取消提醒 7」), which brings up the confirmation card in the web\n"
        "    console or the owner's Telegram private chat only. If several\n"
        "    could match, list them with their numbers. Never tell the user to send\n"
        "    reminders.cancel or a /tool command, never edit the reminder database, and\n"
        "    never say it is cancelled.\n\n"
        "  shell: run any shell command on the bot host (e.g. cat ~/.bashrc,\n"
        "    systemctl, ssh). `cd \"$CODEX_WORKSPACE_ROOT\" && <cmd>` for project work.\n\n"
        "  git_status: not a separate tool; use `git status` via shell.\n\n"
        "SECRETS: never write API keys, tokens, or passwords into MEMORY.md or\n"
        "any committed file. The runner has a redaction layer; don't rely on it.\n"
        "</tool-registry>\n\n"
    )


def _operator_profile_text(self) -> str:
    # Onboarding-A. Always-on context: who the operator is, what
    # language and tone the agent should default to. Injected at
    # the top of every prompt so the agent doesn't have to
    # re-discover the operator's identity on each session. Values
    # come from .env (OPERATOR_NAME / LANGUAGE / STYLE / STANDING);
    # defaults match the project's single-operator / zh-CN / terse
    # / personal-scale assumption (see config.py). Empty
    # OPERATOR_NAME falls back to "(anonymous)" so the name attr is
    # always non-empty for the model. The language and style are
    # duplicated inside the block (attrs + prose) so the directive
    # is harder to lose in a long context.
    # Hot-reload: read operator.json fresh on every call so
    # /profile edits take effect on the next job without a
    # bot restart. The file is ~200 bytes; reads are O(1)
    # from the page cache and the single-write _save
    # in bot.py is atomic on Linux (under PIPE_BUF). The
    # settings.operator_* fields (env / startup defaults)
    # are the fallback when operator.json is missing or a
    # field is unset in the JSON.
    from conveyor.core.config import load_operator_profile as _load_op_live
    live = _load_op_live(self.settings.codex_memory_root)
    name = live.get("operator_name") or self.settings.operator_name or "(anonymous)"
    language = live.get("operator_language") or self.settings.operator_language
    style = live.get("operator_style") or self.settings.operator_style
    standing = live.get("operator_standing") or self.settings.operator_standing
    return (
        f'<operator-profile name="{name}" '
        f'language="{language}" '
        f'style="{style}" '
        f'standing="{standing}">\n'
        f"You are the operator's persistent coding agent. The "
        f"operator is a single human in the "
        f"{self.settings.user_timezone} timezone. Default reply "
        f"language: {language}. Default "
        f"tone: {style}. Setup: "
        f"{standing}.\n"
        f"</operator-profile>\n\n"
    )


def _prefetch_memory(self, job: Job) -> str:
    return (
        self._operator_profile_text()
        + self._day_brief_text()
        + self._memory_context_text(job)
        + self._tool_registry_text(job)
    )


def today_memory_text(self) -> str:
    path = self._memory_path(self._today_worktree_path())
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace").strip()


def list_journal(self, limit: int = 10) -> list[Path]:
    journal_dir = self.settings.codex_memory_root / "JOURNAL"
    if not journal_dir.exists():
        return []
    return sorted(journal_dir.glob("*.md"), reverse=True)[:limit]


def _now_local_str(self) -> str:
    try:
        tz = ZoneInfo(self.settings.user_timezone)
    except Exception:
        tz = timezone.utc
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M")
