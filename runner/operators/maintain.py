"""runner/operators/maintain.py — split out of runner.py.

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
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


# Module-level constants (also on CodexRunner class shell)

MEMORY_FILENAME = "MEMORY.md"
# Entries under <task_root>/worktrees that are NOT job worktrees and must never
# be removed by GC. "supervisor" holds every supervisor-managed worktree (active
# goals and unmerged work), see conveyor/agents/supervisor_service.py.
PROTECTED_WORKTREE_DIRS = frozenset({"supervisor"})
# Covers the gap between `git worktree add` and job.json being written.
LEGACY_WORKTREE_MIN_AGE_SECONDS = 24 * 3600
from conveyor.core.config import Settings, load_settings
from conveyor.core.redaction import redact_text, safe_json, truncate
from runner.worktree import (
    _has_active_refinement,
    _open_refinement_store,
    _protected_worktree_paths,
)
from conveyor.core.job_metadata import job_sort_time, load_job_metadata, metadata_text
async def clean_old_jobs(self, keep: int = 20) -> str:
    # Per-job log dirs only. Daily worktrees are shared across jobs, so
    # they are cleaned separately by clean_old_worktrees().
    records = self.job_records(10000)
    if keep < 1:
        raise ValueError("keep must be at least 1")
    stale = records[keep:]
    removed_logs = 0
    for record in stale:
        if record.state == "running":
            continue
        if record.log_dir.exists():
            shutil.rmtree(record.log_dir, ignore_errors=True)
            removed_logs += 1
    return f"Cleaned {removed_logs} log dirs. Kept {min(len(records), keep)} recent jobs."


async def clean_old_worktrees(self, keep_days: int = 7) -> str:
    worktrees_root = self.settings.codex_task_root / "worktrees"
    if not worktrees_root.exists():
        return "No worktrees to clean."
    today_str = self._user_today().strftime(self.DAILY_WORKTREE_FORMAT)
    daily: list[tuple[date, Path]] = []
    legacy: list[Path] = []
    for wt in worktrees_root.iterdir():
        if wt.is_symlink() or not wt.is_dir():
            continue
        if wt.name in PROTECTED_WORKTREE_DIRS:
            continue
        if wt.name == f"{self.DAILY_WORKTREE_PREFIX}{today_str}":
            continue
        m = re.match(rf"{self.DAILY_WORKTREE_PREFIX}(\d{{4}}-\d{{2}}-\d{{2}})$", wt.name)
        if m:
            try:
                d = datetime.strptime(m.group(1), self.DAILY_WORKTREE_FORMAT).date()
                daily.append((d, wt))
            except ValueError:
                legacy.append(wt)
        else:
            legacy.append(wt)
    daily.sort(key=lambda x: x[0], reverse=True)
    keep = daily[:keep_days]
    remove = daily[keep_days:]
    removed_legacy = 0
    kept_in_use = 0
    if legacy:
        now = time.time()
        try:
            protected_paths = _protected_worktree_paths(self, fail_on_scan_error=True)
        except Exception:
            # Fail closed: if job metadata cannot be scanned, remove no legacy entries.
            kept_in_use += len(legacy)
            protected_paths = None
        if protected_paths is not None:
            try:
                store = _open_refinement_store(self)
                store_ok = True
            except Exception:
                store = None
                store_ok = False
            if not store_ok:
                kept_in_use += len(legacy)
            else:
                for wt in legacy:
                    try:
                        resolved_wt = wt.resolve()
                    except OSError:
                        kept_in_use += 1
                        continue
                    if resolved_wt in protected_paths or wt in protected_paths:
                        kept_in_use += 1
                        continue
                    if _has_active_refinement(store, wt):
                        kept_in_use += 1
                        continue
                    try:
                        mtime = wt.stat().st_mtime
                    except OSError:
                        kept_in_use += 1
                        continue
                    if (now - mtime) <= LEGACY_WORKTREE_MIN_AGE_SECONDS:
                        kept_in_use += 1
                        continue
                    await self._remove_worktree(wt)
                    removed_legacy += 1
    removed_daily = 0
    skipped_uncompressed = 0
    for _, wt in remove:
        if (wt / MEMORY_FILENAME).exists():
            skipped_uncompressed += 1
            continue
        await self._remove_worktree(wt)
        removed_daily += 1
    msg = (
        f"Cleaned {removed_legacy} legacy worktrees and {removed_daily} old daily worktrees "
        f"(kept last {keep_days} days including today)."
    )
    if skipped_uncompressed:
        msg += f" Skipped {skipped_uncompressed} uncompressed (still has {MEMORY_FILENAME}; run compress to archive)."
    if kept_in_use:
        msg += f" Kept {kept_in_use} job worktrees still in use."
    return msg
