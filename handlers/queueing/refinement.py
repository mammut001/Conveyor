"""Runtime job binding and refinement-chain reuse mixin for JobQueue."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from conveyor.core.refinement_store import RefinementStore
from handlers.queueing import ownership

logger = logging.getLogger(__name__)


class QueueRefinementMixin:
    """Runtime job binding and refinement reuse mixed into JobQueue."""

    def bind_runtime_job(self, queue_job_id: str, runtime_job: Any) -> None:
        """Bind queue/runtime identity and resolve refinement reuse at start time."""
        conn = self._get_conn()
        try:
            row = conn.execute("SELECT * FROM queued_jobs WHERE id = ?", (queue_job_id,)).fetchone()
            if row is None:
                return
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except Exception:
                metadata = {}

            session_id = str(row["session_id"] or "")
            refinement_intent = bool(row["refinement_intent"])
            runtime_job.external_id = queue_job_id
            runtime_job.persist_queue_binding = partial(self.bind_runtime_job, queue_job_id)
            runtime_job.refinement_session_id = session_id
            runtime_job.refinement_intent = refinement_intent
            runtime_job.refinement_channel = str(row["channel"] or "")
            runtime_job.refinement_operator_id = str(row["operator_id"] or "")
            runtime_job.refinement_source_chat_id = str(row["chat_id"] or "")
            runtime_job.refinement_queue_job_id = queue_job_id

            refs = self._memory_references.get(queue_job_id, {})
            settings = self._settings or getattr(refs.get("runner"), "settings", None) or getattr(self._runner, "settings", None)
            if settings is not None and session_id and not getattr(runtime_job, "refinement_bound", False):
                # The queue DB is authoritative. In normal production this path
                # equals settings.codex_memory_root; direct tests/utilities may
                # intentionally use a fake runner with different settings.
                store = RefinementStore(settings)
                if store.db_path.resolve() != self._db_path().resolve():
                    store.db_path = self._db_path()
                    store._init_db()
                active = store.active(session_id)
                missing_worktree = active is not None and not ownership._worktree_dir_exists(active.get("worktree_path"))
                if missing_worktree:
                    # The isolated copy was cleaned up (or removed by hand) while the chain
                    # still said "active". Close the chain so this message and every later
                    # one stop trying to reuse a folder that is gone.
                    try:
                        store.mark_stale(str(active["id"]), "worktree missing at start")
                    except Exception:
                        logger.exception("Could not mark refinement chain %s stale", active.get("id"))
                    active = None
                if active is not None:
                    runtime_job.reuse_worktree_path = Path(active["worktree_path"])
                    runtime_job.refinement_chain_id = str(active["id"])
                    runtime_job.refinement_owner_job_id = str(active["owner_runtime_job_id"])
                    runtime_job.refinement_root_queue_job_id = active["root_queue_job_id"]
                    runtime_job.refinement_parent_queue_job_id = active["latest_queue_job_id"]
                    runtime_job.refinement_turn = int(active["turn_count"] or 0) + 1
                    runtime_job.reused_worktree = True
                elif refinement_intent and missing_worktree:
                    # Same fail-closed rule as below, said so the owner knows what to do.
                    runtime_job.refinement_resolution_error = (
                        "之前那份改动副本已经被清理，这条接着改的消息没有运行。"
                        "请把要做的事完整说一遍，会在新的副本里重新开始。"
                        "\n原始信息：Active refinement chain is no longer available "
                        "(worktree missing); the queued follow-up was not run in a new worktree."
                    )
                elif refinement_intent:
                    runtime_job.refinement_resolution_error = (
                        "Active refinement chain is no longer available; "
                        "the queued follow-up was not run in a new worktree."
                    )
                else:
                    runtime_job.reused_worktree = False
                    runtime_job.refinement_turn = 1

            metadata["runtime_job_id"] = str(getattr(runtime_job, "id", ""))
            metadata["session_id"] = session_id
            metadata["refinement_intent"] = refinement_intent
            for key in (
                "refinement_chain_id", "refinement_owner_job_id",
                "refinement_root_queue_job_id", "refinement_parent_queue_job_id",
                "refinement_turn", "reused_worktree",
            ):
                value = getattr(runtime_job, key, None)
                if value is not None:
                    metadata[key] = value
            worktree = getattr(runtime_job, "worktree_path", None)
            if worktree:
                metadata["worktree_path"] = str(worktree)
            with conn:
                conn.execute(
                    "UPDATE queued_jobs SET metadata_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(metadata), datetime.now(timezone.utc).isoformat(), queue_job_id),
                )
        finally:
            conn.close()
