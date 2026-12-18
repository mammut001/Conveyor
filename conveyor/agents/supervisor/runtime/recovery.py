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
    db_running = [
        ex["execution_id"]
        for ex in list_executions(settings, task_id=task_id)
        if ex.get("status") in ("spawning", "running")
    ]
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
    recovered: list[dict[str, Any]] = []
    try:
        from conveyor.agents import supervisor_service as svc
        removed = svc.clear_stale_project_create_markers(settings)
        if removed > 0:
            log.info("removed %d stale project-create marker(s)", removed)
    except Exception:
        log.debug("stale project marker cleanup failed", exc_info=True)
    running_rows = [
        r for r in list_executions(settings, limit=500)
        if r.get("status") in ("spawning", "running")
    ]
    tasks_with_live_executions: set[str] = set()

    for row in running_rows:
        execution_id = str(row["execution_id"])
        tid = str(row.get("task_id") or "")
        pid = int(row["pid"]) if row.get("pid") else 0
        pgid = int(row["pgid"]) if row.get("pgid") else 0
        identity = str(row.get("process_identity") or "")

        if execution_id in _LIVE:
            if tid:
                tasks_with_live_executions.add(tid)
            continue

        if row.get("status") == "spawning":
            sup_owner_pid = row.get("owner_pid")
            sup_owner_ident = row.get("owner_process_identity") or ""
            sup_alive = None
            if sup_owner_pid:
                sup_alive = _owner_supervisor_alive(sup_owner_pid, sup_owner_ident)
            if sup_alive is True:
                if tid:
                    tasks_with_live_executions.add(tid)
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "kept_running",
                })
                continue
            if tid:
                tasks_with_live_executions.add(tid)
                merge_metadata(settings, tid, {
                    "recovery_limitation": "spawning execution cannot prove child dead; lock fence retained",
                })
            _update_execution(settings, execution_id, metadata={
                "recovery_limitation": "spawning_uncertain_fence_retained",
            })
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "uncertain_fence_retained",
                "limitation": "spawning_uncertain_liveness",
            })
            continue

        # Explicit caller callback overrides default owner/child probe when supplied.
        if owner_alive is not None:
            verdict = owner_alive(pid, identity)
            if verdict is True:
                if tid:
                    tasks_with_live_executions.add(tid)
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "kept_running",
                })
                continue
            if verdict is None:
                if tid:
                    tasks_with_live_executions.add(tid)
                    merge_metadata(settings, tid, {
                        "recovery_limitation": "owner_alive returned unknown (None); writer fence retained",
                    })
                _update_execution(settings, execution_id, metadata={
                    "recovery_limitation": "uncertain_liveness_fence_retained",
                })
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "kept_running",
                    "limitation": "uncertain_liveness_fence_retained",
                })
                continue
            # verdict is False: fall through to safe non-destructive / identity-checked cleanup.

        else:
            sup_owner_pid = row.get("owner_pid")
            sup_owner_ident = row.get("owner_process_identity") or ""
            if sup_owner_pid and int(sup_owner_pid) != os.getpid():
                sup_alive = _owner_supervisor_alive(sup_owner_pid, sup_owner_ident)
                if sup_alive is True:
                    if tid:
                        tasks_with_live_executions.add(tid)
                    recovered.append({
                        "task_id": tid,
                        "execution_id": execution_id,
                        "action": "kept_running",
                    })
                    continue

        # Supervisor owner is NOT holding this execution in _LIVE. Inspect child safely.
        child_match = _verify_process_identity(pid, identity) if (pid and identity) else None
        pg_state = _pgid_alive(pgid) if pgid else False

        if child_match is True:
            # Confirmed OUR stale orphaned child: safe to kill & reap its process group.
            if pgid:
                kill_process_group(pgid, graceful=True, grace_seconds=0.5, reap_children=True)
            pg_after = _pgid_alive(pgid) if pgid else False
            if pg_after is not False:
                if tid:
                    tasks_with_live_executions.add(tid)
                    merge_metadata(settings, tid, {
                        "recovery_limitation": f"stale child pgid {pgid} survived kill; writer fence retained",
                    })
                _update_execution(settings, execution_id, metadata={
                    "recovery_limitation": "pgid_survived_kill_fence_retained",
                })
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "uncertain_fence_retained",
                    "limitation": "pgid_survived_kill",
                })
                continue
            if tid and pgid:
                _clear_lock_writer_if_matches(settings, tid, pgid)
            _update_execution(
                settings,
                execution_id,
                status="failed",
                error="stale owned child terminated during startup recovery",
                metadata={"recovery_action": "stale_child_terminated", "limitations": list(RECOVERY_LIMITATIONS)},
            )
            if tid:
                task_obj = get_task(settings, tid)
                wp = _canonical_path(task_obj.get("worktree_path", "")) if task_obj else ""
                if wp and lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                try:
                    transition(
                        settings,
                        tid,
                        "interrupted",
                        stage="recovered",
                        error="supervisor restarted; stale owned child process terminated",
                    )
                except SupervisorStateError:
                    pass
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "interrupted",
                "detail": "stale_owned_child_terminated",
            })
            continue

        if child_match is False:
            # Either child died (ESRCH / reboot) OR PID was reused by an unrelated process.
            # NEVER signal pid when child_match is False unless pid itself is gone AND
            # same-boot pgid still holds our orphaned descendants.
            pid_kind, _ = _inspect_pid_kernel(pid) if pid else ("dead", {})
            if _identity_boot_mismatch(identity):
                writer_dead = True
                note = "previous_boot"
            elif pid_kind == "alive":
                # PID identity mismatch on live process -> PID was reused! NEVER signal it!
                writer_dead = not pgid or pgid == pid or pg_state is False
                note = "stale_pid_reused_unrelated_untouched"
            elif pg_state is False or not pgid:
                writer_dead = True
                note = "process_gone"
            elif pg_state is True and pid_kind in ("dead", "zombie") and pgid == pid and _parse_identity_parts(identity) is not None:
                # Leader PID is gone on the same boot, so kernel has NOT recycled PID == PGID;
                # surviving processes in pgid are orphaned descendants of our execution.
                kill_process_group(pgid, graceful=True, grace_seconds=0.5, reap_children=True)
                writer_dead = _pgid_alive(pgid) is False
                note = "orphan_descendants_terminated" if writer_dead else "orphan_descendants_survived"
            else:
                writer_dead = False
                note = "uncertain_group_liveness"

            if not writer_dead:
                if tid:
                    tasks_with_live_executions.add(tid)
                    merge_metadata(settings, tid, {
                        "recovery_limitation": f"cannot prove writer dead ({note}); lock fence retained",
                    })
                _update_execution(settings, execution_id, metadata={
                    "recovery_limitation": note,
                })
                recovered.append({
                    "task_id": tid,
                    "execution_id": execution_id,
                    "action": "uncertain_fence_retained",
                    "limitation": note,
                })
                continue

            if tid and pgid:
                _clear_lock_writer_if_matches(settings, tid, pgid)
            _update_execution(
                settings,
                execution_id,
                status="failed",
                error=f"executor process ended before result was recorded ({note})",
                metadata={"recovery_action": note},
            )
            if tid:
                task_obj = get_task(settings, tid)
                wp = _canonical_path(task_obj.get("worktree_path", "")) if task_obj else ""
                if wp and lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                try:
                    transition(
                        settings,
                        tid,
                        "interrupted",
                        stage="recovered",
                        error=f"process restarted; executor process proven gone ({note})",
                    )
                except SupervisorStateError:
                    pass
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "interrupted",
                "detail": note,
            })
            continue

        # child_match is None (missing/unverifiable identity or EPERM).
        pid_gone = (not pid) or (_inspect_pid_kernel(pid)[0] == "dead")
        pg_gone = (not pgid) or (pg_state is False)
        if pid_gone and pg_gone and owner_alive is None:
            _update_execution(
                settings,
                execution_id,
                status="failed",
                error="executor process gone at recovery (no live pid/pgid)",
            )
            if tid:
                task_obj = get_task(settings, tid)
                wp = _canonical_path(task_obj.get("worktree_path", "")) if task_obj else ""
                if wp and lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                try:
                    transition(
                        settings,
                        tid,
                        "interrupted",
                        stage="recovered",
                        error="process restarted; executor pid/pgid gone",
                    )
                except SupervisorStateError:
                    pass
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "interrupted",
                "detail": "unidentified_pid_gone",
            })
        else:
            # Unknown liveness: NEVER kill and NEVER release the lock!
            log.warning(
                "supervisor: execution %s has unverifiable process identity; "
                "not restarted, not signalled, and lock fence retained",
                execution_id,
            )
            if tid:
                tasks_with_live_executions.add(tid)
                merge_metadata(settings, tid, {
                    "recovery_limitation": (
                        "execution has unknown/unverifiable process liveness; "
                        "worktree lock fence retained fail-closed"
                    ),
                })
            _update_execution(settings, execution_id, metadata={
                "recovery_limitation": "unknown_process_liveness_fence_retained",
            })
            recovered.append({
                "task_id": tid,
                "execution_id": execution_id,
                "action": "kept_running",
                "limitation": "unknown_process_liveness_fence_retained",
            })

    # Reconcile orphaned tasks stuck in any in-flight stage ('dispatching',
    # 'analyzing', 'implementing', 'reviewing', 'repair_pending') without a live flow.
    for stage_state in _INFLIGHT_STAGE_STATES:
        for task in list_tasks(settings, state=stage_state, limit=500):
            tid = task["id"]
            if tid in _ACTIVE_FLOW_TASKS or tid in tasks_with_live_executions:
                continue
            meta = task.get("metadata") or {}
            f_pid = meta.get("flow_owner_pid")
            f_ident = meta.get("flow_owner_identity") or ""
            if owner_alive is None and f_pid and int(f_pid) != os.getpid():
                if _owner_supervisor_alive(f_pid, f_ident) is True:
                    continue
            has_running = any(
                e.get("status") in ("spawning", "running")
                for e in list_executions(settings, task_id=tid)
            )
            if has_running:
                continue
            wp = _canonical_path(task.get("worktree_path", ""))
            lock_freed = True
            if wp:
                if lock_release_safe(settings, wp, tid):
                    release_worktree_lock(settings, wp, tid)
                else:
                    lock_freed = False
                    merge_metadata(settings, tid, {
                        "recovery_limitation": "task interrupted but worktree lock retained due to unverified writer",
                    })
            try:
                transition(
                    settings,
                    tid,
                    "interrupted",
                    stage="recovered",
                    error=f"supervisor restarted while task was in '{stage_state}'",
                )
            except SupervisorStateError:
                pass
            recovered.append({
                "task_id": tid,
                "execution_id": "",
                "action": "interrupted",
                "lock_released": lock_freed,
            })
    return recovered
