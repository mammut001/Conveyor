from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

from .locks import (
    _acquire_lock_in_tx,
    _can_takeover_lock_row,
    has_active_task_for_worktree,
)
from .models import (
    MAX_REPAIR_ROUNDS_DEFAULT,
    MAX_STORED_OUTPUT_CHARS,
    ROLES,
    RoleConfig,
    SupervisorLockError,
    SupervisorStateError,
    TASK_STATES,
    TERMINAL_STATES,
    _validate_role_policy,
)
from .process import (
    _process_identity,
    runtime_owner_id,
)
from .roles import (
    analysis_model,
    chat_model,
    implementation_executor_name,
    load_roles,
    max_repair_rounds,
    task_timeout,
)
from .snapshot import (
    _is_valid_git_sha,
    _is_valid_sha256_hex,
    target_identity,
)
from .store import (
    _canonical_path,
    _connect,
    _connect_ro,
    _row_to_dict,
    _utc_now,
)
from .usage import (
    _usage_for_tasks,
    empty_usage,
)
from .worktree import (
    create_worktree,
    validate_worktree,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Task lifecycle
# ---------------------------------------------------------------------------

def create_task(settings: Any, *, goal: str, repo_path: str, worktree_path: str = "",
                branch: str = "", base_sha: str = "", metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    if not goal or not str(goal).strip():
        raise SupervisorStateError("goal is required")
    if not repo_path or not str(repo_path).strip():
        raise SupervisorStateError("repo_path is required")
    canon_repo = _canonical_path(repo_path)
    canon_wt = _canonical_path(worktree_path) if worktree_path else ""
    task_id = f"sup-{int(time.time() * 1000)}-{os.urandom(4).hex()}"
    now = _utc_now()
    meta = dict(metadata or {})
    for forbidden_key in ("validation_commands", "commands", "validation_argv"):
        if forbidden_key in meta:
            raise SupervisorStateError(
                f"{forbidden_key!r} is operator-configured only and cannot be supplied in task metadata"
            )
    conn = _connect(settings)
    try:
        with conn:
            conn.execute(
                """INSERT INTO supervisor_tasks
                   (id, goal, repo_path, worktree_path, branch, base_sha, current_sha,
                    state, stage, coordinator_model, analyst_model, implementer_executor,
                    reviewer_model, repair_round, max_repair_rounds, created_at, updated_at, metadata_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, str(goal).strip(), canon_repo, canon_wt, str(branch or ""),
                 str(base_sha or ""), str(base_sha or ""), "pending_dispatch", "dispatch",
                 chat_model(settings) or "", analysis_model(settings) or "",
                 implementation_executor_name(settings), analysis_model(settings) or "",
                 0, max_repair_rounds(settings), now, now, json.dumps(meta, ensure_ascii=False)),
            )
    finally:
        conn.close()
    return get_task(settings, task_id) or {}


def queue_task(settings: Any, task_id: str, *, worktree_path: str | None = None,
               branch: str | None = None, acceptance_criteria: str = "",
               goal: str | None = None,
               roles: dict[str, Any] | None = None) -> dict[str, Any]:
    """Accepted-by-runtime queueing: real validation BEFORE accepting, then a
    terminal-queue state the worker owns. Returns the queued task.

    `roles` may override the executor/model/location per role (from the operator);
    anything unknown or unavailable fails here, before dispatch.
    """
    from .executors import get_executor
    task = get_task(settings, task_id)
    if task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    if task.get("state") not in ("pending_dispatch", "waiting_user", "queued"):
        raise SupervisorStateError(
            f"task {task_id} is {task.get('state')!r}, not queueable")
    raw_wp = worktree_path if worktree_path is not None else task.get("worktree_path", "")
    wp = _canonical_path(raw_wp) if raw_wp else ""
    if wp and has_active_task_for_worktree(settings, wp, exclude_task_id=task_id):
        raise SupervisorLockError(f"worktree {wp} already has an active supervisor task")
    roles_cfg = load_roles(settings)
    if roles:
        for role_name, spec in roles.items():
            if role_name not in ROLES:
                raise SupervisorStateError(f"unknown role: {role_name}")
            base_role = roles_cfg[role_name]
            if isinstance(spec, str):
                exec_clean = spec.strip()
                if not exec_clean:
                    raise SupervisorStateError(f"executor for role {role_name} is required")
                roles_cfg[role_name] = RoleConfig(
                    name=role_name,
                    executor=exec_clean,
                    model=base_role.model if exec_clean.lower() == base_role.executor.lower() else None,
                    tools=list(base_role.tools),
                    location=base_role.location,
                )
            elif isinstance(spec, dict):
                disallowed_keys = sorted(set(spec.keys()) - {"executor", "model"})
                if disallowed_keys:
                    raise SupervisorStateError(
                        f"role override for {role_name} only permits 'executor' and 'model'; "
                        f"rejected keys: {','.join(disallowed_keys)}"
                    )
                exec_name = str(spec.get("executor") or base_role.executor).strip()
                if not exec_name:
                    raise SupervisorStateError(f"executor for role {role_name} is required")
                default_model = base_role.model if exec_name.lower() == base_role.executor.lower() else None
                roles_cfg[role_name] = RoleConfig(
                    name=role_name,
                    executor=exec_name,
                    model=spec.get("model", default_model),
                    tools=list(base_role.tools),
                    location=base_role.location,
                )
            else:
                raise SupervisorStateError(f"invalid role override for {role_name}")
    for role_name in ROLES:
        ok_pol, reason_pol = _validate_role_policy(roles_cfg[role_name])
        if not ok_pol:
            raise SupervisorStateError(reason_pol)
    # Request-time validation BEFORE mutating or creating worktrees.
    for role_name in ("analyst", "implementer", "reviewer"):
        cfg = roles_cfg[role_name]
        ok, reason = get_executor(settings, cfg.executor).available()
        if not ok:
            raise SupervisorStateError(
                f"{role_name} executor '{cfg.executor}' unavailable: {reason}")
    repo_path = _canonical_path(task.get("repo_path", ""))
    wp2 = wp or create_worktree(settings, repo_path, task_id)
    wp2 = _canonical_path(wp2)
    ok, reason = validate_worktree(settings, repo_path, wp2)
    if not ok:
        raise SupervisorStateError(reason)
    identity = target_identity(wp2)
    now = _utc_now()
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state, metadata_json, branch FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            conn.rollback()
            raise SupervisorStateError(f"task not found: {task_id}")
        if row["state"] not in ("pending_dispatch", "waiting_user", "queued"):
            conn.rollback()
            raise SupervisorStateError(f"task {task_id} is {row['state']!r}, not queueable")
        active_conflict = conn.execute(
            "SELECT id FROM supervisor_tasks WHERE worktree_path = ? AND id != ?"
            " AND state IN ('queued','dispatching','analyzing','implementing','reviewing','repair_pending','waiting_user')"
            " LIMIT 1",
            (wp2, task_id),
        ).fetchone()
        if active_conflict is not None:
            conn.rollback()
            raise SupervisorLockError(f"worktree {wp2} already has an active supervisor task ({active_conflict['id']})")
        lock_row = conn.execute(
            "SELECT * FROM supervisor_locks WHERE worktree_path = ?", (wp2,)
        ).fetchone()
        if lock_row is not None and lock_row["task_id"] != task_id:
            can_take, lock_reason = _can_takeover_lock_row(conn, lock_row, time.time())
            if not can_take:
                conn.rollback()
                raise SupervisorLockError(
                    f"worktree {wp2} is locked by task {lock_row['task_id']} ({lock_reason})"
                )
        try:
            meta = dict(json.loads(row["metadata_json"] or "{}"))
        except Exception:
            meta = {}
        meta.update({
            "queued_target_sha": identity["sha"],
            "queued_target_fingerprint": identity["fingerprint"],
            "roles": {
                name: {
                    "executor": roles_cfg[name].executor,
                    "model": roles_cfg[name].model,
                    "location": roles_cfg[name].location,
                    "tools": list(roles_cfg[name].tools),
                }
                for name in ROLES
            },
            "acceptance_criteria": acceptance_criteria,
            "queued": now,
        })
        if branch:
            meta["branch"] = branch
        new_goal = str(goal).strip() if (goal and goal.strip()) else None
        new_branch = branch if (branch and not row["branch"]) else row["branch"]
        if new_goal is not None:
            cur = conn.execute(
                "UPDATE supervisor_tasks SET goal=?, branch=?, state='queued', stage='queued',"
                " worktree_path=?, current_sha=?, content_fingerprint=?, metadata_json=?, updated_at=?"
                " WHERE id=? AND state IN ('pending_dispatch','waiting_user','queued')",
                (new_goal, new_branch, wp2, identity["sha"], identity["fingerprint"],
                 json.dumps(meta, ensure_ascii=False), now, task_id),
            )
        else:
            cur = conn.execute(
                "UPDATE supervisor_tasks SET branch=?, state='queued', stage='queued',"
                " worktree_path=?, current_sha=?, content_fingerprint=?, metadata_json=?, updated_at=?"
                " WHERE id=? AND state IN ('pending_dispatch','waiting_user','queued')",
                (new_branch, wp2, identity["sha"], identity["fingerprint"],
                 json.dumps(meta, ensure_ascii=False), now, task_id),
            )
        if cur.rowcount != 1:
            conn.rollback()
            raise SupervisorStateError(f"task {task_id} is no longer queueable")
        conn.commit()
    except (SupervisorStateError, SupervisorLockError):
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_task(settings, task_id) or {}


def set_task_goal(settings: Any, task_id: str, goal: str) -> None:
    conn = _connect(settings)
    try:
        with conn:
            conn.execute("UPDATE supervisor_tasks SET goal=?, updated_at=? WHERE id=?",
                         (str(goal).strip(), _utc_now(), task_id))
    finally:
        conn.close()


def merge_metadata(settings: Any, task_id: str, patch: dict[str, Any]) -> None:
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT metadata_json FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            conn.rollback()
            raise SupervisorStateError(f"task not found: {task_id}")
        try:
            merged = dict(json.loads(row["metadata_json"] or "{}"))
        except Exception:
            merged = {}
        merged.update(patch)
        conn.execute("UPDATE supervisor_tasks SET metadata_json=?, updated_at=? WHERE id=?",
                     (json.dumps(merged, ensure_ascii=False), _utc_now(), task_id))
        conn.commit()
    except SupervisorStateError:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_task(settings: Any, task_id: str) -> dict[str, Any] | None:
    conn = _connect_ro(settings)
    try:
        row = conn.execute("SELECT * FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
        task = _row_to_dict(row)
        if task is None:
            return None
        task["usage"] = _usage_for_tasks(conn, [task_id]).get(str(task_id), empty_usage())
        return task
    finally:
        conn.close()


def task_states(
    settings: Any,
    task_ids: list[str] | tuple[str, ...] | set[str],
) -> dict[str, str]:
    """Return ``{task_id: state}`` for existing tasks in one read-only connection."""
    wanted = list(dict.fromkeys(str(tid or "") for tid in task_ids if str(tid or "")))
    if not wanted:
        return {}
    states: dict[str, str] = {}
    conn = _connect_ro(settings)
    try:
        # SQLite builds may cap bind variables at 999.
        for offset in range(0, len(wanted), 400):
            batch = wanted[offset:offset + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT id, state FROM supervisor_tasks WHERE id IN ({placeholders})",
                batch,
            ).fetchall()
            for row in rows:
                states[str(row["id"])] = str(row["state"] or "")
        return states
    finally:
        conn.close()


def list_tasks(settings: Any, *, state: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    conn = _connect_ro(settings)
    try:
        if state:
            rows = conn.execute("SELECT * FROM supervisor_tasks WHERE state = ? ORDER BY created_at DESC LIMIT ?",
                                (state, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM supervisor_tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        tasks = [_row_to_dict(r) for r in rows if r is not None]
        usage_by_task = _usage_for_tasks(conn, [str(t.get("id") or "") for t in tasks])
        for task in tasks:
            task["usage"] = usage_by_task.get(str(task.get("id") or ""), empty_usage())
        return tasks
    finally:
        conn.close()


def transition(settings: Any, task_id: str, new_state: str, *, stage: str | None = None,
               error: str | None = None, current_sha: str | None = None,
               fingerprint: str | None = None,
               metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    if new_state not in TASK_STATES:
        raise SupervisorStateError(f"unknown state: {new_state}")
    pre_task = get_task(settings, task_id)
    if pre_task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    cur_state = pre_task.get("state")
    if cur_state in TERMINAL_STATES:
        if cur_state == new_state:
            return pre_task
        raise SupervisorStateError(
            f"task {task_id} is terminal ({cur_state}); cannot transition to {new_state}")

    accepted_sha = current_sha
    accepted_fp = fingerprint
    if new_state == "completed":
        acc = effective_acceptance(settings, task_id)
        if acc is None or not acc.get("passed"):
            raise SupervisorStateError(
                f"cannot complete task {task_id}: no passing acceptance record for current target content")
        if acc.get("evidence_source") in ("reviewer_self_report", "unverified_no_operator_validation"):
            raise SupervisorStateError(
                f"cannot complete task {task_id}: acceptance lacks operator-executed validation provenance"
            )
        if accepted_sha is not None and accepted_sha != acc["sha"]:
            raise SupervisorStateError(
                f"cannot complete task {task_id}: current_sha {accepted_sha!r} mismatches accepted sha {acc['sha']!r}")
        if accepted_fp is not None and accepted_fp != acc["fingerprint"]:
            raise SupervisorStateError(
                f"cannot complete task {task_id}: fingerprint mismatches accepted target content")
        accepted_sha = acc["sha"]
        accepted_fp = acc["fingerprint"]
    elif accepted_fp is None and accepted_sha is not None and accepted_sha:
        try:
            identity = target_identity(_canonical_path(pre_task.get("worktree_path", "")))
            if identity.get("sha") == accepted_sha:
                accepted_fp = identity["fingerprint"]
        except SupervisorStateError:
            pass

    now = _utc_now()
    old_sha = pre_task.get("current_sha")
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            conn.rollback()
            raise SupervisorStateError(f"task not found: {task_id}")
        live_state = row["state"]
        if live_state in TERMINAL_STATES:
            conn.rollback()
            if live_state == new_state:
                return _row_to_dict(row) or {}
            raise SupervisorStateError(
                f"task {task_id} is terminal ({live_state}); cannot transition to {new_state}")
        old_sha = row["current_sha"]
        fields: dict[str, Any] = {"state": new_state, "updated_at": now}
        if stage is not None:
            fields["stage"] = stage
        if error is not None:
            fields["error"] = redact_text(truncate(str(error), 4000))
        if accepted_sha is not None:
            fields["current_sha"] = accepted_sha
        if accepted_fp is not None:
            fields["content_fingerprint"] = accepted_fp
        if new_state in TERMINAL_STATES:
            fields["finished_at"] = now
        if new_state in ("analyzing", "implementing", "reviewing") and not row["started_at"]:
            fields["started_at"] = now
        if metadata:
            try:
                merged = dict(json.loads(row["metadata_json"] or "{}"))
            except Exception:
                merged = {}
            merged.update(metadata)
            fields["metadata_json"] = json.dumps(merged, ensure_ascii=False)
        assignments = ", ".join(f"{k} = ?" for k in fields)
        cur = conn.execute(
            f"UPDATE supervisor_tasks SET {assignments}"
            " WHERE id = ? AND state NOT IN ('completed','failed','cancelled','interrupted')",
            (*fields.values(), task_id),
        )
        if cur.rowcount != 1:
            recheck = conn.execute("SELECT * FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
            conn.rollback()
            if recheck is not None and recheck["state"] == new_state:
                return _row_to_dict(recheck) or {}
            raise SupervisorStateError(
                f"task {task_id} became terminal ({recheck['state'] if recheck else 'missing'}) concurrently"
            )
        conn.commit()
    except SupervisorStateError:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    updated = get_task(settings, task_id) or {}
    if accepted_sha is not None and accepted_sha and accepted_sha != old_sha:
        invalidate_acceptance(settings, task_id, reason="code version changed")
    return updated


def claim_task(settings: Any) -> dict[str, Any] | None:
    """Atomically claim one queued task for execution (compare-and-set)."""
    conn = _connect(settings)
    task_id = ""
    try:
        # Skip the write lock when nothing is queued so idle polls never block on writers.
        if conn.execute(
            "SELECT 1 FROM supervisor_tasks WHERE state='queued' LIMIT 1"
        ).fetchone() is None:
            return None
        now_ts = time.time()
        now_iso = _utc_now()
        owner_id = runtime_owner_id()
        owner_pid = os.getpid()
        owner_proc_ident = _process_identity(owner_pid) or ""
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, worktree_path, metadata_json FROM supervisor_tasks WHERE state='queued' ORDER BY created_at ASC"
        ).fetchall()
        for row in rows:
            candidate = row["id"]
            wp = _canonical_path(row["worktree_path"])
            if wp:
                other_active = conn.execute(
                    "SELECT id FROM supervisor_tasks WHERE worktree_path = ? AND id != ?"
                    " AND state IN ('dispatching','analyzing','implementing','reviewing','repair_pending')"
                    " LIMIT 1",
                    (wp, candidate),
                ).fetchone()
                if other_active is not None:
                    continue
                lock_row = conn.execute(
                    "SELECT * FROM supervisor_locks WHERE worktree_path = ?",
                    (wp,),
                ).fetchone()
                if lock_row is not None and lock_row["task_id"] != candidate:
                    can_take, _ = _can_takeover_lock_row(conn, lock_row, now_ts)
                    if not can_take:
                        continue
            try:
                meta = dict(json.loads(row["metadata_json"] or "{}"))
            except Exception:
                meta = {}
            meta.update({
                "claimed_at": now_iso,
                "flow_owner_id": owner_id,
                "flow_owner_pid": owner_pid,
                "flow_owner_identity": owner_proc_ident,
            })
            updated = conn.execute(
                "UPDATE supervisor_tasks SET state='dispatching', stage='claimed',"
                " worktree_path=?, metadata_json=?, updated_at=?"
                " WHERE id=? AND state='queued'",
                (wp, json.dumps(meta, ensure_ascii=False), now_iso, candidate),
            )
            if updated.rowcount == 1:
                if wp:
                    _acquire_lock_in_tx(conn, wp, candidate, ttl_seconds=max(3600, task_timeout(settings)))
                task_id = candidate
                break
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_task(settings, task_id) if task_id else None


def dispatch_task(settings: Any, task_id: str, *, worktree_path: str | None = None,
                  branch: str | None = None, base_sha: str | None = None) -> dict[str, Any]:
    task = get_task(settings, task_id)
    if task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    if task.get("state") not in ("pending_dispatch", "dispatching", "waiting_user"):
        raise SupervisorStateError(
            f"task {task_id} is {task.get('state')!r}; not dispatchable")
    raw_wp = worktree_path if worktree_path is not None else task.get("worktree_path", "")
    wp = _canonical_path(raw_wp) if raw_wp else ""
    if not wp:
        wp = create_worktree(settings, task.get("repo_path", ""), task_id)
    wp = _canonical_path(wp)
    identity = target_identity(wp)
    sha = base_sha or identity["sha"]
    now = _utc_now()
    owner_id = runtime_owner_id()
    owner_pid = os.getpid()
    owner_proc_ident = _process_identity(owner_pid) or ""

    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM supervisor_tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            conn.rollback()
            raise SupervisorStateError(f"task not found: {task_id}")
        if row["state"] not in ("pending_dispatch", "dispatching", "waiting_user"):
            conn.rollback()
            raise SupervisorStateError(
                f"task {task_id} is {row['state']!r}; duplicate or invalid dispatch rejected"
            )
        active_conflict = conn.execute(
            "SELECT id FROM supervisor_tasks WHERE worktree_path = ? AND id != ?"
            " AND state IN ('queued','dispatching','analyzing','implementing','reviewing','repair_pending','waiting_user')"
            " LIMIT 1",
            (wp, task_id),
        ).fetchone()
        if active_conflict is not None:
            conn.rollback()
            raise SupervisorLockError(f"worktree {wp} already has an active supervisor task ({active_conflict['id']})")

        _acquire_lock_in_tx(
            conn,
            wp,
            task_id,
            ttl_seconds=max(3600, task_timeout(settings)),
            allow_same_task_refresh=True,
        )

        try:
            meta = dict(json.loads(row["metadata_json"] or "{}"))
        except Exception:
            meta = {}
        meta.update({
            "dispatched_at": now,
            "locked_worktree": wp,
            "flow_owner_id": owner_id,
            "flow_owner_pid": owner_pid,
            "flow_owner_identity": owner_proc_ident,
        })
        updates: dict[str, Any] = {
            "state": "analyzing",
            "stage": "analysis",
            "updated_at": now,
            "worktree_path": wp,
            "current_sha": sha,
            "content_fingerprint": identity["fingerprint"],
            "metadata_json": json.dumps(meta, ensure_ascii=False),
        }
        if not row["base_sha"]:
            updates["base_sha"] = sha
        if branch is not None and not row["branch"]:
            updates["branch"] = branch
        if not row["started_at"]:
            updates["started_at"] = now
        assignments = ", ".join(f"{k} = ?" for k in updates)
        cur = conn.execute(
            f"UPDATE supervisor_tasks SET {assignments}"
            " WHERE id = ? AND state IN ('pending_dispatch','dispatching','waiting_user')",
            (*updates.values(), task_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise SupervisorStateError(f"task {task_id} state changed concurrently during dispatch")
        conn.commit()
    except (SupervisorStateError, SupervisorLockError):
        raise
    except sqlite3.Error as exc:
        conn.rollback()
        raise SupervisorLockError(f"dispatch lock/state update failed: {exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_task(settings, task_id) or {}


# ---------------------------------------------------------------------------
# Handoffs / acceptance
# ---------------------------------------------------------------------------

def record_handoff(settings: Any, task_id: str, *, from_role: str, to_role: str,
                   summary: str, sha: str = "", evidence_path: str = "") -> dict[str, Any]:
    task = get_task(settings, task_id)
    if task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    handoff_id = f"ho-{os.urandom(8).hex()}"
    now = _utc_now()
    sanitized = redact_text(truncate(str(summary or ""), 8000))
    conn = _connect(settings)
    try:
        with conn:
            conn.execute("""INSERT INTO supervisor_handoffs
                (id, task_id, from_role, to_role, summary, sha, evidence_path, created_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (handoff_id, task_id, from_role, to_role, sanitized, sha, evidence_path, now))
    finally:
        conn.close()
    return {"id": handoff_id, "task_id": task_id, "from_role": from_role, "to_role": to_role,
            "summary": sanitized, "sha": sha, "evidence_path": evidence_path, "created_at": now}


def list_handoffs(settings: Any, task_id: str) -> list[dict[str, Any]]:
    conn = _connect_ro(settings)
    try:
        rows = conn.execute("SELECT * FROM supervisor_handoffs WHERE task_id = ? ORDER BY created_at ASC",
                            (task_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


_UNSET = object()


def record_acceptance(
    settings: Any,
    task_id: str,
    *,
    sha: str,
    passed: bool,
    issues: list[str] | None = None,
    evidence: str = "",
    evidence_path: str = "",
    fingerprint: Any = _UNSET,
    self_reported_checks: list[dict[str, Any]] | None = None,
    executed_checks: list[dict[str, Any]] | None = None,
    evidence_source: str = "manual_or_direct",
    provenance_verified: bool = False,
) -> dict[str, Any]:
    task = get_task(settings, task_id)
    if task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    if not isinstance(passed, bool):
        raise SupervisorStateError("acceptance 'passed' must be a boolean")
    if not _is_valid_git_sha(sha):
        raise SupervisorStateError("acceptance must target a valid git commit SHA")
    if fingerprint is not _UNSET and not _is_valid_sha256_hex(fingerprint):
        raise SupervisorStateError("acceptance requires a valid 64-hex content fingerprint")
    if issues is not None and (not isinstance(issues, list) or not all(isinstance(i, str) for i in issues)):
        raise SupervisorStateError("acceptance 'issues' must be a list of strings")
    raw_issues = list(issues or [])
    if passed and raw_issues:
        raise SupervisorStateError("passing acceptance cannot contain unresolved issues")
    wp = _canonical_path(task.get("worktree_path") or "")
    if not wp:
        raise SupervisorStateError("acceptance requires a task bound to a real worktree")
    identity = target_identity(wp)
    if sha != identity["sha"]:
        raise SupervisorStateError(
            f"acceptance SHA {sha!r} does not match worktree HEAD {identity['sha']!r}")
    task_sha = task.get("current_sha") or ""
    if not task_sha or sha != task_sha:
        raise SupervisorStateError(
            f"acceptance SHA {sha!r} does not match task current_sha {task_sha!r}")
    resolved_fp = identity["fingerprint"] if fingerprint is _UNSET else str(fingerprint)
    if resolved_fp != identity["fingerprint"]:
        raise SupervisorStateError("acceptance fingerprint does not match current worktree content")
    acc_id = f"acc-{os.urandom(8).hex()}"
    now = _utc_now()
    sanitized_issues = [redact_text(truncate(i, 500)) for i in raw_issues]
    sr_checks = list(self_reported_checks or [])
    ex_checks = list(executed_checks or [])
    prov_bool = bool(provenance_verified and ex_checks)
    conn = _connect(settings)
    try:
        with conn:
            conn.execute(
                """INSERT INTO supervisor_acceptance
                (id, task_id, sha, passed, issues_json, evidence, evidence_path, fingerprint,
                 self_reported_checks_json, executed_checks_json, evidence_source, provenance_verified,
                 created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    acc_id,
                    task_id,
                    sha,
                    1 if passed else 0,
                    json.dumps(sanitized_issues, ensure_ascii=False),
                    redact_text(truncate(str(evidence or ""), MAX_STORED_OUTPUT_CHARS)),
                    evidence_path,
                    resolved_fp,
                    redact_text(truncate(json.dumps(sr_checks, ensure_ascii=False), MAX_STORED_OUTPUT_CHARS)),
                    redact_text(truncate(json.dumps(ex_checks, ensure_ascii=False), MAX_STORED_OUTPUT_CHARS)),
                    str(evidence_source or "unverified"),
                    1 if prov_bool else 0,
                    now,
                ),
            )
    finally:
        conn.close()
    return {
        "id": acc_id,
        "task_id": task_id,
        "sha": sha,
        "passed": passed,
        "issues": sanitized_issues,
        "evidence": evidence or "",
        "evidence_path": evidence_path,
        "fingerprint": resolved_fp,
        "self_reported_checks": sr_checks,
        "executed_checks": ex_checks,
        "evidence_source": str(evidence_source or "unverified"),
        "provenance_verified": prov_bool,
        "created_at": now,
    }


def latest_acceptance(settings: Any, task_id: str) -> dict[str, Any] | None:
    conn = _connect_ro(settings)
    try:
        row = conn.execute("SELECT * FROM supervisor_acceptance WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                           (task_id,)).fetchone()
    finally:
        conn.close()
    return _row_to_dict(row)


def effective_acceptance(settings: Any, task_id: str) -> dict[str, Any] | None:
    """Acceptance record valid for CURRENT worktree content (exact SHA + non-empty
    64-hex content fingerprint matching tracked, staged, and untracked content)."""
    task = get_task(settings, task_id)
    if task is None:
        return None
    acc = latest_acceptance(settings, task_id)
    if acc is None:
        return None
    acc_sha = acc.get("sha")
    acc_fp = acc.get("fingerprint")
    if not _is_valid_git_sha(acc_sha) or not _is_valid_sha256_hex(acc_fp):
        return None
    if not isinstance(acc.get("passed"), bool):
        return None
    if acc["passed"] and acc.get("issues"):
        return None
    task_sha = task.get("current_sha") or ""
    if not task_sha or acc_sha != task_sha:
        return None
    wp = _canonical_path(task.get("worktree_path") or "")
    if not wp:
        return None
    try:
        identity = target_identity(wp)
    except SupervisorStateError:
        return None
    if acc_sha != identity["sha"] or acc_fp != identity["fingerprint"]:
        return None
    return acc


def invalidate_acceptance(settings: Any, task_id: str, reason: str = "") -> None:
    try:
        record_handoff(settings, task_id, from_role="system", to_role="reviewer",
                       summary=f"acceptance invalidated: {reason}".strip(), sha="", evidence_path="")
    except Exception:
        pass


def start_repair(settings: Any, task_id: str, issues: list[str]) -> dict[str, Any]:
    task = get_task(settings, task_id)
    if task is None:
        raise SupervisorStateError(f"task not found: {task_id}")
    if task.get("state") in TERMINAL_STATES:
        raise SupervisorStateError(f"task {task_id} is already terminal ({task.get('state')})")
    if task.get("repair_round", 0) >= task.get("max_repair_rounds", MAX_REPAIR_ROUNDS_DEFAULT):
        transition(settings, task_id, "failed", stage="repair_limit_exceeded",
                   error="max repair rounds exceeded; remaining issues reported")
        record_handoff(settings, task_id, from_role="reviewer", to_role="user",
                       summary="max repair rounds exceeded; remaining issues: " + "; ".join(issues),
                       sha=task.get("current_sha", ""))
        return get_task(settings, task_id) or {}
    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute(
                "UPDATE supervisor_tasks SET repair_round = repair_round + 1, updated_at = ?"
                " WHERE id = ? AND state NOT IN ('completed','failed','cancelled','interrupted')",
                (_utc_now(), task_id),
            )
            if cur.rowcount != 1:
                raise SupervisorStateError(f"task {task_id} became terminal before repair round")
    finally:
        conn.close()
    transition(settings, task_id, "repair_pending", stage="repair")
    transition(settings, task_id, "implementing", stage="implementation")
    return get_task(settings, task_id) or {}


def task_cancelled(settings: Any, task_id: str) -> bool:
    if not task_id:
        return False
    task = get_task(settings, task_id)
    return bool(task) and task["state"] in ("cancelled", "interrupted")


# ---------------------------------------------------------------------------
# Concurrency cap for supervisor flows. supervisor_service.SupervisorWorkerManager
# owns the running flows; the queue consumer that used to live here is gone.
# ---------------------------------------------------------------------------

MAX_CONCURRENT_FLOWS = 2


def summary(settings: Any, task_id: str, *, acceptance: Any = _UNSET) -> str:
    task = get_task(settings, task_id)
    if task is None:
        return f"task not found: {task_id}"
    lines = [
        f"任务: {task['id']}",
        f"目标: {task['goal']}",
        f"状态: {task['state']} / 阶段: {task['stage']}",
        f"仓库: {task['repo_path']}",
        f"Worktree: {task['worktree_path'] or '(未分配)'}",
        f"分支: {task['branch'] or '(未分配)'}",
        f"代码版本: {task['current_sha'] or '(未知)'}",
    ]
    fp = task.get("content_fingerprint")
    if fp:
        lines.append(f"内容指纹: {fp[:16]}…")
    lines.append(f"修复轮次: {task['repair_round']}/{task['max_repair_rounds']}")
    acc = effective_acceptance(settings, task_id) if acceptance is _UNSET else acceptance
    latest = None
    if acc is None:
        latest = latest_acceptance(settings, task_id)
        # Caller None is a snapshot. A first pass can land before this print;
        # pay for a fresh check only when a row exists to be stale.
        if latest is not None and acceptance is None:
            acc = effective_acceptance(settings, task_id)
    if acc is not None:
        lines.append(f"验收: {'通过' if acc['passed'] else '未通过'} @ {acc['sha']}")
    elif latest is not None:
        lines.append("验收: 已失效（目标内容变化或未执行算子验证），需重新验证")
    if task.get("error"):
        lines.append(f"错误: {task['error']}")
    return "\n".join(lines)
