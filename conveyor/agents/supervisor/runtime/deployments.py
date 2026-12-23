from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

from .models import (
    DEPLOYMENT_STAGES,
    SupervisorStateError,
)
from .store import (
    _connect,
    _connect_ro,
    _utc_now,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Deployment pipeline
# ---------------------------------------------------------------------------

def create_deployment(settings: Any, *, task_id: str | None = None, source_machine: str,
                      target_machine: str, build_version: str = "", live_version: str = "",
                      metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    run_id = f"dep-{os.urandom(8).hex()}"
    now = _utc_now()
    conn = _connect(settings)
    try:
        with conn:
            conn.execute("""INSERT INTO supervisor_deployments
                (id, task_id, source_machine, target_machine, build_version, live_version,
                 stage, status, started_at, metadata_json)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (run_id, task_id, source_machine, target_machine, build_version, live_version,
                 DEPLOYMENT_STAGES[0], "pending", now, json.dumps(metadata or {}, ensure_ascii=False)))
            for stage in DEPLOYMENT_STAGES:
                conn.execute("""INSERT INTO supervisor_deployment_stages (id, run_id, stage, status)
                    VALUES (?,?,?,?)""", (f"{run_id}:{stage}", run_id, stage, "pending"))
    finally:
        conn.close()
    return get_deployment(settings, run_id) or {}


def get_deployment(settings: Any, run_id: str) -> dict[str, Any] | None:
    conn = _connect_ro(settings)
    try:
        row = conn.execute("SELECT * FROM supervisor_deployments WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        stages = conn.execute("SELECT * FROM supervisor_deployment_stages WHERE run_id = ? ORDER BY rowid",
                              (run_id,)).fetchall()
        data["stages"] = [dict(s) for s in stages]
        try:
            data["metadata"] = json.loads(data.get("metadata_json") or "{}")
        except Exception:
            data["metadata"] = {}
        return data
    finally:
        conn.close()


def update_deployment_stage(settings: Any, run_id: str, stage: str, status: str, *, detail: str = "") -> dict[str, Any]:
    if stage not in DEPLOYMENT_STAGES:
        raise SupervisorStateError(f"unknown deployment stage: {stage}")
    if status not in ("pending", "running", "success", "failed", "skipped"):
        raise SupervisorStateError(f"unknown stage status: {status}")
    # Stage progression must be monotonic: a public caller cannot mark success
    # on a stage after a later stage already advanced and cannot skip success
    # for earlier stages that failed total (marking failure is recorded even
    # then, the run ends failed).
    conn = _connect_ro(settings)
    try:
        current = conn.execute("SELECT status FROM supervisor_deployment_stages WHERE run_id = ? AND stage = ?",
                               (run_id, stage)).fetchone()
        if current is None:
            raise SupervisorStateError(f"unknown run: {run_id}")
        if current["status"] in ("failed", "skipped") and status in ("pending", "running", "success"):
            raise SupervisorStateError(
                f"stage {stage} is terminal ({current['status']}); cannot reset to {status}")
        if status == "success" and detail == "":
            detail = "success (no detail provided)"  # never silent green
    finally:
        conn.close()
    if status in ("success", "failed", "skipped"):
        stages = _get_stage_statuses(settings, run_id)
        earlier = [s for s in DEPLOYMENT_STAGES[:DEPLOYMENT_STAGES.index(stage)]]
        for prev_name in earlier:
            if prev_name in ("local_ci", "tailscale_transfer", "vps_verify", "service_switch", "health_check") \
                    and stages.get(prev_name) == "pending":
                if DEPLOYMENT_STAGES.index(prev_name) < DEPLOYMENT_STAGES.index(stage):
                    raise SupervisorStateError(
                        f"earlier stage {prev_name} is still pending; cannot advance past it")
    now = _utc_now()
    conn = _connect(settings)
    try:
        with conn:
            conn.execute("""UPDATE supervisor_deployment_stages
                SET status = ?, detail = ?, started_at = COALESCE(started_at, ?),
                    finished_at = CASE WHEN ? IN ('success','failed','skipped') THEN ? ELSE finished_at END
                WHERE run_id = ? AND stage = ?""",
                (status, redact_text(truncate(str(detail), 2000)), now,
                 status, now, run_id, stage))
            run_status = "running"
            if status == "failed":
                run_status = "failed"
            elif status == "success" and stage == DEPLOYMENT_STAGES[-1]:
                run_status = "success"
            conn.execute("""UPDATE supervisor_deployments
                SET stage = ?, status = ?, finished_at = CASE WHEN ? IN ('success','failed') THEN ? ELSE finished_at END,
                    error = CASE WHEN ? = 'failed' THEN ? ELSE error END
                WHERE id = ?""", (stage, run_status, run_status, now, status,
                                  redact_text(truncate(str(detail), 2000)), run_id))
    finally:
        conn.close()
    return get_deployment(settings, run_id) or {}


def _get_stage_statuses(settings: Any, run_id: str) -> dict[str, str]:
    conn = _connect_ro(settings)
    try:
        rows = conn.execute("SELECT stage, status FROM supervisor_deployment_stages WHERE run_id = ?",
                            (run_id,)).fetchall()
        return {r["stage"]: r["status"] for r in rows}
    finally:
        conn.close()


def list_deployments(settings: Any, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    conn = _connect_ro(settings)
    try:
        if task_id:
            rows = conn.execute("SELECT id FROM supervisor_deployments WHERE task_id = ? ORDER BY started_at DESC LIMIT ?",
                                (task_id, limit)).fetchall()
        else:
            rows = conn.execute("SELECT id FROM supervisor_deployments ORDER BY started_at DESC LIMIT ?",
                                (limit,)).fetchall()
    finally:
        conn.close()
    return [d for r in rows if (d := get_deployment(settings, r["id"])) is not None]
