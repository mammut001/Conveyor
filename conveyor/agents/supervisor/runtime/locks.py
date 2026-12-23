from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any, Callable, Iterator, Protocol

from .models import (
    SupervisorLockError,
    TERMINAL_STATES,
)
from .process import (
    _identity_boot_mismatch,
    _process_identity,
    _verify_process_identity,
    _writer_liveness,
    runtime_owner_id,
)
from .store import (
    _canonical_path,
    _connect,
    _connect_ro,
    _parse_iso_ts,
    _time_in,
    _utc_now,
)

log = logging.getLogger("agent_supervisor")

def _can_takeover_lock_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    now_ts: float,
) -> tuple[bool, str]:
    """Evaluate on an existing SQLite connection whether a lock held by another
    task may be safely taken over. Never opens a nested connection and never
    allows expiry while a confirmed or possibly live writer exists.
    """
    from .executions import _LIVE
    w_status = row["writer_status"] if "writer_status" in row.keys() else ""
    w_state = _writer_liveness(
        row["writer_pid"],
        row["writer_pgid"],
        row["writer_identity"],
        w_status,
    )
    if w_state in ("alive", "unknown", "spawning"):
        return False, f"writer liveness is {w_state}; lock cannot expire or be taken over"

    tid = str(row["task_id"])
    active_exec = conn.execute(
        "SELECT 1 FROM supervisor_executions WHERE task_id = ? AND status IN ('spawning', 'running') LIMIT 1",
        (tid,),
    ).fetchone()
    if active_exec is not None:
        return False, f"task {tid} has active/spawning execution; lock cannot be taken over"

    for handle in tuple(_LIVE.values()):
        if handle.task_id == tid:
            if handle.proc is None or handle.proc.returncode is None:
                return False, f"task {tid} has active in-memory execution handle; lock cannot be taken over"

    task_row = conn.execute(
        "SELECT state FROM supervisor_tasks WHERE id = ?",
        (tid,),
    ).fetchone()
    if task_row is not None and task_row["state"] in TERMINAL_STATES:
        if w_state in ("none", "dead"):
            return True, f"previous task {row['task_id']} is terminal ({task_row['state']})"
        return False, f"previous task {row['task_id']} is terminal but writer liveness is {w_state}; lock cannot be taken over"

    exp = _parse_iso_ts(row["expires_at"])
    if exp > now_ts:
        return False, f"lease active until {row['expires_at']}"

    if w_state == "dead":
        return True, "lease expired and previous writer process group is confirmed dead"

    owner_proc_ident = str(row["owner_process_identity"] or "").strip()
    legacy_owner = str(row["owner_identity"] or "").strip()
    if _identity_boot_mismatch(owner_proc_ident) or _identity_boot_mismatch(legacy_owner):
        return True, "lease expired and previous owner ran before this boot"
    if owner_proc_ident and row["owner_pid"]:
        owner_match = _verify_process_identity(int(row["owner_pid"]), owner_proc_ident)
        if owner_match is False:
            return True, "lease expired and previous supervisor owner is confirmed dead"
        return False, "lease expired but previous supervisor owner is still alive or unverified"
    return False, "lease expired without verifiable owner or writer death"


def _acquire_lock_in_tx(
    conn: sqlite3.Connection,
    canonical_wp: str,
    task_id: str,
    ttl_seconds: int = 3600,
    *,
    allow_same_task_refresh: bool = True,
) -> None:
    if not canonical_wp:
        return
    now_ts = time.time()
    now = _utc_now()
    expires = _time_in(ttl_seconds)
    owner_id = runtime_owner_id()
    owner_pid = os.getpid()
    owner_proc_ident = _process_identity(owner_pid) or ""

    row = conn.execute(
        "SELECT * FROM supervisor_locks WHERE worktree_path = ?",
        (canonical_wp,),
    ).fetchone()
    if row is not None:
        if row["task_id"] == task_id:
            w_status = row["writer_status"] if "writer_status" in row.keys() else ""
            w_state = _writer_liveness(row["writer_pid"], row["writer_pgid"], row["writer_identity"], w_status)
            if not allow_same_task_refresh or w_state in ("alive", "unknown", "spawning"):
                raise SupervisorLockError(
                    f"task {task_id} already holds an active/unverified lock on {canonical_wp}"
                )
        else:
            can_take, reason = _can_takeover_lock_row(conn, row, now_ts)
            if not can_take:
                raise SupervisorLockError(
                    f"worktree {canonical_wp} is locked by task {row['task_id']} ({reason}); no takeover"
                )
        conn.execute("DELETE FROM supervisor_locks WHERE worktree_path = ?", (canonical_wp,))

    conn.execute(
        """INSERT INTO supervisor_locks
           (worktree_path, task_id, acquired_at, expires_at,
            owner_identity, owner_pid, owner_process_identity,
            writer_pid, writer_pgid, writer_identity, writer_status)
           VALUES (?,?,?,?,?,?,?,NULL,NULL,'','')""",
        (canonical_wp, task_id, now, expires, owner_id, owner_pid, owner_proc_ident),
    )


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------

def acquire_worktree_lock(settings: Any, worktree_path: str, task_id: str, ttl_seconds: int = 3600) -> None:
    canonical_wp = _canonical_path(worktree_path)
    if not canonical_wp:
        return
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _acquire_lock_in_tx(conn, canonical_wp, task_id, ttl_seconds=ttl_seconds)
        conn.commit()
    except SupervisorLockError:
        conn.rollback()
        raise
    except sqlite3.Error as exc:
        conn.rollback()
        raise SupervisorLockError(f"lock acquisition failed: {exc}") from exc
    finally:
        conn.close()


def record_lock_writer_pgid(
    settings: Any,
    task_id: str,
    pgid: int,
    *,
    pid: int | None = None,
    process_identity: str | None = None,
) -> None:
    """Bind a live writer process group + durable process identity to the lock
    so takeover/recovery can verify writer liveness rather than guessing."""
    if not pgid or int(pgid) <= 0:
        return
    writer_pid = int(pid) if pid else int(pgid)
    writer_ident = (
        str(process_identity)
        if process_identity is not None
        else (_process_identity(writer_pid) or "")
    )
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        t_row = conn.execute("SELECT worktree_path FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
        wp = _canonical_path(t_row["worktree_path"]) if t_row and t_row["worktree_path"] else ""
        if not wp:
            l_row = conn.execute("SELECT worktree_path FROM supervisor_locks WHERE task_id = ? LIMIT 1", (task_id,)).fetchone()
            wp = _canonical_path(l_row["worktree_path"]) if l_row else ""
        if wp:
            existing = conn.execute(
                "SELECT writer_pid, writer_pgid, writer_identity FROM supervisor_locks WHERE worktree_path = ? AND task_id = ?",
                (wp, task_id),
            ).fetchone()
            if existing is not None and existing["writer_pgid"] and int(existing["writer_pgid"]) != int(pgid):
                prev_state = _writer_liveness(existing["writer_pid"], existing["writer_pgid"], existing["writer_identity"])
                if prev_state in ("alive", "unknown"):
                    conn.rollback()
                    raise SupervisorLockError(
                        f"worktree {wp} still has {prev_state} writer pgid {existing['writer_pgid']}"
                    )
            conn.execute(
                "UPDATE supervisor_locks SET writer_pid=?, writer_pgid=?, writer_identity=?"
                " WHERE worktree_path=? AND task_id=?",
                (writer_pid, int(pgid), writer_ident, wp, task_id),
            )
        conn.commit()
    except SupervisorLockError:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _clear_lock_writer_if_matches(settings: Any, task_id: str, pgid: int) -> None:
    if not task_id:
        return
    conn = _connect(settings)
    try:
        with conn:
            conn.execute(
                "UPDATE supervisor_locks SET writer_pid=NULL, writer_pgid=NULL, writer_identity='', writer_status=''"
                " WHERE task_id=? AND (writer_pgid=? OR writer_status='spawning')",
                (task_id, int(pgid)),
            )
    finally:
        conn.close()


def _clear_lock_writer_spawning(settings: Any, task_id: str) -> None:
    if not task_id:
        return
    conn = _connect(settings)
    try:
        with conn:
            conn.execute(
                "UPDATE supervisor_locks SET writer_status='' WHERE task_id=? AND writer_status='spawning'",
                (task_id,),
            )
    finally:
        conn.close()


def lock_release_safe(settings: Any, worktree_path: str, task_id: str) -> bool:
    """Lock may only be released when writer liveness is provably 'none' or 'dead'
    and there are no pending or running executions for this task.

    Unknown/spawning liveness is NEVER safe for releasing locks.
    """
    from .executions import _LIVE
    canonical_wp = _canonical_path(worktree_path)
    if not canonical_wp:
        return True

    for handle in tuple(_LIVE.values()):
        if handle.task_id == task_id:
            if handle.proc is None:
                return False
            if handle.proc.returncode is None:
                return False

    conn = _connect_ro(settings)
    try:
        active_exec = conn.execute(
            "SELECT 1 FROM supervisor_executions WHERE task_id = ? AND status IN ('spawning', 'running') LIMIT 1",
            (task_id,),
        ).fetchone()
        if active_exec is not None:
            return False

        row = conn.execute(
            "SELECT task_id, writer_pid, writer_pgid, writer_identity, writer_status FROM supervisor_locks WHERE worktree_path = ?",
            (canonical_wp,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return True
    if row["task_id"] != task_id:
        return False
    w_status = row["writer_status"] if "writer_status" in row.keys() else ""
    w_state = _writer_liveness(row["writer_pid"], row["writer_pgid"], row["writer_identity"], w_status)
    return w_state in ("none", "dead")


def release_worktree_lock(settings: Any, worktree_path: str, task_id: str | None = None) -> bool:
    from .executions import _LIVE
    canonical_wp = _canonical_path(worktree_path)
    if not canonical_wp:
        return True
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT task_id, writer_pid, writer_pgid, writer_identity, writer_status FROM supervisor_locks WHERE worktree_path = ?",
            (canonical_wp,),
        ).fetchone()
        if row is None:
            conn.commit()
            return True
        if task_id and row["task_id"] != task_id:
            conn.commit()
            return False
        effective_tid = str(task_id or row["task_id"])
        active_exec = conn.execute(
            "SELECT 1 FROM supervisor_executions WHERE task_id = ? AND status IN ('spawning', 'running') LIMIT 1",
            (effective_tid,),
        ).fetchone()
        if active_exec is not None:
            conn.commit()
            return False
        for handle in tuple(_LIVE.values()):
            if handle.task_id == effective_tid:
                if handle.proc is None or handle.proc.returncode is None:
                    conn.commit()
                    return False
        w_status = row["writer_status"] if "writer_status" in row.keys() else ""
        w_state = _writer_liveness(row["writer_pid"], row["writer_pgid"], row["writer_identity"], w_status)
        if w_state not in ("none", "dead"):
            conn.commit()
            return False
        if task_id:
            conn.execute("DELETE FROM supervisor_locks WHERE worktree_path = ? AND task_id = ?",
                         (canonical_wp, task_id))
        else:
            conn.execute("DELETE FROM supervisor_locks WHERE worktree_path = ?", (canonical_wp,))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def active_worktree_paths(settings: Any) -> set[str]:
    conn = _connect_ro(settings)
    try:
        rows = conn.execute(
            "SELECT worktree_path FROM supervisor_tasks WHERE state IN ("
            "'queued','dispatching','analyzing','implementing','reviewing','repair_pending','waiting_user')",
        ).fetchall()
        paths: set[str] = set()
        for r in rows:
            wp = _canonical_path(r["worktree_path"])
            if wp:
                paths.add(wp)
        return paths
    finally:
        conn.close()


def has_active_task_for_worktree(settings: Any, worktree_path: str, exclude_task_id: str | None = None) -> bool:
    canonical_wp = _canonical_path(worktree_path)
    if not canonical_wp:
        return False
    conn = _connect_ro(settings)
    try:
        rows = conn.execute(
            "SELECT id, worktree_path, state FROM supervisor_tasks WHERE state IN ("
            "'queued','dispatching','analyzing','implementing','reviewing','repair_pending','waiting_user')",
        ).fetchall()
        for r in rows:
            if exclude_task_id and r["id"] == exclude_task_id:
                continue
            if _canonical_path(r["worktree_path"]) == canonical_wp:
                return True
        return False
    finally:
        conn.close()
