from __future__ import annotations

import logging
import os
from typing import Any, Callable, Iterator, Protocol

from .executions import (
    _ACTIVE_FLOW_TASKS,
    _LIVE,
    _update_execution,
    cancel_execution,
    list_executions,
)
from .locks import (
    _clear_lock_writer_if_matches,
    lock_release_safe,
    release_worktree_lock,
)
from .models import (
    RECOVERY_LIMITATIONS,
    SupervisorStateError,
    TERMINAL_STATES,
    _INFLIGHT_STAGE_STATES,
)
from .process import (
    _identity_boot_mismatch,
    _inspect_pid_kernel,
    _parse_identity_parts,
    _pgid_alive,
    _verify_process_identity,
    kill_process_group,
)
from .store import (
    _canonical_path,
)
from .tasks import (
    get_task,
    list_tasks,
    merge_metadata,
    transition,
)

log = logging.getLogger("agent_supervisor")

def cancel_task(settings: Any, task_id: str, reason: str = "cancelled by user") -> dict[str, Any]:
    task = get_task(settings, task_id)
    if task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    # Signal any in-memory live handles bound to this task immediately (even if still spawning).
    live_ids = [eid for eid, h in tuple(_LIVE.items()) if h.task_id == task_id]
    db_running = [ex["execution_id"] for ex in _open_executions(settings, task_id=task_id)]
    seen_ids: set[str] = set()
    for eid in [*live_ids, *db_running]:
        if eid not in seen_ids:
            seen_ids.add(eid)
            cancel_execution(settings, eid, reason=reason)

    cur_task = get_task(settings, task_id) or task
    if cur_task.get("state") not in TERMINAL_STATES:
        try:
            transition(settings, task_id, "cancelled", stage="cancelled", error=reason)
        except SupervisorStateError:
            pass

    wp = _canonical_path((get_task(settings, task_id) or cur_task).get("worktree_path", ""))
    if wp and lock_release_safe(settings, wp, task_id):
        release_worktree_lock(settings, wp, task_id)
    return get_task(settings, task_id) or {}


# ---------------------------------------------------------------------------
# Startup & worker reconciliation
# ---------------------------------------------------------------------------

def _open_executions(settings: Any, task_id: str | None = None) -> list[dict[str, Any]]:
    rows = (
        list_executions(settings, task_id=task_id, status="spawning", limit=-1)
        + list_executions(settings, task_id=task_id, status="running", limit=-1)
    )
    rows.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    return rows


def _owner_supervisor_alive(owner_pid: Any, owner_proc_identity: Any) -> bool | None:
    if not owner_pid or not owner_proc_identity:
        return None
    try:
        pid_i = int(owner_pid)
    except (TypeError, ValueError):
        return None
    if pid_i == os.getpid():
        # Current process: caller checks _LIVE / _ACTIVE_FLOW_TASKS separately.
        return True
    return _verify_process_identity(pid_i, str(owner_proc_identity))


def _dead_writer_verdict(
    pid: int,
    pgid: int,
    identity: str,
    pg_state: bool | None,
) -> tuple[bool, str, bool]:
    # Decide only; the caller performs any group kill and re-reads _pgid_alive.
    pid_kind, _ = _inspect_pid_kernel(pid) if pid else ("dead", {})
    if _identity_boot_mismatch(identity):
        return True, "previous_boot", False
    if pid_kind == "alive":
        # PID identity mismatch on live process -> PID was reused; never signal it.
        return (not pgid or pgid == pid or pg_state is False), "stale_pid_reused_unrelated_untouched", False
    if pg_state is False or not pgid:
        return True, "process_gone", False
    if pg_state is True and pid_kind in ("dead", "zombie") and pgid == pid and _parse_identity_parts(identity) is not None:
        # Leader PID is gone on the same boot, so kernel has not recycled PID == PGID;
        # surviving processes in pgid are orphaned descendants of this execution.
        return False, "", True
    return False, "uncertain_group_liveness", False


class _Recovery:
    def __init__(self, settings: Any, owner_alive: Any = None) -> None:
        self.settings = settings
        self.owner_alive = owner_alive
        self.recovered: list[dict[str, Any]] = []
        self.live_tasks: set[str] = set()

    def keep(self, row: dict[str, Any], *, limitation: str | None = None) -> None:
        tid = str(row.get("task_id") or "")
        if tid:
            self.live_tasks.add(tid)
        entry: dict[str, Any] = {
            "task_id": tid,
            "execution_id": str(row["execution_id"]),
            "action": "kept_running",
        }
        if limitation is not None:
            entry["limitation"] = limitation
        self.recovered.append(entry)

    def retain_fence(
        self,
        row: dict[str, Any],
        *,
        action: str,
        task_note: str,
        execution_note: str,
        limitation: str,
    ) -> None:
        execution_id = str(row["execution_id"])
        tid = str(row.get("task_id") or "")
        if tid:
            self.live_tasks.add(tid)
            merge_metadata(self.settings, tid, {"recovery_limitation": task_note})
        _update_execution(self.settings, execution_id, metadata={
            "recovery_limitation": execution_note,
        })
        self.recovered.append({
            "task_id": tid,
            "execution_id": execution_id,
            "action": action,
            "limitation": limitation,
        })

    def interrupt(
        self,
        row: dict[str, Any],
        *,
        error: str,
        task_error: str,
        detail: str,
        metadata: dict[str, Any] | None = None,
        clear_writer: bool,
    ) -> None:
        execution_id = str(row["execution_id"])
        tid = str(row.get("task_id") or "")
        pgid = int(row["pgid"]) if row.get("pgid") else 0
        if clear_writer and tid and pgid:
            _clear_lock_writer_if_matches(self.settings, tid, pgid)
        _update_execution(
            self.settings,
            execution_id,
            status="failed",
            error=error,
            metadata=metadata,
        )
        if tid:
            task_obj = get_task(self.settings, tid)
            wp = _canonical_path(task_obj.get("worktree_path", "")) if task_obj else ""
            if wp and lock_release_safe(self.settings, wp, tid):
                release_worktree_lock(self.settings, wp, tid)
            try:
                transition(
                    self.settings,
                    tid,
                    "interrupted",
                    stage="recovered",
                    error=task_error,
                )
            except SupervisorStateError:
                pass
        self.recovered.append({
            "task_id": tid,
            "execution_id": execution_id,
            "action": "interrupted",
            "detail": detail,
        })

    def recover_execution(self, row: dict[str, Any]) -> None:
        execution_id = str(row["execution_id"])
        tid = str(row.get("task_id") or "")
        pid = int(row["pid"]) if row.get("pid") else 0
        pgid = int(row["pgid"]) if row.get("pgid") else 0
        identity = str(row.get("process_identity") or "")

        if execution_id in _LIVE:
            if tid:
                self.live_tasks.add(tid)
            return

        if row.get("status") == "spawning":
            sup_owner_pid = row.get("owner_pid")
            sup_owner_ident = row.get("owner_process_identity") or ""
            sup_alive = _owner_supervisor_alive(sup_owner_pid, sup_owner_ident) if sup_owner_pid else None
            if sup_alive is True:
                self.keep(row)
                return
            self.retain_fence(
                row,
                action="uncertain_fence_retained",
                task_note="spawning execution cannot prove child dead; lock fence retained",
                execution_note="spawning_uncertain_fence_retained",
                limitation="spawning_uncertain_liveness",
            )
            return

        # Explicit caller callback overrides default owner probe when supplied.
        if self.owner_alive is not None:
            verdict = self.owner_alive(pid, identity)
            if verdict is True:
                self.keep(row)
                return
            if verdict is None:
                self.retain_fence(
                    row,
                    action="kept_running",
                    task_note="owner_alive returned unknown (None); writer fence retained",
                    execution_note="uncertain_liveness_fence_retained",
                    limitation="uncertain_liveness_fence_retained",
                )
                return
            # verdict is False: skip other-supervisor check and go to child checks.
        else:
            sup_owner_pid = row.get("owner_pid")
            sup_owner_ident = row.get("owner_process_identity") or ""
            if sup_owner_pid and int(sup_owner_pid) != os.getpid():
                if _owner_supervisor_alive(sup_owner_pid, sup_owner_ident) is True:
                    self.keep(row)
                    return

        child_match = _verify_process_identity(pid, identity) if (pid and identity) else None
        pg_state = _pgid_alive(pgid) if pgid else False

        if child_match is True:
            if pgid:
                kill_process_group(pgid, graceful=True, grace_seconds=0.5, reap_children=True)
            pg_after = _pgid_alive(pgid) if pgid else False
            if pg_after is not False:
                self.retain_fence(
                    row,
                    action="uncertain_fence_retained",
                    task_note=f"stale child pgid {pgid} survived kill; writer fence retained",
                    execution_note="pgid_survived_kill_fence_retained",
                    limitation="pgid_survived_kill",
                )
                return
            self.interrupt(
                row,
                error="stale owned child terminated during startup recovery",
                task_error="supervisor restarted; stale owned child process terminated",
                detail="stale_owned_child_terminated",
                metadata={"recovery_action": "stale_child_terminated", "limitations": list(RECOVERY_LIMITATIONS)},
                clear_writer=True,
            )
            return

        if child_match is False:
            writer_dead, note, kill_group = _dead_writer_verdict(pid, pgid, identity, pg_state)
            if kill_group:
                kill_process_group(pgid, graceful=True, grace_seconds=0.5, reap_children=True)
                writer_dead = _pgid_alive(pgid) is False
                note = "orphan_descendants_terminated" if writer_dead else "orphan_descendants_survived"
            if not writer_dead:
                self.retain_fence(
                    row,
                    action="uncertain_fence_retained",
                    task_note=f"cannot prove writer dead ({note}); lock fence retained",
                    execution_note=note,
                    limitation=note,
                )
                return
            self.interrupt(
                row,
                error=f"executor process ended before result was recorded ({note})",
                task_error=f"process restarted; executor process proven gone ({note})",
                detail=note,
                metadata={"recovery_action": note},
                clear_writer=True,
            )
            return

        # child_match is None (missing/unverifiable identity or EPERM).
        pid_gone = (not pid) or (_inspect_pid_kernel(pid)[0] == "dead")
        pg_gone = (not pgid) or (pg_state is False)
        if pid_gone and pg_gone and self.owner_alive is None:
            self.interrupt(
                row,
                error="executor process gone at recovery (no live pid/pgid)",
                task_error="process restarted; executor pid/pgid gone",
                detail="unidentified_pid_gone",
                clear_writer=False,
            )
            return
        log.warning(
            "supervisor: execution %s has unverifiable process identity; "
            "not restarted, not signalled, and lock fence retained",
            execution_id,
        )
        self.retain_fence(
            row,
            action="kept_running",
            task_note=(
                "execution has unknown/unverifiable process liveness; "
                "worktree lock fence retained fail-closed"
            ),
            execution_note="unknown_process_liveness_fence_retained",
            limitation="unknown_process_liveness_fence_retained",
        )

    def interrupt_orphaned_tasks(self) -> None:
        # Reconcile orphaned tasks stuck in any in-flight stage without a live flow.
        for stage_state in _INFLIGHT_STAGE_STATES:
            for task in list_tasks(self.settings, state=stage_state, limit=500):
                tid = task["id"]
                if tid in _ACTIVE_FLOW_TASKS or tid in self.live_tasks:
                    continue
                meta = task.get("metadata") or {}
                f_pid = meta.get("flow_owner_pid")
                f_ident = meta.get("flow_owner_identity") or ""
                if self.owner_alive is None and f_pid and int(f_pid) != os.getpid():
                    if _owner_supervisor_alive(f_pid, f_ident) is True:
                        continue
                if _open_executions(self.settings, task_id=tid):
                    continue
                wp = _canonical_path(task.get("worktree_path", ""))
                lock_freed = True
                if wp:
                    if lock_release_safe(self.settings, wp, tid):
                        release_worktree_lock(self.settings, wp, tid)
                    else:
                        lock_freed = False
                        merge_metadata(self.settings, tid, {
                            "recovery_limitation": "task interrupted but worktree lock retained due to unverified writer",
                        })
                try:
                    transition(
                        self.settings,
                        tid,
                        "interrupted",
                        stage="recovered",
                        error=f"supervisor restarted while task was in '{stage_state}'",
                    )
                except SupervisorStateError:
                    pass
                self.recovered.append({
                    "task_id": tid,
                    "execution_id": "",
                    "action": "interrupted",
                    "lock_released": lock_freed,
                })


def recover_on_startup(settings: Any, *, owner_alive: Any = None) -> list[dict[str, Any]]:
    """Reconcile in-flight executions and stuck non-queued tasks consistently.

    Guarantees (see ``RECOVERY_LIMITATIONS``):
    - Never restarts or kills an execution actively owned by this process or
      another verified live supervisor owner.
    - Safely terminates and reaps stale orphaned children ONLY when durable
      process identity matches ``row['pid']`` (never kills a reused PID).
    - Retains uncertain writer fences when process/group liveness cannot be
      proven dead (missing/unverifiable identity or surviving unkillable group).
    - Terminalizes orphaned tasks stuck in ``dispatching``, ``analyzing``,
      ``implementing``, ``reviewing``, or ``repair_pending`` to ``interrupted``.
    """
    try:
        from conveyor.agents import supervisor_service as svc
        removed = svc.clear_stale_project_create_markers(settings)
        if removed > 0:
            log.info("removed %d stale project-create marker(s)", removed)
    except Exception:
        log.debug("stale project marker cleanup failed", exc_info=True)
    recovery = _Recovery(settings, owner_alive=owner_alive)
    for row in _open_executions(settings):
        recovery.recover_execution(row)
    recovery.interrupt_orphaned_tasks()
    return recovery.recovered
