"""Ownership and orphan-detection helpers for queued jobs."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def _worktree_dir_exists(path: Any) -> bool:
    """True when a refinement chain's recorded worktree folder is still on disk."""
    if not path:
        return False
    try:
        return Path(str(path)).is_dir()
    except OSError:
        return False


def _process_identity(pid: int) -> str | None:
    """Linux boot ID + process start ticks: immune to a recycled PID.

    An unreadable /proc on non-Linux hosts is UNKNOWN rather than dead;
    recovery must never interrupt work whose owner cannot be verified.
    """
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        raw = Path(f"/proc/{pid}/stat").read_text()
        fields = raw[raw.rfind(") ") + 2:].split()
        return f"{boot_id}:{fields[19]}" if boot_id and len(fields) > 19 else None
    except (OSError, IndexError, ValueError):
        return None


def _owner_alive(pid: int | None, identity: str | None) -> bool | None:
    """Return True/False/None (not verifiable) for an owned queue job."""
    if not pid or not identity:
        return None
    current = _process_identity(pid)
    if current == identity:
        return True
    # A dead/recycled owner PID on the SAME boot does NOT prove its Codex
    # subprocesses exited: orphaned children may still mutate worktrees or
    # host files. Preserve RUNNING until an operator verifies/reconciles it.
    # A different boot ID *does* prove every old process has stopped.
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None
    recorded_boot = identity.partition(":")[0]
    if boot_id and recorded_boot and boot_id != recorded_boot:
        return False
    return None


def _worktree_in_use(worktree: str | None, proc_root: Path = Path("/proc")) -> bool | None:
    """Whether any live process still works inside ``worktree``.

    True when some process's cwd is the worktree or below it, False when
    /proc was readable and none is, None when it cannot be told (no path,
    no /proc). Processes we may not inspect (other users) are skipped: a
    job's children run as the service user, so they are always readable.
    """
    if not worktree:
        return None
    try:
        target = Path(worktree).resolve()
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    prefix = str(target).rstrip("/") + "/"
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        cwd = cwd.removesuffix(" (deleted)")
        if cwd == str(target) or cwd.startswith(prefix):
            return True
    return False


def _job_worktree(metadata_json: str | None) -> str | None:
    try:
        metadata = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return None
    value = metadata.get("worktree_path") if isinstance(metadata, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _orphaned(row: Any) -> bool:
    """A RUNNING row whose owner and every child process are verifiably gone.

    A different boot proves it. On the same boot a dead recorded owner (a
    service restart; a recycled PID has another identity) is not enough on
    its own, since orphaned children could still change the worktree. With
    no live process working in the job's worktree the job is over and must
    not block its lane forever. Unknown owners or worktrees stay RUNNING.
    """
    alive = _owner_alive(row["owner_pid"], row["owner_identity"])
    if alive is None and row["owner_pid"] and row["owner_identity"]:
        if _worktree_in_use(_job_worktree(row["metadata_json"])) is False:
            return True
    return alive is False
