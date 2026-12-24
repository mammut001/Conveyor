"""Shared domain services exposed by the authenticated Web Console."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from conveyor.agents.agent_events import emit_event, get_event_store
from handlers.job_queue import JobQueue
from conveyor.core.runtime_control import COMMAND_CANCEL, get_runtime_control
from conveyor.core.transcript_store import get_transcript_store, session_identity
from conveyor.core.refinement_store import stable_session_id
from conveyor.core.provider_config import (
    activate_provider, chat_model_configured, get_provider_config, save_provider_config,
)
from conveyor.web.control.approvals import ApprovalsMixin
from conveyor.web.control.sessions import SessionViewsMixin
from conveyor.web.control.computer import ComputerMixin
from conveyor.web.control.agent_views import (
    AgentViewsMixin,
    _is_failure_row,
    _hidden_from_preview,
)

logger = logging.getLogger("conveyor.web")


class WebControl(SessionViewsMixin, ApprovalsMixin, ComputerMixin, AgentViewsMixin):
    def __init__(self, settings: Any, runner: Any, queue: JobQueue) -> None:
        self.settings = settings
        self.runner = runner
        self.queue = queue
        self.started_at = time.time()
        self._init_approvals()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.queue._db_path()), timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def list_jobs(
        self, limit: int = 100, session_id: str | None = None, *,
        channel: str | None = None, operator_id: str | None = None,
    ) -> list[dict[str, Any]]:
        jobs = self.queue.list_jobs(
            limit, session_id=session_id, channel=channel, operator_id=operator_id,
        )
        latest = get_event_store(self.settings).latest_for_jobs(item["id"] for item in jobs)
        for item in jobs:
            event = latest.get(item["id"])
            item["latest_event"] = event.to_dict() if event else None
            item["changed_files"] = self._changed_files(item, cached=True)
        return jobs

    def provider_config(self) -> dict[str, Any]:
        """Return the active provider configuration without secret material."""
        return get_provider_config(self.settings)

    def update_provider_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Atomically persist the provider and its optional replacement key."""
        return save_provider_config(self.settings, payload)

    def activate_provider_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Choose which saved provider (and model) the console uses."""
        model = payload.get("model")
        return activate_provider(
            self.settings,
            str(payload.get("provider_id") or ""),
            None if model is None else str(model),
        )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        item = self.queue.job_snapshot(job_id)
        if item is None:
            return None
        event = get_event_store(self.settings).latest_for_jobs([job_id]).get(job_id)
        item["latest_event"] = event.to_dict() if event else None
        item["changed_files"] = self._changed_files(item)
        runtime = self._runtime_metadata(item)
        if runtime:
            item["runtime"] = runtime
        return item

    def _refinement_key_when_active(self, item: dict[str, Any], active_bases: set[str]) -> str | None:
        """Resolve a refinement key only when this chat has an active chain.

        stable_session_id rejects empty parts. A row missing channel, operator,
        or chat has no chain, same as _refinement_key returning None.
        """
        channel = str(item.get("channel") or "")
        operator = str(item.get("operator_id") or "")
        chat = str(item.get("source_chat_id") or "")
        if not channel or not operator or not chat:
            return None
        # refinement_id is the base, or that base plus ":conversation:" and an id.
        base = stable_session_id(channel, chat, operator)
        if base not in active_bases:
            return None
        return self._refinement_key(item)

    def events(self, job_id: str, after: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        return [item.to_dict() for item in get_event_store(self.settings).list(job_id, after, limit)]

    def _runtime_metadata(self, job: dict[str, Any]) -> dict[str, Any] | None:
        runtime_id = str((job.get("metadata") or {}).get("runtime_job_id") or "")
        if not runtime_id or not all(c.isalnum() or c in "-_" for c in runtime_id):
            return None
        path = Path(self.settings.codex_task_root) / "logs" / runtime_id / "job.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(value, dict):
            return None
        allowed = {
            "id", "mode", "state", "started_at", "finished_at", "return_code",
            "worktree_path", "last_event", "attempt", "max_attempts", "usage",
        }
        return {key: value.get(key) for key in allowed if key in value}

    def _worktree(self, job: dict[str, Any]) -> Path | None:
        runtime = self._runtime_metadata(job) or {}
        raw = runtime.get("worktree_path") or (job.get("metadata") or {}).get("worktree_path")
        if not raw:
            return None
        path = Path(str(raw)).resolve()
        root = (Path(self.settings.codex_task_root) / "worktrees").resolve()
        if root not in path.parents:
            return None
        return path

    # The job list is polled every few seconds and runs `git status` per job with
    # a worktree. A finished job's worktree only changes through Apply/Discard
    # (decide_approval clears this) or a manual edit, so its list entry may be up
    # to _CHANGED_FILES_TTL seconds old. Running jobs and get_job stay live.
    _CHANGED_FILES_TTL = 20.0
    _FINISHED_STATES = frozenset({"completed", "failed", "cancelled", "interrupted"})

    def _changed_files(self, job: dict[str, Any], *, cached: bool = False) -> list[dict[str, Any]]:
        worktree = self._worktree(job)
        if not worktree or not worktree.exists():
            return []
        use_cache = cached and str(job.get("state") or "") in self._FINISHED_STATES
        cache: dict[str, tuple[float, list[dict[str, Any]]]] = self.__dict__.setdefault("_changed_files_cache", {})
        key = str(worktree)
        now = time.monotonic()
        if use_cache:
            hit = cache.get(key)
            if hit and hit[0] > now:
                return [dict(entry) for entry in hit[1]]
        import subprocess
        try:
            result = subprocess.run(
                ["git", "status", "--short"], cwd=worktree,
                capture_output=True, text=True, timeout=5, check=False,
                env=__import__("conveyor.core.subprocess_env", fromlist=["*"]).utility_env(self.settings),
            )
        except (subprocess.TimeoutExpired, OSError):
            # A slow or vanished worktree must not fail the whole job list.
            return []
        files = []
        for line in result.stdout.splitlines()[:200]:
            if len(line) >= 4:
                files.append({"status": line[:2].strip(), "path": line[3:]})
        if result.returncode == 0:
            if len(cache) > 256:
                cache.clear()
            cache[key] = (now + self._CHANGED_FILES_TTL, [dict(entry) for entry in files])
        return files

    async def diff(self, job_id: str) -> dict[str, Any] | None:
        job = self.get_job(job_id)
        if job is None:
            return None
        worktree = self._worktree(job)
        text = await self.runner.diff_job(job_id, worktree)
        additions = deletions = 0
        files: list[dict[str, Any]] = []
        if worktree and worktree.exists():
            import subprocess
            result = subprocess.run(
                ["git", "diff", "--numstat", "HEAD", "--", "."], cwd=worktree,
                capture_output=True, text=True, timeout=10, check=False,
                env=__import__("conveyor.core.subprocess_env", fromlist=["*"]).utility_env(self.settings),
            )
            for line in result.stdout.splitlines()[:500]:
                parts = line.split("\t", 2)
                if len(parts) != 3:
                    continue
                added, removed, path = parts
                add_n = int(added) if added.isdigit() else 0
                del_n = int(removed) if removed.isdigit() else 0
                additions += add_n; deletions += del_n
                files.append({"path": path, "additions": add_n, "deletions": del_n})
        return {
            "job_id": job_id, "worktree": str(worktree) if worktree else None,
            "diff": text, "stats": {"files": len(files), "additions": additions, "deletions": deletions},
            "files": files,
        }

    async def _record_queued_cancel_notice(self, job: dict[str, Any], queued: Any) -> None:
        channel = str(job.get("channel") or "")
        operator_id = str(job.get("operator_id") or "")
        chat_id = str(job.get("chat_id") or "")
        if channel != "web" or not operator_id or not chat_id:
            return
        text = "已停止。"
        try:
            port = getattr(queued, "_port", None)
            if port is not None and callable(getattr(type(port), "send_notice", None)):
                from channel.types import InboundMessage
                msg = getattr(queued, "_msg", None) or InboundMessage(
                    channel=channel,
                    operator_id=operator_id,
                    chat_id=chat_id,
                    message_id=None,
                    text=str(getattr(queued, "original_text", "") or getattr(queued, "prompt", "") or ""),
                )
                await port.send_notice(msg, text)
                return
            get_transcript_store(self.settings).append(
                session_identity(channel, chat_id, operator_id),
                "assistant",
                text,
                kind="notice",
                channel=channel,
                operator_id=operator_id,
                source_chat_id=chat_id,
            )
        except Exception:
            logger.warning("Could not persist cancel notice for queued job %s", job.get("id"), exc_info=True)

    async def cancel_job(self, job_id: str) -> tuple[bool, str]:
        job = self.get_job(job_id)
        if job is None:
            return False, "Job not found."
        if job.get("state") == "queued":
            is_web = str(job.get("channel") or "") == "web"
            # Fetch before cancel: queue.cancel clears the in-memory port.
            queued = await self.queue.get_job(job_id) if is_web and hasattr(self.queue, "get_job") else None
            ok, message = await self.queue.cancel(job_id)
            if ok and is_web:
                await self._record_queued_cancel_notice(job, queued)
            return ok, message
        # The job may be running on another lane's runner in this process.
        from conveyor.core.job_lanes import runner_of_job
        lane_runner = runner_of_job(self.runner, job_id)
        if lane_runner is not None:
            result = await lane_runner.cancel()
            if result == "No running job.":
                return False, result
            return True, result
        if job.get("state") != "running":
            return False, f"Job is {job.get('state') or 'not running'}."
        control = get_runtime_control(self.settings)
        owner_id = str((job.get("metadata") or {}).get("execution_owner_id") or "").strip()
        if not owner_id:
            owner_id = control.owner_for_job(job_id) or ""
        if not owner_id:
            # A restart can leave a job RUNNING with nothing behind it; the
            # owner pressing 停止 must be able to clear it.
            reclaim = getattr(self.queue, "reclaim_orphaned", None)
            if reclaim is not None and reclaim(job_id):
                # The lane is free now; start whatever was waiting behind it.
                start_next = getattr(self.queue, "start_next", None)
                if start_next is not None:
                    try:
                        await start_next()
                    except Exception:
                        logger.warning("Could not start the next job after clearing %s", job_id, exc_info=True)
                return True, f"任务 {job_id} 已经没有在运行（服务重启过），已标记为中断。"
            return False, "Running job has no live execution owner yet; retry after the runner starts streaming."
        command = control.submit(job_id, owner_id, COMMAND_CANCEL)
        emit_event(self.settings, "task.cancel_requested", job_id, {"command_id": command.id})
        return True, f"Cancellation requested for {job_id}."

    async def emergency_stop(self) -> str:
        from handlers.tools.executors import exec_computer_stop
        from agent_coordination import agent_delegation_worker
        agent_delegation_worker.cancel_operator(self.settings, "web-console")
        return await exec_computer_stop(self.settings, "")

    def nodes(self) -> list[dict[str, Any]]:
        from nodes.registry import list_nodes
        result = []
        for node in list_nodes(self.settings):
            result.append({
                "id": node.node_id,
                "name": node.display_name,
                "type": node.node_type.value,
                "status": node.status.value,
                "last_seen_at": node.last_seen_at,
                "capabilities": list(node.capabilities),
                "trust_level": node.trust_level.value,
                "metadata": node.metadata,
            })
        return result

    def system_status(self) -> dict[str, Any]:
        disk_path = Path(self.settings.codex_task_root)
        if not disk_path.exists():
            disk_path = Path(self.settings.codex_workspace_root)
        if not disk_path.exists():
            disk_path = Path.cwd()
        usage = shutil.disk_usage(disk_path)
        memory: dict[str, int | None] = {"total": None, "available": None}
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            values: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                key, _, raw = line.partition(":")
                try:
                    values[key] = int(raw.strip().split()[0]) * 1024
                except (ValueError, IndexError):
                    continue
            memory = {"total": values.get("MemTotal"), "available": values.get("MemAvailable")}
        jobs = self.queue.list_jobs(500)
        counts: dict[str, int] = {}
        for job in jobs:
            state = str(job.get("state") or "unknown")
            counts[state] = counts.get(state, 0) + 1
        return {
            "uptime_seconds": int(time.time() - self.started_at),
            "load_average": list(os.getloadavg()),
            "cpu_count": os.cpu_count(),
            "memory": memory,
            "disk": {"total": usage.total, "used": usage.used, "free": usage.free},
            "queue": {"depth": self.queue.queue_length, "paused": self.queue.is_paused, "states": counts},
            "channels": {
                "telegram": {"configured": bool(self.settings.telegram_bot_token)},
                "feishu": {"configured": bool(self.settings.lark_app_id and self.settings.lark_app_secret)},
            },
            "nodes": self.nodes(),
            "features": {
                "long_term_memory": bool(getattr(self.settings, "long_term_memory_enabled", False) or getattr(self.settings, "memory_v2_enabled", False)),
                "memory_v2": bool(getattr(self.settings, "memory_v2_enabled", False)),
                "routines": bool(getattr(self.settings, "routines_enabled", False)),
                "webhooks": bool(getattr(self.settings, "webhooks_enabled", False) or getattr(self.settings, "hooks_enabled", False))
                and bool(getattr(self.settings, "routines_enabled", False)),
                "approval_inbox": bool(getattr(self.settings, "approval_inbox_enabled", False)),
                "skills": bool(getattr(self.settings, "skills_enabled", False)),
                "workflows": bool(getattr(self.settings, "workflows_enabled", False)),
                "provider_key_scoping": bool(getattr(self.settings, "child_env_scope_provider_keys", False)),
                # A chat model the server already has (saved or from .env), so the console
                # does not keep asking for 模型设置 when one is configured by env vars.
                "chat_model_configured": chat_model_configured(self.settings),
                "mobile_ui": bool(getattr(self.settings, "web_mobile_ui", False)),
                "pwa": bool(getattr(self.settings, "pwa_enabled", False)),
                "mcp": bool(getattr(self.settings, "mcp_enabled", False)),
                "approval_relay": bool(getattr(self.settings, "approval_relay_enabled", False)),
                "subagents": bool(getattr(self.settings, "subagents_enabled", False))
                and bool(getattr(self.settings, "chat_tools_enabled", False)),
                "teammate": bool(getattr(self.settings, "teammate_enabled", True)),
                "live_screen": bool(getattr(self.settings, "live_screen_enabled", False)),
                "agents": getattr(self.settings, "agents_enabled", False) is True,
                "workers": bool(getattr(self.settings, "workers_enabled", False)),
                "agent_supervisor": bool(__import__("conveyor.agents.supervisor_service", fromlist=["*"]).is_enabled(self.settings)),
            },
        }

    def workers_payload(self, force_detect: bool = False) -> dict[str, Any]:
        from conveyor.agents import workers
        return workers.get_workers_payload(self.settings, force_detect=force_detect)

    # ---- agents -----------------------------------------------------------

    def _agent_last_message(self, agent: dict[str, Any]) -> dict[str, Any] | None:
        """Newest stored turn across this agent's main session and web topic sessions."""
        from conveyor.agents import agent_conversations as conversations
        from conveyor.agents import agents

        store = get_transcript_store(self.settings)
        session_ids = [agent["session_id"]]
        if conversations.enabled(self.settings):
            from channel.types import InboundMessage

            msg = InboundMessage(
                channel=agents.WEB_CHANNEL,
                operator_id=agents.WEB_OPERATOR,
                chat_id=agents.chat_id_for(agent["id"]),
                message_id=None,
                text="",
                chat_type="p2p",
            )
            try:
                for row in conversations.list_for_entry(self.settings, msg):
                    session_ids.append(conversations.transcript_id(row))
            except (PermissionError, ValueError):
                pass
        best: dict[str, Any] | None = None
        best_at = ""
        # dict.fromkeys keeps the first-seen order. An equal timestamp keeps the
        # later id, so the comparison stays >=.
        ordered_ids = list(dict.fromkeys(session_ids))
        found = store.last_messages(ordered_ids)
        for session_id in ordered_ids:
            last = found.get(session_id)
            if not last:
                continue
            at = str(last.get("created_at") or "")
            if at >= best_at:
                best_at = at
                best = {**last, "session_id": session_id}
        return best

    def teammate_status(self) -> dict[str, Any]:
        """Return structured Always-On Teammate sentry telemetry."""
        from personal_tools.sentry import SentryState, teammate_status_text
        state = SentryState.load(self.settings)
        return {
            "enabled": bool(getattr(self.settings, "teammate_enabled", True)),
            "is_paused": state.is_effective_paused(),
            "paused_until": state.paused_until,
            "muted_sources": state.muted_sources,
            "interval_seconds": getattr(self.settings, "sentry_interval_seconds", 300),
            "cooldown_seconds": getattr(self.settings, "sentry_cooldown_seconds", 7200),
            "last_patrol_at": state.last_patrol_at,
            "total_alerts_count": state.total_alerts_count,
            "recent_alerts": state.recent_alerts,
            "monitored_services": list(getattr(self.settings, "sentry_monitored_services", ())),
            "thresholds": {
                "disk_pct": getattr(self.settings, "sentry_disk_threshold_pct", 90.0),
                "disk_gb": getattr(self.settings, "sentry_disk_threshold_gb", 3.0),
                "load_ratio": getattr(self.settings, "sentry_load_threshold_ratio", 2.0),
                "error_burst": getattr(self.settings, "sentry_error_burst_threshold", 5),
            },
            "status_text": teammate_status_text(self.settings),
        }

    def teammate_run_patrol(self, force: bool = True) -> dict[str, Any]:
        """Trigger an immediate live sentry health inspection."""
        from personal_tools.sentry import run_sentry_patrol
        from dataclasses import asdict
        to_deliver, suppressed = run_sentry_patrol(self.settings, force=force, dry_run=True)
        return {
            "ok": True,
            "is_healthy": len(to_deliver) == 0,
            "alerts": [asdict(a) for a in to_deliver],
            "suppressed": [asdict(a) for a in suppressed],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def teammate_action(self, action: str, value: Any = None) -> dict[str, Any]:
        """Execute a state mutation action on the sentry (pause, resume, mute, unmute)."""
        from personal_tools.sentry import SentryState
        from personal_tools.sentry_state import PAUSE_HOURS_HINT, parse_pause_hours, unknown_source_text
        state = SentryState.load(self.settings)
        if action == "pause":
            hours = parse_pause_hours(value)
            if hours is None:
                return {"ok": False, "error": PAUSE_HOURS_HINT}
            until = state.pause(hours)
            state.save(self.settings)
            return {"ok": True, "action": "pause", "paused_until": until}
        elif action == "resume":
            state.resume()
            state.save(self.settings)
            return {"ok": True, "action": "resume"}
        elif action == "mute":
            source = str(value or "").strip().lower()
            changed = state.mute(source)
            if changed is None:
                return {"ok": False, "error": unknown_source_text(source)}
            if changed:
                state.save(self.settings)
            return {"ok": True, "action": "mute", "muted_sources": state.muted_sources}
        elif action == "unmute":
            source = str(value or "").strip().lower()
            changed = state.unmute(source)
            if changed is None:
                return {"ok": False, "error": unknown_source_text(source)}
            if changed:
                state.save(self.settings)
            return {"ok": True, "action": "unmute", "muted_sources": state.muted_sources}
        return {"ok": False, "error": f"Unknown action '{action}'"}
