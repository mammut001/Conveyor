from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

from .locks import (
    _clear_lock_writer_if_matches,
)
from .models import (
    TERMINAL_STATES,
)
from .process import (
    _pgid_alive,
    _process_identity,
    _verify_process_identity,
    kill_process_group,
    runtime_owner_id,
)
from .store import (
    _connect,
    _connect_ro,
    _db_path,
    _utc_now,
)
from .usage import (
    _store_execution_usage,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Execution registry + cancel
# ---------------------------------------------------------------------------

class _LiveHandle:
    __slots__ = (
        "execution_id",
        "proc",
        "pid",
        "pgid",
        "process_identity",
        "task_id",
        "worktree_path",
        "role",
        "cancel_requested",
        "cancel_reason",
        "killed",
        "loop",
    )

    def __init__(
        self,
        execution_id: str,
        proc: asyncio.subprocess.Process | None,
        task_id: str,
        worktree_path: str,
        role: str,
    ) -> None:
        self.execution_id = execution_id
        self.proc = proc
        self.pid: int | None = proc.pid if proc is not None else None
        self.pgid: int | None = proc.pid if proc is not None else None
        self.process_identity: str = ""
        self.task_id = task_id
        self.worktree_path = worktree_path
        self.role = role
        self.cancel_requested = False
        self.cancel_reason = ""
        self.killed = False
        self.loop = asyncio.get_running_loop()

    def bind_process(
        self,
        proc: asyncio.subprocess.Process,
        *,
        pgid: int,
        process_identity: str,
    ) -> None:
        self.proc = proc
        self.pid = proc.pid
        self.pgid = pgid
        self.process_identity = process_identity


_LIVE: dict[str, _LiveHandle] = {}
_ACTIVE_FLOW_TASKS: set[str] = set()


def _executions_db_path(settings: Any) -> Path:
    return _db_path(settings)


def list_executions(settings: Any, *, task_id: str | None = None,
                    status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    conn = _connect_ro(settings)
    try:
        sql = "SELECT * FROM supervisor_executions"
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY started_at DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def cancel_execution(settings: Any, execution_id: str, *, reason: str = "cancelled") -> bool:
    """Requesting cancellation is terminal: the resulting subprocess outcome
    can never upgrade a cancelled execution to success. Verifies durable process
    identity before signalling any external PID/PGID so a recycled PID is never killed."""
    handle = _LIVE.get(execution_id)
    if handle is not None:
        handle.cancel_requested = True
        handle.cancel_reason = reason

    row = _execution_row(settings, execution_id)
    if row is None:
        if handle is not None and handle.proc is not None and handle.proc.returncode is None and handle.pgid:
            kill_process_group(handle.pgid)
            handle.killed = True
            return True
        return handle is not None

    cur_status = str(row.get("status") or "")
    if cur_status not in ("spawning", "running"):
        return cur_status == "cancelled"

    pgid = int(row["pgid"]) if row.get("pgid") else (handle.pgid if handle else None)
    pid = int(row["pid"]) if row.get("pid") else (handle.pid if handle else None)
    proc_ident = str(row.get("process_identity") or (handle.process_identity if handle else "") or "")

    can_signal = False
    if handle is not None and handle.proc is not None and handle.proc.returncode is None:
        # Unreaped child of this process: kernel guarantees PID/PGID cannot be recycled.
        can_signal = True
    elif pid and proc_ident and _verify_process_identity(pid, proc_ident) is True:
        can_signal = True

    if can_signal and pgid:
        kill_process_group(pgid)
        if handle is not None:
            handle.killed = True
        if row.get("task_id") and _pgid_alive(pgid) is False:
            _clear_lock_writer_if_matches(settings, str(row["task_id"]), pgid)

    new_status = "cancelled" if (handle is None and (not pgid or _pgid_alive(pgid) is False or _verify_process_identity(pid, proc_ident) is False)) else None
    _update_execution(
        settings,
        execution_id,
        status=new_status,
        error=reason if new_status == "cancelled" else None,
        metadata={
            "cancellation_requested": reason,
            "signal_skipped_unverified_identity": not can_signal and bool(pgid),
        },
    )
    return True


def _execution_row(settings: Any, execution_id: str) -> dict[str, Any] | None:
    conn = _connect_ro(settings)
    try:
        row = conn.execute("SELECT * FROM supervisor_executions WHERE execution_id = ?",
                           (execution_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _update_execution(settings: Any, execution_id: str, *, status: str | None = None,
                      exit_code: int | None = None, error: str | None = None,
                      result_path: str | None = None, evidence_path: str | None = None,
                      metadata: dict[str, Any] | None = None,
                      usage: Any = None) -> None:
    """Finalize an execution row.

    ``usage`` is the parsed per-run token usage (``meta['usage']`` from
    ``_parse_pi_stream``). It is persisted in the SAME transaction as the status
    update, so a recorded run always carries its cost. Runs whose executor
    reported no usage store nothing (never a fabricated zero).
    """
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, error, metadata_json, finished_at, task_id, role, executor, model"
            " FROM supervisor_executions WHERE execution_id = ?",
            (execution_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return
        try:
            meta = dict(json.loads(row["metadata_json"] or "{}"))
        except Exception:
            meta = {}
        cancel_sticky = (
            row["status"] == "cancelled"
            or bool(meta.get("cancellation_requested"))
        )
        effective_status = status
        if cancel_sticky and status is not None and status != "cancelled":
            effective_status = "cancelled"

        fields: dict[str, Any] = {}
        if effective_status is not None:
            fields["status"] = effective_status
            if effective_status in ("finished", "failed", "cancelled", "timeout"):
                fields["finished_at"] = row["finished_at"] or _utc_now()
            else:
                fields["finished_at"] = None
        if exit_code is not None:
            fields["exit_code"] = int(exit_code)
        if error is not None:
            if not (cancel_sticky and row["status"] == "cancelled" and row["error"]):
                fields["error"] = redact_text(truncate(error, 2000))
        elif effective_status == "cancelled" and not row["error"] and meta.get("cancellation_requested"):
            fields["error"] = redact_text(truncate(str(meta["cancellation_requested"]), 2000))
        if result_path is not None:
            fields["result_path"] = result_path
        if evidence_path is not None:
            fields["evidence_path"] = evidence_path
        if metadata:
            meta.update(metadata)
            fields["metadata_json"] = json.dumps(meta, ensure_ascii=False)
        if fields:
            assignments = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE supervisor_executions SET {assignments} WHERE execution_id = ?",
                (*fields.values(), execution_id),
            )
        _store_execution_usage(
            conn,
            execution_id=execution_id,
            task_id=str(row["task_id"] or ""),
            role=str(row["role"] or ""),
            executor=str(row["executor"] or ""),
            model=str(row["model"] or ""),
            usage=usage,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reserve_execution(
    settings: Any,
    *,
    execution_id: str,
    task_id: str,
    role: RoleConfig,
    executor: str,
    prompt_sha: str,
    owner_id: str,
    owner_pid: int,
    owner_identity: str,
    started: str,
    spawn_digest: str,
) -> tuple[str, str]:
    """Reserve a 'spawning' execution row before fork/exec.

    Returns ``(spawn_digest, terminal_state)``. When ``terminal_state`` is
    non-empty the task is already terminal and nothing was inserted.
    """
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if task_id:
            t_row = conn.execute(
                "SELECT state, metadata_json FROM supervisor_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if t_row is not None:
                if t_row["state"] in TERMINAL_STATES:
                    conn.rollback()
                    return spawn_digest, str(t_row["state"])
                if not spawn_digest:
                    try:
                        t_meta = json.loads(t_row["metadata_json"] or "{}")
                        if t_meta.get("discussion_digest"):
                            spawn_digest = str(t_meta["discussion_digest"])
                    except Exception:
                        pass

        initial_exec_meta: dict[str, Any] = {}
        if spawn_digest:
            initial_exec_meta["discussion_digest"] = spawn_digest

        conn.execute(
            """INSERT INTO supervisor_executions
               (execution_id, task_id, role, executor, model, prompt_sha256,
                pid, pgid, process_identity, owner_id, owner_pid, owner_process_identity,
                status, started_at, finished_at, metadata_json)
               VALUES (?,?,?,?,?,?,NULL,NULL,'',?,?,?,'spawning',?,NULL,?)""",
            (
                execution_id,
                task_id,
                role.name,
                executor,
                role.model or "",
                prompt_sha,
                owner_id,
                owner_pid,
                owner_identity,
                started,
                json.dumps(initial_exec_meta, ensure_ascii=False),
            ),
        )
        if task_id:
            conn.execute(
                "UPDATE supervisor_locks SET writer_status = 'spawning' WHERE task_id = ?",
                (task_id,),
            )
        conn.commit()
        return spawn_digest, ""
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _register_spawned_execution(
    settings: Any,
    *,
    execution_id: str,
    task_id: str,
    role: RoleConfig,
    executors: str,
    prompt_sha: str,
    pid: int,
    pgid: int,
    proc_identity: str,
    started: str,
    handle: _LiveHandle,
) -> bool:
    """Atomically register execution row and bind writer PGID/identity on lock."""
    owner_id = runtime_owner_id()
    owner_pid = os.getpid()
    owner_proc_ident = _process_identity(owner_pid) or ""
    writer_bound = False
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        task_meta: dict[str, Any] = {}
        if task_id:
            t_row = conn.execute(
                "SELECT state, metadata_json FROM supervisor_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if t_row is not None:
                if t_row["state"] in ("cancelled", "interrupted"):
                    handle.cancel_requested = True
                    if not handle.cancel_reason:
                        handle.cancel_reason = f"task already {t_row['state']}"
                try:
                    task_meta = json.loads(t_row["metadata_json"] or "{}")
                except Exception:
                    task_meta = {}

        init_status = "cancelled" if handle.cancel_requested else "running"
        init_meta: dict[str, Any] = {}
        if task_meta.get("discussion_digest"):
            init_meta["discussion_digest"] = str(task_meta["discussion_digest"])
        if handle.cancel_requested:
            init_meta["cancellation_requested"] = handle.cancel_reason or "cancelled"

        existing = conn.execute(
            "SELECT execution_id, metadata_json FROM supervisor_executions WHERE execution_id = ?",
            (execution_id,),
        ).fetchone()

        if existing is not None:
            try:
                merged_meta = dict(json.loads(existing["metadata_json"] or "{}"))
            except Exception:
                merged_meta = {}
            merged_meta.update(init_meta)
            conn.execute(
                """UPDATE supervisor_executions SET
                   pid = ?, pgid = ?, process_identity = ?,
                   status = ?, finished_at = ?, metadata_json = ?
                   WHERE execution_id = ?""",
                (
                    int(pid),
                    int(pgid),
                    proc_identity,
                    init_status,
                    started if init_status == "cancelled" else None,
                    json.dumps(merged_meta, ensure_ascii=False),
                    execution_id,
                ),
            )
        else:
            conn.execute(
                """INSERT INTO supervisor_executions
                   (execution_id, task_id, role, executor, model, prompt_sha256,
                    pid, pgid, process_identity, owner_id, owner_pid, owner_process_identity,
                    status, started_at, finished_at, metadata_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    execution_id,
                    task_id,
                    role.name,
                    executors,
                    role.model or "",
                    prompt_sha,
                    int(pid),
                    int(pgid),
                    proc_identity,
                    owner_id,
                    owner_pid,
                    owner_proc_ident,
                    init_status,
                    started,
                    started if init_status == "cancelled" else None,
                    json.dumps(init_meta, ensure_ascii=False),
                ),
            )
        if task_id and not handle.cancel_requested:
            cur = conn.execute(
                "UPDATE supervisor_locks SET writer_pid = ?, writer_pgid = ?, writer_identity = ?, writer_status = 'running'"
                " WHERE task_id = ?",
                (int(pid), int(pgid), proc_identity, task_id),
            )
            writer_bound = cur.rowcount > 0
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return writer_bound
